from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.common import task_scratch
from lu_machinery.maintenance.claude_session_scratch import ProcessEvidence, sweep_sessions
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from lu_machinery.orchestration.fleet_repos import learn_ukrainian_slug
from tests.helpers.product_tree import configured_roots as configured_roots

pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.fixture(autouse=True)
def _isolated_task_scratch_root(tmp_path_factory, monkeypatch) -> Path:
    """Keep the #8738 task-scratch recovery hook off the host's real scratch root.

    ``_repo_result`` now runs ``recover_task_scratch``; without this override an
    apply-mode test would inspect (and, for provably dead orphans, reclaim)
    the live ``/var/tmp/lu/task-scratch`` namespace.
    """
    root = tmp_path_factory.mktemp("task-scratch-root")
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(root))
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path_factory.mktemp("state-root")))
    session_root = root / f"claude-{os.getuid()}"
    monkeypatch.setattr(cleanup, "sweep_sessions", lambda **kwargs: sweep_sessions(session_root, **kwargs))
    return root


class _PerBranchPullIndex:
    """The run's bulk pull-request read, answered by the per-branch fakes these tests install.

    It looks each branch and number up through ``_query_pr_states`` / ``_query_pr_by_number`` at
    call time, matches no head SHA and holds no closed pull request's issue links, so these tests
    keep proving the name-based rules. The bulk read, the closed-PR issue gate and the head-SHA
    rule are proven in ``test_worktree_gc_sha_rule.py``.
    """

    repository = None

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def branch_states(self, branch: str):
        return cleanup.worktree_git._query_pr_states(self.repo, branch)

    def number_states(self, number: int):
        return cleanup._query_pr_by_number(self.repo, number)

    def record(self, _number: int) -> None:
        return None

    def head_pulls(self, _sha: str) -> list:
        return []

    def superseding_merged(self, _closed):
        return None


@pytest.fixture(autouse=True)
def _per_branch_pull_reads(monkeypatch) -> None:
    monkeypatch.setattr(cleanup, "_read_pull_index", lambda repo: (_PerBranchPullIndex(repo), None))


def test_retained_inventory_skips_absent_payloads_but_reports_unreadable_files(tmp_path, monkeypatch):
    """The indexed hot scan must still mark an incomplete inventory, including damage to sidecars."""
    from lu_machinery.orchestration import task_record_store

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    for i in range(70):
        path = tasks / f"task{i}.json"
        path.write_text(json.dumps({
            "schema_version": 2, "task_id": path.stem, "status": "done",
            "worktree_path": str(tmp_path / path.stem),
        }))
        os.utime(path, (1, 1))
    list(task_record_store.iter_indexed_task_records(tasks, include_archive=False, strict=True))
    (tmp_path / "task5").mkdir()
    (tasks / "bad.sandbox.json").write_text("{")
    (tasks / "unreadable.json").write_text("{}")
    read = task_record_store._read_regular_with_stat
    reads = []

    def observe(path, *args, **kwargs):
        reads.append(path.name)
        if path.name == "unreadable.json":
            raise PermissionError
        return read(path, *args, **kwargs)

    monkeypatch.setattr(task_record_store, "_read_regular_with_stat", observe)
    result = cleanup.settle_terminal_worktrees(apply=False, github=cleanup.GitHubReads())
    assert result["complete"] is False
    assert result["unreadable"] == ["bad.sandbox.json", "unreadable.json"]
    assert [row["task_id"] for row in result["trees"]] == ["task5"]
    assert reads == ["bad.sandbox.json", "task5.json", "unreadable.json"]


def test_detached_state_root_settles_only_in_apply_mode(monkeypatch) -> None:
    """A detached task store can be inventoried in dry-run mode and settled in apply mode."""
    from lu_machinery.dispatcher import worker

    calls: list[bool] = []
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda salvage=False: calls.append(salvage))
    assert not (cleanup.state_root() / ".git").exists()
    cleanup.settle_terminal_worktrees(apply=False, github=cleanup.GitHubReads())
    assert calls == []
    report = cleanup.settle_terminal_worktrees(apply=True, github=cleanup.GitHubReads())
    assert calls == [True]
    assert report["error"] is None


def test_default_repositories_come_from_configured_roots(tmp_path: Path, monkeypatch, capsys, configured_roots) -> None:
    """Defect class: a default repository taken from the state root or guessed as a sibling of another checkout.

    The default sweep still visits the Git-backed state root as a repository.
    """
    repos = tmp_path / "checkouts"
    repos.mkdir()
    monkeypatch.setenv("LU_REPOS_ROOT", str(repos))
    monkeypatch.setenv("LU_STATE_ROOT", str(configured_roots.primary))
    local_name = cleanup.load_fleet_repos()["infra-private"].local_name
    # The state root here is the configured primary; neither default may come from it.
    assert cleanup.default_public_repo() == configured_roots.product != configured_roots.primary
    assert cleanup.default_private_repo() == repos / local_name
    assert configured_roots.product.parent != repos
    assert cleanup.git_backed_state_root(configured_roots.product) == configured_roots.primary
    assert cleanup.git_backed_state_root(configured_roots.primary) is None
    # Without --repo-root, Git hygiene runs on those checkouts and the Git-backed state root, and the
    # batch_state and rollover sweeps stay on the state root.
    seen: dict[str, list[Path]] = {}
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda roots, **_kwargs: seen.setdefault("git", list(roots))
        and {"observed_at": "2026-11-25T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    monkeypatch.setattr(cleanup, "batch_state_retention_reports", lambda roots, **_kwargs: seen.setdefault("state", list(roots)) and [])
    monkeypatch.setattr(
        cleanup,
        "sweep_sessions",
        lambda **kwargs: seen.setdefault("rollover", kwargs["rollover_roots"]) and {"summary": {"errors": 0}},
    )
    monkeypatch.setattr(cleanup, "build_public_summary", lambda *_args: {})
    assert cleanup.main(["--receipt-dir", str(tmp_path / "receipts")]) == 0
    assert seen["git"] == [configured_roots.product, configured_roots.primary, repos / local_name]
    assert seen["state"] == [cleanup.state_root()]
    assert seen["rollover"] == [Path(root) / ".agent/thread-rollovers/claude" for root in seen["state"]]
    assert cleanup.state_root() != configured_roots.product
    # The macOS agent receives the state binding separately from its two checkout arguments.
    import plistlib

    from lu_machinery.orchestration import install_worktree_cleanup_launchd as launchd

    capsys.readouterr()
    assert launchd.main(["--home", str(tmp_path / "home"), "render"]) == 0
    plist = plistlib.loads(capsys.readouterr().out.encode())
    assert plist["EnvironmentVariables"]["LU_STATE_ROOT"] == str(configured_roots.primary)
    arguments = plist["ProgramArguments"]
    repo_roots = [Path(arguments[i + 1]) for i, word in enumerate(arguments) if word == "--repo-root"]
    assert repo_roots == [configured_roots.product.resolve(), (repos / local_name).resolve()]


@pytest.mark.parametrize("apply", [False, True])
def test_main_sweeps_sessions_once_and_reports_counts_only(tmp_path: Path, monkeypatch, capsys, apply: bool) -> None:
    root = tmp_path / f"claude-{os.getuid()}"
    session = root / "project" / "12345678-1234-1234-1234-123456789abc"
    session.mkdir(parents=True)
    (session / "payload").write_bytes(b"payload")
    calls = []

    def sweep(**kwargs):
        calls.append(kwargs)
        return sweep_sessions(root, probe=lambda: ProcessEvidence(complete=True), **kwargs)

    monkeypatch.setattr(cleanup, "sweep_sessions", sweep)
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_args, **_kwargs: {"observed_at": "2026-10-03T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    args = [
        "--repo-root",
        str(tmp_path / "first"),
        "--repo-root",
        str(tmp_path / "second"),
        "--receipt-dir",
        str(tmp_path / "receipts"),
    ]
    if apply:
        args.append("--apply")
    assert cleanup.main(args) == 0
    assert len(calls) == 1 and calls[0]["apply"] == apply
    assert calls[0]["rollover_roots"] == [cleanup.state_root() / ".agent/thread-rollovers/claude"]
    summary = json.loads(capsys.readouterr().out)
    assert summary["claude_session_scratch"]["removed" if apply else "would_remove"] == 1
    assert summary["claude_session_scratch"]["reclaimable_bytes"] == 7
    assert str(root) not in json.dumps(summary) and session.name not in json.dumps(summary)
    assert session.exists() is not apply


def test_main_session_error_is_recorded_and_returns_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_args, **_kwargs: {"observed_at": "2026-10-03T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    monkeypatch.setattr(cleanup, "sweep_sessions", lambda **_kwargs: {"summary": {"errors": 2}})
    assert cleanup.main(["--repo-root", str(tmp_path), "--receipt-dir", str(tmp_path / "receipts")]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["summary"]["errors"] == 2


def test_main_nested_lease_json_writes_receipt_and_keeps_scratch(tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / f"claude-{os.getuid()}"
    session = root / "12345678-1234-1234-1234-123456789abc"
    session.mkdir(parents=True)
    (session / "payload").write_bytes(b"keep")
    lineage = cleanup.state_root() / ".agent/thread-rollovers/claude/lineage"
    lineage.mkdir(parents=True)
    (lineage / "lease.json").write_text("[" * 10000 + "]" * 10000)
    monkeypatch.setattr(
        cleanup,
        "sweep_sessions",
        lambda **kwargs: sweep_sessions(root, probe=lambda: ProcessEvidence(complete=True), **kwargs),
    )
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_args, **_kwargs: {"observed_at": "2026-10-03T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    receipts = tmp_path / "receipts"
    assert cleanup.main(["--repo-root", str(tmp_path), "--receipt-dir", str(receipts)]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["summary"]["errors"] == 1
    assert summary["claude_session_scratch"]["kept_by_reason"] == {"unknown_session": 1}
    assert summary["claude_session_scratch"]["would_remove"] == 0
    receipt_files = list(receipts.glob("*.json"))
    assert len(receipt_files) == 1
    receipt = json.loads(receipt_files[0].read_text())
    assert receipt["claude_session_scratch"]["entries"][0]["reason"] == "unreadable_lease_RecursionError"
    assert (session / "payload").read_bytes() == b"keep"


def _git(cwd: Path, *args: str) -> str:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and not key.startswith("PRE_COMMIT") and key != "AGENT_NO_MERGE"
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env=env,
        timeout=30,
    )
    return proc.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    remote = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "init", "--initial-branch=main", str(repo))
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    return repo


def test_hourly_settlement_covers_terminal_trees_outside_explicit_roots(tmp_path, configured_roots, monkeypatch):
    """A repo-root selection for Git hygiene must not gate terminal dispatch settlement."""
    from lu_machinery.dispatcher import git, store

    checkouts = tmp_path / "checkouts"
    checkouts.mkdir()
    repo_key = "machinery"
    repo = checkouts / cleanup.load_fleet_repos()[repo_key].local_name
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base")
    monkeypatch.setenv("LU_REPOS_ROOT", str(checkouts))
    tasks = cleanup.state_root() / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(cleanup, "_repo_result", lambda root, **_: cleanup._empty_repo_result(root))
    monkeypatch.setattr(git, "merged_delivery", lambda _: None)
    monkeypatch.setattr(git, "_canonical_publication", lambda *_: (None, False))

    def unverified_salvage(record, *_):
        raise git._Kept("salvage_unverified", f"no remote proof for {record['task_id']}")

    monkeypatch.setattr(git, "_salvage", unverified_salvage)
    clean = {status: status for status in sorted(store.TERMINAL)}
    protected = {"dirty": "failed", "unpublished": "no_deliverable", "unverified": "crashed"}
    trees = {}
    sha = _git(repo, "rev-parse", "HEAD")
    for task_id, status in (clean | protected).items():
        tree = repo / ".worktrees" / "dispatch" / "codex" / task_id
        branch = f"codex/{task_id}"
        _git(repo, "worktree", "add", "-b", branch, str(tree), sha)
        trees[task_id] = tree
        if task_id in {"dirty", "unverified"}:
            (tree / "README.md").write_text("unpublished edit\n")
        if task_id == "unpublished":
            _git(tree, "commit", "--allow-empty", "-m", "unpublished commit")
        record = {
            "schema_version": 2, "task_id": task_id, "run_nonce": "fixture", "status": status,
            "repo": repo_key, "mode": "read-only" if task_id in clean else "workspace-write",
            "worktree_path": str(tree), "worktree_base_sha": sha, "worktree_branch": branch,
            "options": {}, "provider_pgid": None, "opened_prs": [],
        }
        if task_id in {"dirty", "unpublished"}:
            # Driver worktrees never publish via salvage. Their original bytes must stay.
            record["orchestrator"] = {}
        if task_id == "cancelled":
            record["worktree_disposition"] = None
        (tasks / f"{task_id}.json").write_text(json.dumps(record))

    assert git.resolve_repo(repo_key)[0] == repo
    receipt = cleanup.build_receipt([configured_roots.primary], apply=True)

    for task_id in clean:
        assert store.read(task_id)["worktree_disposition"] == "removed", task_id
        assert not trees[task_id].exists(), task_id
    assert receipt["summary"]["retained_complete"] is True
    assert receipt["summary"]["github_degraded"] is False
    assert {row["task_id"]: row["reason"] for row in receipt["repositories"][0]["retained"]["trees"]} == {
        "dirty": "dirty", "unpublished": "unpublished", "unverified": "salvage_unverified",
    }
    for task_id in protected:
        assert trees[task_id].is_dir(), task_id
        assert store.read(task_id)["worktree_disposition"] == "retained", task_id
    assert _git(trees["unpublished"], "rev-parse", "HEAD") != sha
    assert (trees["dirty"] / "README.md").read_text() == "unpublished edit\n"
    assert (trees["unverified"] / "README.md").read_text() == "unpublished edit\n"


def test_scheduled_apply_reports_rescue_candidates(tmp_path: Path, monkeypatch) -> None:
    """Terminal worktrees still on disk are inventoried for rescue, never removed."""
    repo = _repo(tmp_path)
    calls: list[str] = []

    def report(_repo):
        calls.append("rescue")
        return {"summary": {"candidate": 1}, "tasks": [{"task_id": "rescue-test", "action": "report"}]}

    monkeypatch.setattr(cleanup, "report_terminal_worktrees", report)
    monkeypatch.setattr(cleanup, "_worktree_prune", lambda _repo, *, apply: {"ok": True})
    monkeypatch.setattr(cleanup, "cleanup_gone_local_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "cleanup_stale_origin_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "cleanup_untracked_local_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "find_orphaned_worktree_directories", lambda _repo: [])
    monkeypatch.setattr(cleanup, "_git_maintenance", lambda _repo, *, apply: {"ok": True})
    monkeypatch.setattr(cleanup, "sweep_review_temp_orphans", lambda: {"errors": 0})

    result = cleanup._repo_result(repo, apply=True)
    assert calls == ["rescue"]
    assert result["rescue"] == {
        "summary": {"candidate": 1},
        "tasks": [{"task_id": "rescue-test", "action": "report"}],
    }
    public = cleanup.build_public_summary({"repositories": [result], "summary": {}}, None)
    assert public["repositories"]["repo"]["rescue_candidates"] == 1


def test_orphaned_broken_gitdir_is_reported_not_deleted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    orphan = repo / ".worktrees" / "dispatch" / "codex" / "orphan"
    orphan.mkdir(parents=True)
    missing = tmp_path / "missing.git" / "worktrees" / "orphan"
    (orphan / ".git").write_text(f"gitdir: {missing}\n", encoding="utf-8")
    (orphan / "recover-me.txt").write_text("local work\n", encoding="utf-8")

    result = cleanup.find_orphaned_worktree_directories(repo)

    assert result == [
        {
            "path": str(orphan.resolve()),
            "reason": "unregistered worktree with missing gitdir",
            "gitdir": str(missing.resolve()),
        }
    ]
    assert (orphan / "recover-me.txt").read_text(encoding="utf-8") == "local work\n"


def test_runtime_error_marks_repository_run_failed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(
        cleanup,
        "cleanup_stale_origin_branches",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("branch cleanup lock held")),
    )

    result = cleanup._repo_result(repo, apply=True)

    assert result["errors"] == ["branch cleanup lock held"]


def test_stale_worktree_registration_is_pruned(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/stale-registration"
    worktree = repo / ".worktrees" / "dispatch" / "codex" / "stale-registration"
    _git(repo, "worktree", "add", "-b", branch, str(worktree), "main")
    shutil.rmtree(worktree)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda *_args, **_kwargs: ([], None),
    )

    result = cleanup._repo_result(repo, apply=True)

    assert result["errors"] == []
    assert result["worktree_prune"]["ok"] is True
    registered = cleanup.worktree_git.list_git_worktrees(repo)
    assert all(item.path != worktree for item in registered)


def _gone_branch(repo: Path, branch: str) -> str:
    _git(repo, "branch", branch, "main")
    _git(repo, "push", "origin", branch)
    _git(repo, "branch", "--set-upstream-to", f"origin/{branch}", branch)
    head_sha = _git(repo, "rev-parse", branch)
    _git(repo, "push", "origin", "--delete", branch)
    return head_sha


def test_exact_merged_gone_branch_is_deleted(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/merged-gone"
    head_sha = _gone_branch(repo, branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, candidate: (
            [
                cleanup.worktree_git.PullRequestState(
                    number=42,
                    state="MERGED",
                    head_sha=head_sha,
                )
            ]
            if candidate == branch
            else [],
            None,
        ),
    )

    dry_run = cleanup.cleanup_gone_local_branches(repo, apply=False)
    applied = cleanup.cleanup_gone_local_branches(repo, apply=True)

    assert dry_run == [
        {
            "action": "would_delete",
            "branch": branch,
            "head_sha": head_sha,
            "reason": "upstream gone; exact head of MERGED PR #42",
        }
    ]
    assert applied[0]["action"] == "deleted"
    assert _git(repo, "branch", "--list", branch) == ""


def test_scratch_review_branch_on_main_is_deleted_for_ancestry(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/review-8115-r1"
    _gone_branch(repo, branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_gone_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "deleted"
    assert "ancestor of origin/main" in row["reason"]
    assert _git(repo, "branch", "--list", branch) == ""


def test_non_scratch_prefix_is_preserved(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "source-work")
    (repo / "cf.txt").write_text("not scratch\n", encoding="utf-8")
    _git(repo, "add", "cf.txt")
    _git(repo, "commit", "-m", "local only")
    _git(repo, "checkout", "main")
    branch = "cf-unproven"
    _git(repo, "branch", branch, "source-work")
    _git(repo, "push", "origin", branch)
    _git(repo, "branch", "--set-upstream-to", f"origin/{branch}", branch)
    _git(repo, "push", "origin", "--delete", branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_gone_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert _git(repo, "branch", "--list", branch) != ""


def test_squash_parent_is_deleted_and_main_ancestor_is_not_called_contained(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    (repo / "parent.txt").write_text("parent\n", encoding="utf-8")
    _git(repo, "add", "parent.txt")
    _git(repo, "commit", "-m", "parent")
    parent = _git(repo, "rev-parse", "HEAD")
    (repo / "tip.txt").write_text("tip\n", encoding="utf-8")
    _git(repo, "add", "tip.txt")
    _git(repo, "commit", "-m", "tip")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    contained = "codex/squash-parent"
    _git(repo, "branch", contained, parent)
    _git(repo, "push", "origin", contained)
    _git(repo, "branch", "--set-upstream-to", f"origin/{contained}", contained)
    _git(repo, "push", "origin", "--delete", contained)

    base = _git(repo, "rev-parse", "main")
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(repo, "add", "later.txt")
    _git(repo, "commit", "-m", "later main")
    _git(repo, "push", "origin", "main")
    on_main = "codex/old-main"
    _git(repo, "branch", on_main, base)
    _git(repo, "push", "origin", on_main)
    _git(repo, "branch", "--set-upstream-to", f"origin/{on_main}", on_main)
    _git(repo, "push", "origin", "--delete", on_main)

    def _prs(_repo: Path, candidate: str):
        if candidate == contained:
            return (
                [cleanup.worktree_git.PullRequestState(number=7, state="MERGED", head_sha=tip)],
                None,
            )
        if candidate == on_main:
            return (
                [cleanup.worktree_git.PullRequestState(number=8, state="MERGED", head_sha=tip)],
                None,
            )
        return [], None

    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", _prs)

    result = cleanup.cleanup_gone_local_branches(repo, apply=True)
    by_branch = {item["branch"]: item for item in result}
    assert by_branch[contained]["action"] == "deleted"
    assert "contained in MERGED PR #7" in by_branch[contained]["reason"]
    assert by_branch[on_main]["action"] == "deleted"
    assert "ancestor of origin/main" in by_branch[on_main]["reason"]
    assert "contained" not in by_branch[on_main]["reason"]


def test_branch_with_commits_after_its_merged_pr_head_is_kept(tmp_path: Path, monkeypatch) -> None:
    """#12043 AC-06b: a merged pull request covers only the commits up to its head, never later ones."""
    repo = _repo(tmp_path)
    branch = "claude/after-merge"
    _git(repo, "checkout", "-b", branch)
    (repo / "merged.txt").write_text("merged\n", encoding="utf-8")
    _git(repo, "add", "merged.txt")
    _git(repo, "commit", "-m", "merged work")
    merged_head = _git(repo, "rev-parse", "HEAD")
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(repo, "add", "later.txt")
    _git(repo, "commit", "-m", "work after the merge")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, candidate: (
            [cleanup.worktree_git.PullRequestState(number=9, state="MERGED", head_sha=merged_head)]
            if candidate == branch
            else [],
            None,
        ),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert _git(repo, "rev-parse", f"refs/heads/{branch}") == tip


def test_unproven_gone_branch_is_preserved(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "source-work")
    (repo / "local.txt").write_text("not merged\n", encoding="utf-8")
    _git(repo, "add", "local.txt")
    _git(repo, "commit", "-m", "local only")
    _git(repo, "checkout", "main")
    branch = "codex/unproven-gone"
    _git(repo, "branch", branch, "source-work")
    _git(repo, "push", "origin", branch)
    _git(repo, "branch", "--set-upstream-to", f"origin/{branch}", branch)
    _git(repo, "push", "origin", "--delete", branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_gone_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert "no exact merged/closed PR" in row["reason"]
    assert _git(repo, "branch", "--list", branch) != ""


def test_pr_query_failure_preserves_branch_and_reports_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/pr-query-failed"
    _gone_branch(repo, branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], "gh pr list failed: offline"),
    )

    result = cleanup.cleanup_gone_local_branches(repo, apply=True)

    assert result == [
        {
            "action": "error",
            "branch": branch,
            "head_sha": _git(repo, "rev-parse", branch),
            "reason": "upstream gone but PR state could not be verified",
            "error": "gh pr list failed: offline",
        }
    ]
    assert _git(repo, "branch", "--list", branch) != ""


def test_open_pr_preserves_gone_branch(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/open-pr"
    head_sha = _gone_branch(repo, branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: (
            [
                cleanup.worktree_git.PullRequestState(
                    number=99,
                    state="OPEN",
                    head_sha=head_sha,
                )
            ],
            None,
        ),
    )

    result = cleanup.cleanup_gone_local_branches(repo, apply=True)

    assert result[0]["action"] == "skipped"
    assert result[0]["reason"] == "upstream gone but PR #99 is OPEN"
    assert _git(repo, "branch", "--list", branch) != ""


def test_checked_out_branch_is_not_deleted(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/checked-out"
    worktree = repo / ".worktrees" / "dispatch" / "codex" / "checked-out"
    _git(repo, "worktree", "add", "-b", branch, str(worktree), "main")
    expected_head = _git(repo, "rev-parse", branch)

    error = cleanup._delete_local_branch(
        repo,
        branch=branch,
        expected_head=expected_head,
    )

    assert error is not None
    assert _git(repo, "branch", "--list", branch) != ""
    assert _git(worktree, "branch", "--show-current") == branch


def test_repository_run_fails_closed_when_hygiene_lock_is_held(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)

    with cleanup._GitHygieneLock(repo):
        result = cleanup._repo_result(repo, apply=False)

    assert result["fetch"] is None
    assert result["errors"] == [
        f"another scheduled Git hygiene run holds {repo / '.git' / 'scheduled-git-hygiene.lock'}"
    ]


def test_worktree_prune_failure_stops_repository_run(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(
        cleanup,
        "_worktree_prune",
        lambda _repo, *, apply: {
            "action": "pruned",
            "detail": "cannot prune",
            "ok": False,
        },
    )

    result = cleanup._repo_result(repo, apply=True)

    assert result["branches"] == []
    assert result["maintenance"] is None
    assert result["errors"] == ["worktree prune failed; cleanup skipped"]


def test_receipt_aggregates_both_repositories(tmp_path: Path, monkeypatch) -> None:
    public = tmp_path / "public"
    private = tmp_path / "private"

    def fake_repo_result(repo_root: Path, *, apply: bool, github=None):
        return {
            "repo_root": str(repo_root),
            "fetch": {"ok": True, "detail": None},
            "branches": [{"action": "deleted"} if repo_root == public else {"action": "skipped"}],
            "orphans": [{"path": "orphan"}] if repo_root == private else [],
            "errors": [],
            "apply": apply,
            "archive": {"archived": [{"branch": "a"}, {"branch": "b"}]} if repo_root == private else None,
        }

    def settlement_report(*, apply, github):
        assert apply
        github.degraded("github_rate_limited during settlement")
        return {"complete": True, "error": None, "unreadable": [], "trees": []}

    monkeypatch.setattr(cleanup, "_repo_result", fake_repo_result)
    monkeypatch.setattr(cleanup, "settle_terminal_worktrees", settlement_report)

    receipt = cleanup.build_receipt(
        [public, private],
        apply=True,
        observed_at="2026-07-28T20:00:00Z",
    )

    assert receipt["summary"] == {
        "repositories": 2,
        "branches_deleted": 1,
        "origin_branches_deleted": 0,
        "orphans_reported": 1,
        "errors": 0,
        "review_temp_reaped": 0,
        "review_temp_bytes_freed": 0,
        "task_scratch_reaped": 0,
        "task_scratch_bytes_freed": 0,
        "task_scratch_preserved": 0,
        "retained_count": 0,
        "interrupted_would_remove": 0,
        "retained_safety_stops": 0,
        "retained_complete": True,
        "github_degraded": True,
        "branches_deferred": 0,
        "branches_archived": 2,
    }
    assert receipt["mode"] == "apply"


def _git_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and not key.startswith("PRE_COMMIT") and key != "AGENT_NO_MERGE"
    }


def _trace_children(payload: bytes) -> list[list[str]]:
    children: list[list[str]] = []
    for line in payload.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        argv = event.get("argv")
        if event.get("event") == "child_start" and isinstance(argv, list):
            children.append([str(part) for part in argv])
    return children


def _maintenance_child(argv: list[str]) -> bool:
    return "maintenance" in argv or argv[1:3] == ["reflog", "expire"] or argv[1:3] == ["gc", "--auto"]


def _arm_auto_maintenance(repo: Path) -> None:
    """Enough loose objects that an ordinary fetch starts ``maintenance run --auto``."""
    _git(repo, "config", "gc.autoDetach", "false")
    _git(repo, "config", "maintenance.autoDetach", "false")
    _git(repo, "config", "gc.auto", "1")
    _git(repo, "config", "gc.autoPackLimit", "1")
    _git(repo, "config", "maintenance.auto", "true")
    env = _git_env()
    for index in range(20):
        proc = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=repo,
            input=f"loose-{index}-{time.time_ns()}\n",
            text=True,
            capture_output=True,
            check=False,
            env=env,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr


def test_hourly_fetch_never_starts_maintenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hourly hygiene never starts GC, including when fetch would trigger it."""
    repo = _repo(tmp_path)
    _arm_auto_maintenance(repo)
    control = tmp_path / "control.trace"
    control_env = _git_env()
    control_env["GIT_TRACE2_EVENT"] = str(control)
    probed = subprocess.run(
        ["git", "fetch", "--prune", "origin"],
        cwd=repo,
        env=control_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert probed.returncode == 0, probed.stderr
    assert any(_maintenance_child(argv) for argv in _trace_children(control.read_bytes()))
    _arm_auto_maintenance(repo)

    timeline: list[str] = []
    fetched: list[tuple[str, ...]] = []
    fetch_traces: list[bytes] = []
    trace = tmp_path / "scheduler.trace"
    real_run_git = cleanup._run_git
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))

    def spy_run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if "fetch" in args:
            timeline.append("fetch")
            fetched.append(args)
            if len(fetched) == 1:
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "",
                    "error: cannot lock ref 'refs/remotes/origin/main': is at abc123 but expected def456\n"
                    " ! def456..abc123 main -> origin/main (unable to update local ref)\n"
                    "error: fetching ref refs/remotes/origin/main failed: incorrect old value provided\n",
                )
            before = trace.stat().st_size if trace.exists() else 0
            result = real_run_git(repo_root, *args)
            fetch_traces.append(trace.read_bytes()[before:])
            return result
        if args[:2] == ("gc", "--auto"):
            timeline.append("gc")
        return real_run_git(repo_root, *args)

    monkeypatch.setattr(cleanup, "_run_git", spy_run_git)
    monkeypatch.setattr(cleanup, "_worktree_prune", lambda _repo, *, apply: {"ok": True})
    monkeypatch.setattr(cleanup, "cleanup_gone_local_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "cleanup_stale_origin_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "cleanup_untracked_local_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "find_orphaned_worktree_directories", lambda _repo: [])
    monkeypatch.setattr(cleanup, "sweep_review_temp_orphans", lambda: {"errors": 0})
    monkeypatch.setattr(
        cleanup,
        "recover_task_scratch",
        lambda *, apply, root: {"errors": 0, "candidates": 0, "reaped": 0, "bytes_freed": 0, "preserved": 0},
    )

    result = cleanup._repo_result(repo, apply=True)

    assert timeline == ["fetch", "fetch", "fetch"]
    assert fetched == [("-c", "maintenance.auto=false", "-c", "gc.auto=0", "fetch", "--prune", "origin")] * 3
    assert result["fetch"]["ok"] is True
    assert fetch_traces and not any(_maintenance_child(argv) for blob in fetch_traces for argv in _trace_children(blob))
    assert result["maintenance"]["action"] == "scheduled_separately"
    assert result["maintenance"]["ok"] is True


def test_git_maintenance_failure_is_reported(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(cleanup, "_git_maintenance", lambda _repo, *, apply: {
        "action": "ran", "ok": False, "detail": "gc failed",
    })
    result = cleanup._maintenance_repo_result(repo, apply=True)
    assert result["errors"] == ["git maintenance failed: gc failed"]


def _maintenance_repo(tmp_path: Path, monkeypatch) -> Path:
    repo = _repo(tmp_path)
    _git(repo, "config", "gc.auto", "0")
    _git(repo, "config", "maintenance.auto", "false")
    _git(repo, "config", "gc.autoDetach", "true")
    monkeypatch.setattr(cleanup, "_maintenance_limits", lambda: {
        "memory": 2 * 1024**3, "swap": 0, "cpu": 1, "tasks": 32,
    })
    return repo


def _pilot(repo, monkeypatch):
    monkeypatch.setenv("LU_LESSON_MIDX", "promisor")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(repo))
    # Keep file transport for every Git command and substitute only the fixture's origin identity.
    parse = cleanup.worktree_git._parse_github_origin
    local = (repo.parent / "origin.git").as_uri()
    monkeypatch.setattr(cleanup.worktree_git, "_parse_github_origin",
                        lambda url: learn_ukrainian_slug().split("/") if url == local else parse(url))
    monkeypatch.setattr(cleanup, "_maintenance_limits", lambda: {
        "memory": 2 * 1024**3, "swap": 0, "cpu": 1, "tasks": 32,
    })


def _commit(name, commands, parent=""):
    return (f"commit refs/heads/{name}\ncommitter Test <test@example.invalid> 1234567890 +0000\n"
            f"data 1\n{name[0]}\n{parent}{commands}\n")


def _import_pack(root, data):
    subprocess.run(
        [cleanup.GIT, "-c", "fastimport.unpackLimit=0", "fast-import", "--quiet"],
        cwd=root, input=data, text=True, env=_git_env(), check=True, timeout=30,
    )


def _blobless_base(tmp_path: Path) -> tuple[Path, Path]:
    origin, repo = tmp_path / "origin.git", tmp_path / "clone"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(origin, "config", "uploadpack.allowFilter", "true")
    _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")

    _import_pack(origin, _commit("main", "M 100644 inline base\ndata 1\nb\n"))
    _git(tmp_path, "clone", "--no-checkout", "--filter=blob:none", origin.as_uri(), str(repo))
    _git(repo, "config", "maintenance.auto", "false")
    _git(repo, "config", "gc.auto", "0")
    return origin, repo


def _blobless_siblings(tmp_path: Path) -> tuple[Path, Path]:
    origin, repo = _blobless_base(tmp_path)
    leaves = "".join(f"M 100644 :1 dir{i}/file{i}\n" for i in range(256))
    shared = _commit("shared", leaves, f"from {_git(repo, 'rev-parse', 'HEAD')}\n")
    siblings = "".join(
        _commit(k, f"M 100644 inline value\ndata {len(k)}\n{k}\n", "from refs/heads/shared\n")
        for k in [*"ABCDE", "private"]
    )
    _import_pack(repo, "blob\nmark :1\ndata 1\nx\n" + shared + siblings)
    _git(origin, "fetch", "--no-auto-maintenance", repo.as_uri(), *(f"refs/heads/{k}:refs/heads/{k}" for k in "ABCDE"))
    for branch in "ABCDE":
        _empty_child(origin, branch)
    return origin, repo


def _empty_child(origin, branch):
    tip = _git(origin, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
               "commit-tree", f"{branch}^{{tree}}", "-p", branch, "-m", "child")
    _git(origin, "update-ref", f"refs/heads/{branch}", tip)


@pytest.mark.parametrize("existing", [False, True])
def test_promisor_index_stops_local_tree_copies(tmp_path, monkeypatch, existing):
    """Only one commit crosses the wire. Local tree copies return when Git ignores the index."""
    origin, repo = _blobless_siblings(tmp_path)
    _pilot(repo, monkeypatch)
    packs = repo / ".git/objects/pack"
    index = packs / "multi-pack-index"
    ordinary, = [p for p in packs.glob("*.idx") if not p.with_suffix(".promisor").exists()]
    if existing:
        _git(repo, "multi-pack-index", "write")
        assert ordinary.name.encode() in index.read_bytes()

    def fetch(branch, *, repeat=False):
        before = set(packs.glob("*.pack"))
        trace = tmp_path / f"{branch}-{len(before)}.pack"
        config = ["-c", "core.multiPackIndex=false"] if branch == "D" else []
        ref = f"refs/remotes/origin/{branch}"
        subprocess.run(
            [cleanup.GIT, *config, "fetch", "--no-auto-maintenance", "origin", f"refs/heads/{branch}:{ref}"],
            cwd=repo, check=True, timeout=30, env={**_git_env(), "GIT_TRACE_PACKFILE": str(trace)},
        )
        tip = _git(origin, "rev-parse", branch)
        assert _git(repo, "rev-parse", ref) == tip
        added = set(packs.glob("*.pack")) - before
        if repeat:
            assert not added and not (trace.exists() and trace.stat().st_size)
            return
        wire = trace.read_bytes()
        assert wire[:4] == b"PACK" and int.from_bytes(wire[8:12]) == 1
        assert any(p.read_bytes() == wire for p in added)
        trees = set()
        for pack in added:
            rows = _git(repo, "verify-pack", "-v", str(pack)).splitlines()
            if pack.read_bytes() == wire:
                assert rows[0].split()[:2] == [tip, "commit"]
            else:
                trees.update(line.split()[0] for line in rows if line.split()[1] == "tree")
        return trees

    common = fetch("A") & fetch("B")
    assert len(common) >= 256
    fetch("B", repeat=True)
    refs = _git(repo, "show-ref")
    result = cleanup._git_maintenance(repo, apply=True)
    assert result["ok"], result
    assert _git(repo, "show-ref") == refs
    assert len(common & fetch("C")) < len(common) / 100
    assert common <= fetch("D")
    assert len(common & fetch("E")) < len(common) / 100
    assert ordinary.name.encode() not in index.read_bytes()
    assert result["index"]["status"] == "verified"
    assert result["index"]["packs"] == 5
    assert result["index"]["elapsed_seconds"] > 0 and result["index"]["cpu_seconds"] >= 0
    _git(repo, "multi-pack-index", "verify")
    _git(repo, "fsck", "--full", "--no-dangling")
    # Cross Git's auto pack threshold with reachable objects from the local branch.
    objects = _git(repo, "rev-list", "--objects", "private", "^main").splitlines()
    for row in objects[:52]:
        subprocess.run([cleanup.GIT, "pack-objects", str(packs / "pack")], cwd=repo,
                       input=row.split()[0] + "\n", text=True, check=True, capture_output=True, env=_git_env(), timeout=30)
    result = cleanup._git_maintenance(repo, apply=True)
    assert result["ok"] and result["changed"] and result["index"]["status"] == "verified", result
    _empty_child(origin, "E")
    assert len(common & fetch("E")) < len(common) / 100
    assert _git(repo, "--no-lazy-fetch", "show", "private:value") == "private"
    missing = _git(repo, "rev-list", "--objects", "--all", "--missing=print").splitlines()
    assert [row for row in missing if row.startswith("?")] == ["?" + _git(origin, "rev-parse", "main:base")]
    assert _git(repo, "show", "main:base") == "b"
    monkeypatch.setenv("LU_LESSON_MIDX", "all")
    refs = _git(repo, "show-ref")
    assert cleanup._git_maintenance(repo, apply=True)["index"]["status"] == "verified"
    assert _git(repo, "show-ref") == refs
    assert all(p.name.encode() in index.read_bytes() for p in packs.glob("*.idx"))
    _git(repo, "multi-pack-index", "verify")
    _git(repo, "fsck", "--full", "--no-dangling")


@pytest.mark.parametrize("case,status", [
    ("off", "skipped"), ("other_root", "skipped"), ("other_origin", "skipped"), ("disabled", "skipped"),
    ("full", "skipped"), ("no_filter", "skipped"), ("empty", "skipped"), ("unsupported", "skipped"),
    ("version", "skipped"), ("bitmap", "deferred"), ("chain", "deferred"), ("lock", "deferred"),
    ("incomplete", "failed"), ("symlink", "failed"), ("invalid_name", "failed"),
])
def test_promisor_index_guards(tmp_path, monkeypatch, case, status):
    """No publication outside the approved clone, over a different layout or from a broken snapshot."""
    _, repo = _blobless_base(tmp_path)
    packs = repo / ".git/objects/pack"
    marker, = packs.glob("*.promisor")
    index = packs / "multi-pack-index"
    _pilot(repo, monkeypatch)
    assert cleanup._git_maintenance(repo, apply=False)["ok"] and not index.exists()
    if case == "off":
        monkeypatch.delenv("LU_LESSON_MIDX")
    elif case == "other_root":
        monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    elif case == "other_origin":
        _git(repo, "remote", "set-url", "origin", (tmp_path / "other.git").as_uri())
    elif case == "disabled":
        _git(repo, "config", "core.multiPackIndex", "false")
    elif case == "full":
        _git(repo, "config", "remote.origin.promisor", "false")
    elif case == "no_filter":
        _git(repo, "config", "--unset", "remote.origin.partialclonefilter")
    elif case == "empty":
        marker.unlink()
    elif case == "unsupported":
        index.symlink_to(tmp_path / "absent")
    elif case == "version":
        index.write_bytes(b"MIDX\xff" + bytes(7))
    elif case == "bitmap":
        (packs / ("multi-pack-index-" + "0" * 40 + ".bitmap")).touch()
    elif case == "chain":
        (packs / "multi-pack-index.d").mkdir()
        (packs / "multi-pack-index.d/multi-pack-index-chain").touch()
    elif case == "lock":
        (packs / "multi-pack-index.lock").touch()
    elif case == "incomplete":
        (packs / ("pack-" + "0" * 40 + ".promisor")).touch()
    elif case == "symlink":
        marker.unlink()
        marker.symlink_to(marker.with_suffix(".pack"))
    elif case == "invalid_name":
        (packs / "pack-incorrect.promisor").touch()
    result = cleanup._git_maintenance(repo, apply=True)
    assert result["ok"] is (status != "failed"), result
    assert result["index"]["status"] == status and result["index"]["detail"]
    if case == "version":
        assert index.read_bytes() == b"MIDX\xff" + bytes(7)
    else:
        assert not index.exists()


@pytest.mark.parametrize("fault", ["write", "verify", "timeout", "vanished", "partial"])
def test_promisor_index_failure_reaches_receipt(tmp_path, monkeypatch, fault):
    """Failure after a good GC still fails maintenance, including exhaustion of GC's shared budget."""
    _, repo = _blobless_base(tmp_path)
    _pilot(repo, monkeypatch)
    original = cleanup._bounded_git
    gc_deadline = None

    def fail(root, fd, deadline, *args, **kwargs):
        nonlocal gc_deadline
        if args[-2:] == ("gc", "--auto"):
            gc_deadline = deadline
        if args[:2] == ("multi-pack-index", fault):
            return subprocess.CompletedProcess(args, 1, "", "injected failure")
        if args[:2] == ("multi-pack-index", "write"):
            assert deadline == gc_deadline
            if fault == "timeout":
                with patch.object(cleanup.time, "monotonic", return_value=deadline + 1):
                    return original(root, fd, deadline, *args, **kwargs)
        result = original(root, fd, deadline, *args, **kwargs)
        if args[:2] == ("multi-pack-index", "verify"):
            packs = repo / ".git/objects/pack"
            if fault == "vanished":
                next(packs.glob("*.promisor")).unlink()
            if fault == "partial":
                with (packs / "multi-pack-index").open("r+b") as index:
                    index.seek(8)
                    index.write(bytes(4))
        return result

    monkeypatch.setattr(cleanup, "_bounded_git", fail)
    result = cleanup._maintenance_repo_result(repo, apply=True)
    assert result["errors"] and not result["maintenance"]["ok"]
    if fault == "timeout":
        assert result["maintenance"]["index"]["status"] == "timeout"
    else:
        assert result["maintenance"]["index"]["status"] == "failed"
        if fault in {"write", "verify"}:
            assert fault in result["errors"][0]


def _pack_threshold(repo: Path) -> None:
    # More than Git's default autoPackLimit, all reachable and nonempty.
    for index in range(52):
        (repo / f"object-{index}").write_text(f"reachable object {index}\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "pack input")
    objects = _git(repo, "rev-list", "--objects", "--all").splitlines()
    for row in objects:
        subprocess.run(
            [cleanup.GIT, "pack-objects", str(repo / ".git/objects/pack/pack")],
            cwd=repo, input=row.split()[0] + "\n", text=True, capture_output=True,
            check=True, env=_git_env(), timeout=30,
        )


@pytest.mark.parametrize("lock_name,mode", [
    ("lu-pre-push-gate/admission.lock", "shared"),
    ("lu-pre-push-gate/admission.lock", "exclusive"),
    ("scheduled-git-hygiene.lock", "exclusive"),
])
def test_maintenance_defers_for_live_validation_and_maintenance(tmp_path: Path, monkeypatch, lock_name, mode) -> None:
    """A second process excludes maintenance through existing SH/EX admission or hygiene locks."""
    repo = _maintenance_repo(tmp_path, monkeypatch)
    lock = repo / ".git" / lock_name
    lock.parent.mkdir(exist_ok=True)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl,sys; f=open(sys.argv[1], 'a+'); "
         "fcntl.flock(f, fcntl.LOCK_SH if sys.argv[2]=='shared' else fcntl.LOCK_EX); "
         "print('ready', flush=True); sys.stdin.readline()", str(lock), mode],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        result = cleanup._git_maintenance(repo, apply=True)
        assert result["action"] == "deferred", result
        assert result["ok"] is True
        assert not (repo / ".git/gc.pid").exists()
    finally:
        holder.communicate("release\n", timeout=10)
    assert holder.returncode == 0
    result = cleanup._git_maintenance(repo, apply=True)
    assert result["ok"] is True, result
    assert result["changed"] is False


def test_foreground_maintenance_preserves_objects_and_holds_admission_in_git_tree(tmp_path: Path, monkeypatch) -> None:
    """Real repack cannot bypass admission, detach, or lose refs, staged objects or active worktrees."""
    repo = _maintenance_repo(tmp_path, monkeypatch)
    _pack_threshold(repo)
    active = tmp_path / "active"
    _git(repo, "worktree", "add", "-b", "active", str(active))
    (active / "README.md").write_text("uncommitted learner work\n")
    _git(active, "add", "README.md")
    staged = _git(active, "rev-parse", ":README.md")
    refs = _git(repo, "show-ref")
    objects = _git(repo, "rev-list", "--objects", "--all")
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    incident = repo / ".git/objects/pack/tmp_pack_incident"
    incident.write_bytes(b"preserve incident evidence")
    probe = tmp_path / "admission-proof"
    lock = repo / ".git/lu-pre-push-gate/admission.lock"
    hook = repo / ".git/hooks/pre-auto-gc"
    hook.write_text(
        f"#!{sys.executable}\nimport fcntl, os\n"
        f"lock = {str(lock)!r}\nf = open(lock, 'r+')\n"
        "try:\n fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except BlockingIOError:\n"
        f" open({str(probe)!r}, 'w').write('excluded')\n"
        "else:\n raise SystemExit('GC bypassed validation admission')\n"
    )
    hook.chmod(0o700)
    trace = tmp_path / "gc.trace"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    monkeypatch.setenv("GIT_TRACE2_CONFIG_PARAMS", "pack.threads,pack.windowMemory,pack.deltaCacheSize,gc.autoDetach")
    result = cleanup._git_maintenance(repo, apply=True)
    assert result["ok"] is True, result
    assert result["changed"] is True
    assert probe.read_text() == "excluded"
    assert _git(repo, "count-objects", "-v").split("packs: ")[1].splitlines()[0] == "1"
    assert _git(repo, "show-ref") == refs
    assert _git(repo, "rev-list", "--objects", "--all") == objects
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    _git(repo, "cat-file", "-e", staged)
    assert "error:" not in _git(repo, "fsck", "--full")
    assert (active / "README.md").read_text() == "uncommitted learner work\n"
    assert incident.read_bytes() == b"preserve incident evidence"
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    params = {(e.get("param"), e.get("value")) for e in events if e.get("event") == "def_param"}
    assert {("pack.threads", "1"), ("pack.windowmemory", "64m"), ("pack.deltacachesize", "64m"), ("gc.autodetach", "false")} <= params
    assert any("pack-objects" in child for child in _trace_children(trace.read_bytes()))
    assert _git(repo, "config", "gc.auto") == "0"
    assert _git(repo, "config", "maintenance.auto") == "false"


def test_maintenance_refuses_unbounded_and_automatic_paths_and_writes_receipt(tmp_path: Path, monkeypatch, capsys) -> None:
    """Unknown cgroups or ordinary auto-GC never silently publish successful maintenance."""
    repo = _maintenance_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(cleanup, "_maintenance_limits", lambda: None)
    receipt_dir = tmp_path / "receipts"
    assert cleanup.main(["--repo-root", str(repo), "--git-maintenance", "--apply", "--receipt-dir", str(receipt_dir)]) == 1
    receipt = json.loads(next(receipt_dir.glob("*.json")).read_text())
    assert receipt["repositories"][0]["maintenance"]["action"] == "refused_unbounded"
    assert json.loads(capsys.readouterr().out)["summary"]["errors"] == 1
    monkeypatch.setattr(cleanup, "_maintenance_limits", lambda: {"memory": 2**31, "swap": 0, "tasks": 32, "cpu": 1})
    _git(repo, "config", "maintenance.auto", "true")
    assert cleanup._git_maintenance(repo, apply=True)["action"] == "refused_automatic"
    _git(repo, "config", "maintenance.auto", "false")
    assert cleanup._git_maintenance(repo, apply=True)["ok"] is True


@pytest.mark.parametrize("escaped", [False, True])
def test_maintenance_timeout_terminates_git_tree_and_recovers(tmp_path: Path, monkeypatch, escaped: bool) -> None:
    """Timeout cleanup removes real Git ref locks; escaped pipe holders report GC failure truthfully."""
    repo = _maintenance_repo(tmp_path, monkeypatch)
    _pack_threshold(repo)
    refs = _git(repo, "show-ref")
    hook = repo / ".git/hooks/pre-auto-gc"
    pid_path = tmp_path / "hook.pid"
    hook.write_text(f"#!/bin/sh\nexec {cleanup.GIT} update-ref refs/heads/main HEAD^\n")
    transaction_hook = repo / ".git/hooks/reference-transaction"
    transaction_hook.write_text(
        f"#!{sys.executable}\nimport os, signal, sys, time\nfrom pathlib import Path\n"
        "if sys.argv[1] != 'prepared': raise SystemExit(0)\n"
        "def delay_term(*args):\n os.close(1)\n os.close(2)\n time.sleep(30)\n"
        f"if {escaped!r}: os.setsid()\n"
        "signal.signal(signal.SIGTERM, delay_term)\n"
        f"Path({str(pid_path)!r}).write_text(str(os.getpid()))\nsignal.pause()\n"
    )
    hook.chmod(0o700)
    transaction_hook.chmod(0o700)
    monkeypatch.setattr(cleanup, "GC_DEADLINE_SECONDS", 0.5)
    try:
        receipt = cleanup.build_receipt([repo], apply=True, git_maintenance=True)
    finally:
        if escaped and pid_path.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), signal.SIGKILL)
    assert receipt["repositories"][0]["maintenance"]["action"] == "timeout"
    assert receipt["summary"]["errors"] == 1
    detail = receipt["repositories"][0]["maintenance"]["detail"]
    assert "SIGTERM" in detail and "SIGKILL" in detail
    assert ("output pipes remain open" in detail) is escaped
    pid = int(pid_path.read_text())
    stat_path = Path(f"/proc/{pid}/stat")
    deadline = time.monotonic() + 5
    while True:
        try:
            state = stat_path.read_text().split(") ", 1)[1][0]
        except (FileNotFoundError, ProcessLookupError):  # a task that exits mid-read raises ESRCH
            state = None
        if state in {None, "Z"}:
            break
        assert time.monotonic() < deadline, f"GC child survived timeout: {state}"
        time.sleep(0.01)
    hook.write_text("#!/bin/sh\nexit 0\n")
    transaction_hook.write_text("#!/bin/sh\nexit 0\n")
    assert not (repo / ".git/refs/heads/main.lock").exists()
    assert _git(repo, "show-ref") == refs
    # A real ref write fails here if timeout cleanup stranded Git's lock.
    _git(repo, "update-ref", "refs/heads/main", "HEAD")
    monkeypatch.setattr(cleanup, "GC_DEADLINE_SECONDS", 30)
    result = cleanup._git_maintenance(repo, apply=True)
    assert result["ok"] is True, result
    assert result["changed"] is True
    assert _git(repo, "show-ref") == refs
    assert "error:" not in _git(repo, "fsck", "--full")


@pytest.mark.parametrize("memory,swap,tasks,cpu,expected", [
    ("2147483648", "0", "32", "100000 100000", True),
    ("max", "0", "32", "100000 100000", False),
    ("2147483648", "max", "32", "100000 100000", False),
    ("2147483648", "0", "max", "100000 100000", False),
    ("2147483648", "0", "32", "max 100000", False),
    ("garbled", "0", "32", "100000 100000", False),
    ("3221225472", "0", "32", "100000 100000", False),
    ("2147483648", "0", "64", "100000 100000", False),
    ("2147483648", "0", "32", "200000 100000", False),
    (None, "0", "32", "100000 100000", False),
])
def test_maintenance_requires_effective_kernel_bounds(tmp_path: Path, monkeypatch, memory, swap, tasks, cpu, expected) -> None:
    """Missing, unlimited and malformed controller limits cannot admit a repack."""
    root = tmp_path / "cgroup"
    group = root / "maintenance"
    group.mkdir(parents=True)
    for name, value in {"memory.max": memory, "memory.swap.max": swap, "pids.max": tasks, "cpu.max": cpu}.items():
        if value is not None:
            (group / name).write_text(value)
    proc = tmp_path / "self-cgroup"
    proc.write_text("0::/maintenance\n")
    monkeypatch.setattr(cleanup, "CGROUP_ROOT", root)
    monkeypatch.setattr(cleanup, "SELF_CGROUP", proc)
    assert (cleanup._maintenance_limits() is not None) is expected


def test_maintenance_uses_stricter_ancestor_limits(tmp_path: Path, monkeypatch) -> None:
    """An unlimited leaf can run only when every resource is bounded by an ancestor."""
    root = tmp_path / "cgroup"
    parent = root / "bounded"
    leaf = parent / "leaf"
    leaf.mkdir(parents=True)
    for name, limit in {"memory.max": "2147483648", "memory.swap.max": "0", "pids.max": "32", "cpu.max": "100000 100000"}.items():
        (parent / name).write_text(limit)
        (leaf / name).write_text("max 100000" if name == "cpu.max" else "max")
    proc = tmp_path / "self-cgroup"
    proc.write_text("0::/bounded/leaf\n")
    monkeypatch.setattr(cleanup, "CGROUP_ROOT", root)
    monkeypatch.setattr(cleanup, "SELF_CGROUP", proc)
    assert cleanup._maintenance_limits() == {"memory": 2147483648, "swap": 0, "tasks": 32, "cpu": 1}


def test_metadata_query_timeout_does_not_claim_gc_was_killed(tmp_path: Path, monkeypatch) -> None:
    """Failure before GC must describe the metadata timeout rather than invented GC termination."""
    repo = _maintenance_repo(tmp_path, monkeypatch)
    real_run = cleanup._run_git

    def slow_metadata(root, *args):
        if args[0] == "count-objects":
            raise subprocess.TimeoutExpired("git count-objects", 120)
        return real_run(root, *args)

    monkeypatch.setattr(cleanup, "_run_git", slow_metadata)
    result = cleanup._git_maintenance(repo, apply=True)
    assert result == {"action": "timeout", "ok": False, "detail": "Git metadata query exceeded its timeout"}


def test_receipt_write_is_atomic_and_private(tmp_path: Path) -> None:
    receipt = {
        "schema_version": cleanup.SCHEMA_VERSION,
        "observed_at": "2026-07-28T20:00:00Z",
        "mode": "dry_run",
        "summary": {"repositories": 0, "removed": 0, "orphans_reported": 0, "errors": 0},
        "repositories": [],
    }

    receipt_dir = tmp_path / "state" / "receipts" / "v2"
    path = cleanup.write_receipt(receipt, receipt_dir)

    assert json.loads(path.read_text(encoding="utf-8")) == receipt
    assert path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "state" / "receipts").stat().st_mode & 0o777 == 0o700
    assert receipt_dir.stat().st_mode & 0o777 == 0o700


def test_exact_merged_origin_branch_is_deleted(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    branch = "codex/merged-origin"
    # Not an ancestor of origin/main: ancestry would skip the screening read
    # and the recorded reason would be the ancestor string.
    head_sha = _unique_pushed_branch(repo, branch)

    def _prs(_repo: Path, candidate: str | None):
        if candidate != branch:
            return [], None
        return (
            [
                cleanup.worktree_git.PullRequestState(
                    number=77,
                    state="MERGED",
                    head_sha=head_sha,
                )
            ],
            None,
        )

    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", _prs)

    applied = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    assert applied[0]["action"] == "deleted"
    assert "exact head of MERGED PR #77" in applied[0]["reason"]
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert branch not in remote_heads.splitlines()


def _unique_pushed_branch(repo: Path, branch: str) -> str:
    _git(repo, "checkout", "-b", branch)
    filename = branch.replace("/", "-") + ".txt"
    (repo / filename).write_text(branch + "\n", encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", branch)
    head_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-u", "origin", branch)
    _git(repo, "checkout", "main")
    return head_sha


def _closed_pr(number: int, head_sha: str) -> cleanup.worktree_git.PullRequestState:
    return cleanup.worktree_git.PullRequestState(
        number=number,
        state="CLOSED",
        head_sha=head_sha,
    )


def test_closed_pr_exact_head_with_matching_pull_ref_is_deleted(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/closed-durable"
    head_sha = _unique_pushed_branch(repo, branch)
    _git(tmp_path / "origin.git", "update-ref", "refs/pull/88/head", head_sha)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, candidate: ([_closed_pr(88, head_sha)], None) if candidate == branch else ([], None),
    )
    # The closed pull request's one linked issue is closed (the retro rule's delete condition).
    closed = cleanup.PullRecord(88, "CLOSED", branch, head_sha, (("o/r", 5, "CLOSED"),), True, False)
    monkeypatch.setattr(_PerBranchPullIndex, "record", lambda _self, number: closed if number == 88 else None)

    applied = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    row = next(item for item in applied if item["branch"] == branch)
    assert row["action"] == "deleted"
    assert row["reason"] == "origin head; exact head of CLOSED PR #88, its linked issues are closed"
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert branch not in remote_heads.splitlines()


def test_closed_pr_exact_head_with_mismatched_pull_ref_is_kept(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/closed-mismatch"
    head_sha = _unique_pushed_branch(repo, branch)
    main_sha = _git(repo, "rev-parse", "main")
    _git(tmp_path / "origin.git", "update-ref", "refs/pull/89/head", main_sha)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, candidate: ([_closed_pr(89, head_sha)], None) if candidate == branch else ([], None),
    )

    applied = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    row = next(item for item in applied if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert "refs/pull/89/head" in row["reason"]
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert branch in remote_heads.splitlines()


def test_closed_pr_exact_head_ls_remote_error_is_kept(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    branch = "codex/closed-ls-remote-error"
    head_sha = _unique_pushed_branch(repo, branch)
    _git(tmp_path / "origin.git", "update-ref", "refs/pull/90/head", head_sha)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, candidate: ([_closed_pr(90, head_sha)], None) if candidate == branch else ([], None),
    )
    real_run_git = cleanup._run_git

    def fail_pull_ref(repo_root: Path, *args: str):
        if any(arg.startswith("refs/pull/") for arg in args):
            return subprocess.CompletedProcess(
                ["git", *args],
                128,
                "",
                "fatal: could not read from remote repository",
            )
        return real_run_git(repo_root, *args)

    monkeypatch.setattr(cleanup, "_run_git", fail_pull_ref)

    applied = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    row = next(item for item in applied if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert "refs/pull/90/head" in row["reason"]
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert branch in remote_heads.splitlines()


def test_unique_unproven_origin_branch_is_preserved(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "codex/unique-origin")
    (repo / "unique.txt").write_text("unique\n", encoding="utf-8")
    _git(repo, "add", "unique.txt")
    _git(repo, "commit", "-m", "unique")
    _git(repo, "push", "-u", "origin", "codex/unique-origin")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == "codex/unique-origin")
    assert row["action"] == "skipped"
    assert "no exact merged/closed PR" in row["reason"]
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert "codex/unique-origin" in remote_heads


def test_untracked_ancestor_local_branch_is_deleted(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    branch = "claude/old-local"
    _git(repo, "branch", branch, "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    assert result[0]["action"] == "deleted"
    assert "ancestor of origin/main" in result[0]["reason"]
    assert _git(repo, "branch", "--list", branch) == ""


def test_merged_branch_tracking_origin_main_is_deleted(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): a merged branch whose upstream is origin/main was in neither local pass and stayed."""
    repo = _repo(tmp_path)
    _git(repo, "branch", "--track", "claude/merged", "origin/main")
    _git(repo, "checkout", "-b", "claude/unmerged", "--track", "origin/main")
    (repo / "unique.txt").write_text("keep me\n", encoding="utf-8")
    _git(repo, "add", "unique.txt")
    _git(repo, "commit", "-m", "unpublished")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda _repo, _branch: ([], None))

    rows = {row["branch"]: row for row in cleanup.cleanup_untracked_local_branches(repo, apply=True)}

    assert rows["claude/merged"]["action"] == "deleted"
    assert rows["claude/unmerged"]["action"] == "skipped"
    assert _git(repo, "branch", "--list", "claude/merged") == ""
    assert "claude/merged" not in (repo / ".git" / "config").read_text()  # its settings went too
    assert _git(repo, "branch", "--list", "claude/unmerged") != ""


@pytest.mark.parametrize("running", [(frozenset({"claude/live"}), None), (None, "running-task check unavailable (OSError)")])
def test_local_branch_of_a_running_task_is_kept(tmp_path: Path, monkeypatch, running) -> None:
    """Defect class (#3080): deleting a branch a live task still names, or guessing when that is unknown."""
    repo = _repo(tmp_path)
    _git(repo, "branch", "claude/live", "main")
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda _repo, _branch: ([], None))
    monkeypatch.setattr(cleanup, "_running_task_branches", lambda _repo: running)

    row = cleanup.cleanup_untracked_local_branches(repo, apply=True)[0]

    assert row["action"] == "skipped" and "running" in row["reason"]
    assert _git(repo, "branch", "--list", "claude/live") != ""


def test_branch_that_moves_at_the_moment_of_deletion_is_kept(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): the SHA check and the deletion were two steps, so a commit in between lost its only ref."""
    repo = _repo(tmp_path)
    _git(repo, "branch", "--track", "claude/merged", "origin/main")
    new_tip = _git(repo, "commit-tree", "-p", "main", "-m", "unpublished", "main^{tree}")
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda _repo, _branch: ([], None))

    def move_first(run, is_delete):
        def wrapped(*args, **kwargs):
            if is_delete(args):
                _git(repo, "update-ref", "refs/heads/claude/merged", new_tip)
            return run(*args, **kwargs)
        return wrapped

    monkeypatch.setattr(cleanup, "_run_git", move_first(cleanup._run_git, lambda args: args[1] == "update-ref"))
    monkeypatch.setattr(cleanup.worktree_git, "_run",
                        move_first(cleanup.worktree_git._run, lambda args: args[0][:3] == ["git", "branch", "-D"]))

    row = cleanup.cleanup_untracked_local_branches(repo, apply=True)[0]

    assert row["action"] == "error" and row["error"]
    assert _git(repo, "rev-parse", "claude/merged") == new_tip


def test_branch_checked_out_at_the_moment_of_deletion_is_put_back(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): a checkout after the in-use check was left on a branch that no longer existed."""
    repo, tree = _repo(tmp_path), tmp_path / "tree"
    _git(repo, "branch", "--track", "claude/merged", "origin/main")
    tip = _git(repo, "rev-parse", "claude/merged")
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda _repo, _branch: ([], None))
    run = cleanup._run_git

    def check_out_first(repo_root, *args):
        if args[:1] == ("update-ref",) and "-d" in args:
            _git(repo, "worktree", "add", str(tree), "claude/merged")
        return run(repo_root, *args)

    monkeypatch.setattr(cleanup, "_run_git", check_out_first)
    row = cleanup.cleanup_untracked_local_branches(repo, apply=True)[0]

    assert row["action"] != "deleted"
    assert _git(tree, "rev-parse", "claude/merged", "HEAD").split() == [tip, tip]
    assert _git(repo, "config", "branch.claude/merged.merge") == "refs/heads/main"


def test_branch_of_a_paused_rebase_is_kept(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): a paused rebase detaches HEAD, so the branch it still owns looked free and was deleted."""
    repo, tree = _repo(tmp_path), tmp_path / "tree"
    _git(repo, "worktree", "add", "--track", "-b", "claude/paused", str(tree), "origin/main")
    paused = subprocess.run(["git", "rebase", "--root", "--exec", "false"], cwd=tree, check=False,
                            capture_output=True, timeout=30)
    assert paused.returncode != 0 and _git(tree, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda _repo, _branch: ([], None))

    row = next(row for row in cleanup.cleanup_untracked_local_branches(repo, apply=True) if row["branch"] == "claude/paused")

    assert row["action"] == "skipped" and "in-progress operation (rebase-merge)" in row["reason"]
    assert _git(repo, "branch", "--list", "claude/paused") != ""
    _git(tree, "rebase", "--abort")
    _git(repo, "worktree", "remove", str(tree))
    assert cleanup.cleanup_untracked_local_branches(repo, apply=True)[0]["action"] == "deleted"


def test_rescue_ref_with_unique_commit_and_no_pr_is_skipped(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "rescue/x")
    (repo / "unique.txt").write_text("keep me\n", encoding="utf-8")
    _git(repo, "add", "unique.txt")
    _git(repo, "commit", "-m", "unique rescue")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == "rescue/x")
    assert row["action"] == "skipped"
    assert "agent scratch ref" in row["reason"]
    assert "tip not contained" in row["reason"]
    assert _git(repo, "branch", "--list", "rescue/x") != ""


def test_scratch_ref_on_another_origin_ref_is_deleted(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature/landed")
    (repo / "landed.txt").write_text("on origin\n", encoding="utf-8")
    _git(repo, "add", "landed.txt")
    _git(repo, "commit", "-m", "landed elsewhere")
    _git(repo, "push", "-u", "origin", "feature/landed")
    _git(repo, "checkout", "main")
    branch = "rescue/copied"
    _git(repo, "branch", branch, "feature/landed")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "deleted"
    assert "contained in a remote ref" in row["reason"]
    assert _git(repo, "branch", "--list", branch) == ""
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert "feature/landed" in remote_heads.splitlines()


def test_scratch_ref_is_skipped_when_remote_containment_git_errors(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "rescue/unreadable")
    (repo / "unreadable.txt").write_text("do not drop\n", encoding="utf-8")
    _git(repo, "add", "unreadable.txt")
    _git(repo, "commit", "-m", "unreadable containment")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )
    real_run_git = cleanup._run_git

    def flaky_run_git(repo_root: Path, *args: str):
        if "--contains" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout="",
                stderr="fatal: containment check failed",
            )
        return real_run_git(repo_root, *args)

    monkeypatch.setattr(cleanup, "_run_git", flaky_run_git)

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == "rescue/unreadable")
    assert row["action"] == "skipped"
    assert "tip not contained" in row["reason"]
    assert _git(repo, "branch", "--list", "rescue/unreadable") != ""


def test_scratch_ref_on_stale_origin_ref_is_kept(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature/landed")
    (repo / "landed.txt").write_text("on origin\n", encoding="utf-8")
    _git(repo, "add", "landed.txt")
    _git(repo, "commit", "-m", "landed elsewhere")
    _git(repo, "push", "-u", "origin", "feature/landed")
    _git(repo, "checkout", "main")
    branch = "rescue/copied"
    _git(repo, "branch", branch, "feature/landed")
    # The remote branch is deleted but the local tracking ref is never pruned:
    # refs/remotes/origin/feature/landed is now a stale cache.
    _git(tmp_path / "origin.git", "update-ref", "-d", "refs/heads/feature/landed")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert "tip not contained" in row["reason"]
    assert _git(repo, "branch", "--list", branch) != ""


def test_scratch_ref_is_kept_when_live_remote_check_errors(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature/landed")
    (repo / "landed.txt").write_text("on origin\n", encoding="utf-8")
    _git(repo, "add", "landed.txt")
    _git(repo, "commit", "-m", "landed elsewhere")
    _git(repo, "push", "-u", "origin", "feature/landed")
    _git(repo, "checkout", "main")
    branch = "rescue/copied"
    _git(repo, "branch", branch, "feature/landed")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )
    real_run_git = cleanup._run_git

    def flaky_run_git(repo_root: Path, *args: str):
        if "ls-remote" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout="",
                stderr="fatal: unable to connect to origin",
            )
        return real_run_git(repo_root, *args)

    monkeypatch.setattr(cleanup, "_run_git", flaky_run_git)

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert "tip not contained" in row["reason"]
    assert _git(repo, "branch", "--list", branch) != ""


def test_fetch_failure_keeps_remote_containment_deletions(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    # Ancestor-of-origin/main proof and other-origin-ref proof both rely on
    # local tracking refs, so a failed fetch must keep every one of them.
    ancestor_branch = "claude/review-9"
    _git(repo, "branch", ancestor_branch, "main")
    _git(repo, "checkout", "-b", "feature/landed")
    (repo / "landed.txt").write_text("on origin\n", encoding="utf-8")
    _git(repo, "add", "landed.txt")
    _git(repo, "commit", "-m", "landed elsewhere")
    _git(repo, "push", "-u", "origin", "feature/landed")
    _git(repo, "checkout", "main")
    contained_branch = "rescue/copied"
    _git(repo, "branch", contained_branch, "feature/landed")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True, fetch_ok=False)

    for branch in (ancestor_branch, contained_branch):
        row = next(item for item in result if item["branch"] == branch)
        assert row["action"] == "skipped"
        assert "fetch_failed_no_remote_proof" in row["reason"]
        assert _git(repo, "branch", "--list", branch) != ""


def test_fetch_failure_keeps_origin_head_deletions(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature/landed")
    (repo / "landed.txt").write_text("on origin\n", encoding="utf-8")
    _git(repo, "add", "landed.txt")
    _git(repo, "commit", "-m", "landed elsewhere")
    _git(repo, "push", "-u", "origin", "feature/landed")
    _git(repo, "checkout", "main")
    _git(repo, "branch", "-D", "feature/landed")
    _git(repo, "branch", "rescue/copied", "origin/feature/landed")
    _git(repo, "push", "origin", "rescue/copied")
    _git(repo, "branch", "-D", "rescue/copied")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_stale_origin_branches(repo, apply=True, fetch_ok=False)

    row = next(item for item in result if item["branch"] == "rescue/copied")
    assert row["action"] == "skipped"
    assert "fetch_failed_no_remote_proof" in row["reason"]
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert "rescue/copied" in remote_heads.splitlines()


def test_repo_result_fetch_failure_keeps_and_reports(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    branch = "claude/review-9"
    _git(repo, "branch", branch, "main")
    # Break the remote so this run's `fetch --prune` fails.
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    monkeypatch.setattr(cleanup.worktree_git, "_live_cwd_paths", lambda _repo: set())
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )
    monkeypatch.setattr(cleanup, "cleanup_stale_origin_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "find_orphaned_worktree_directories", lambda _repo: [])
    monkeypatch.setattr(cleanup, "_git_maintenance", lambda _repo, *, apply: {"ok": True})
    monkeypatch.setattr(cleanup, "sweep_review_temp_orphans", lambda: {"errors": 0})

    result = cleanup._repo_result(repo, apply=True)

    assert result["fetch"]["ok"] is False
    assert any("fetch failed" in error for error in result["errors"])
    row = next(item for item in result["branches"] if item["branch"] == branch)
    assert row["action"] == "skipped"
    assert "fetch_failed_no_remote_proof" in row["reason"]
    assert _git(repo, "branch", "--list", branch) != ""

    # The same fail-closed result applies to mixed diagnostics and a failed
    # retry. Returning a successful local ref lookup would hide the fetch error.
    args = ("-c", "maintenance.auto=false", "-c", "gc.auto=0", "fetch", "--prune", "origin")
    race = "error: fetching ref refs/remotes/origin/main failed: incorrect old value provided\n"
    failed = subprocess.CompletedProcess(args, 1, "", "fatal: ordinary fetch failure\n")
    for diagnostic in (
        failed.stderr,
        race + failed.stderr,
        race + "remote: error: remote failure\n",
        race + " ! [rejected] other -> origin/other (non-fast-forward)\n",
        race.replace("origin/main", "origin/other"),
        "",
    ):
        mixed = subprocess.CompletedProcess(args, 1, "", diagnostic)
        with patch.object(cleanup, "_run_git", return_value=mixed) as fetch:
            assert cleanup._fetch_origin(repo) is mixed
            fetch.assert_called_once_with(repo, *args)
    for diagnostic in (
        race,
        "error: cannot lock ref 'refs/remotes/origin/main': is at abc123 but expected def456\n",
    ):
        with patch.object(
            cleanup, "_run_git", side_effect=[subprocess.CompletedProcess(args, 1, "", diagnostic), failed]
        ) as fetch:
            assert cleanup._fetch_origin(repo) is failed
            assert fetch.call_count == 2
            assert all(call.args == (repo, *args) for call in fetch.call_args_list)


def test_origin_scratch_ref_is_not_deleted_for_containing_itself(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "rescue/only-here")
    (repo / "only.txt").write_text("remote only\n", encoding="utf-8")
    _git(repo, "add", "only.txt")
    _git(repo, "commit", "-m", "only on this remote ref")
    _git(repo, "push", "-u", "origin", "rescue/only-here")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    row = next(item for item in result if item["branch"] == "rescue/only-here")
    assert row["action"] == "skipped"
    assert "tip not contained" in row["reason"]
    remote_heads = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert "rescue/only-here" in remote_heads.splitlines()


def test_oversized_or_leading_zero_review_branch_number_is_not_a_pr_number() -> None:
    """Defect class: an oversized or leading-zero PR number in a review branch name is not treated as a PR number."""
    assert cleanup._review_checkout_pr_number("pr-7020") == 7020
    assert cleanup._review_checkout_pr_number("review-9") == 9
    assert cleanup._review_checkout_pr_number("pr-42-review") == 42
    assert cleanup._review_checkout_pr_number("review-42-tmp") == 42
    assert cleanup._review_checkout_pr_number("pr-" + "9" * 19) == int("9" * 19)

    rejected = (
        "pr-0",
        "pr-01",
        "pr-007",
        "review-01",
        "pr-01-review",
        "review-007-tmp",
        "pr-" + "1" + "0" * 19,
        "review-" + "9" * 20 + "-tmp",
        "pr-" + "0" * 19,
    )
    for branch in rejected:
        assert cleanup._review_checkout_pr_number(branch) is None


def test_review_checkout_unrelated_commit_is_preserved(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "pr-7020")
    (repo / "review.txt").write_text("review\n", encoding="utf-8")
    _git(repo, "add", "review.txt")
    _git(repo, "commit", "-m", "review tip")
    _git(repo, "checkout", "main")
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )
    monkeypatch.setattr(
        cleanup,
        "_query_pr_by_number",
        lambda _repo, number: (
            [
                cleanup.worktree_git.PullRequestState(
                    number=number,
                    state="MERGED",
                    head_sha="0" * 40,
                )
            ],
            None,
        ),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    assert result[0]["action"] == "skipped"
    assert "no exact merged/closed PR" in result[0]["reason"]
    assert _git(repo, "branch", "--list", "pr-7020") != ""


def test_review_checkout_exact_merged_head_is_deleted(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    branch = "pr-7020"
    _git(repo, "branch", branch, "main")
    head_sha = _git(repo, "rev-parse", branch)
    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )
    monkeypatch.setattr(
        cleanup,
        "_query_pr_by_number",
        lambda _repo, number: (
            [
                cleanup.worktree_git.PullRequestState(
                    number=number,
                    state="MERGED",
                    head_sha=head_sha,
                )
            ],
            None,
        ),
    )

    result = cleanup.cleanup_untracked_local_branches(repo, apply=True)

    assert result[0]["action"] == "deleted"
    assert "exact head of MERGED PR #7020" in result[0]["reason"]
    assert _git(repo, "branch", "--list", branch) == ""


def test_dry_run_zero_repo_mutation(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    remote = tmp_path / "origin.git"

    # Add a stale refspec that reconcile_fetch_refspecs would prune if apply=True
    _git(
        repo,
        "config",
        "--add",
        "remote.origin.fetch",
        "+refs/heads/gone-head:refs/remotes/origin/gone-head",
    )
    config_before = (repo / ".git" / "config").read_text(encoding="utf-8")
    refs_before = _git(repo, "for-each-ref")

    # Push a new commit to remote directly, so if fetch was called, refs would change
    work_clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(remote), str(work_clone))
    _git(work_clone, "config", "user.email", "remote@example.invalid")
    _git(work_clone, "config", "user.name", "Remote User")
    _git(work_clone, "checkout", "-b", "remote-feature")
    (work_clone / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(work_clone, "add", "feature.txt")
    _git(work_clone, "commit", "-m", "remote feature")
    _git(work_clone, "push", "origin", "remote-feature")

    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    result = cleanup._repo_result(repo, apply=False)

    # 1. Fetch was not run in dry-run
    assert result["fetch"] is None
    # 2. Refspec reconcile was dry-run (not applied)
    assert result["fetch_refspecs"] is not None
    assert result["fetch_refspecs"]["applied"] is False
    assert "+refs/heads/gone-head:refs/remotes/origin/gone-head" in result["fetch_refspecs"]["pruned"]

    # 3. .git/config is completely unmodified
    config_after = (repo / ".git" / "config").read_text(encoding="utf-8")
    assert config_after == config_before

    # 4. Git refs in local repo are completely unmodified (new remote-feature ref was NOT fetched)
    refs_after = _git(repo, "for-each-ref")
    assert refs_after == refs_before
    assert "remote-feature" not in refs_after


def test_report_mode_preserves_review_temp_orphans(tmp_path: Path, monkeypatch) -> None:
    """Report/dry-run mode must never mutate filesystem or delete review temp orphans."""
    repo = _repo(tmp_path)
    tmp_base = tmp_path / "scratch"
    tmp_base.mkdir()
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_base))
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_base))

    from lu_machinery.review.isolation import REVIEW_TEMP_ROOT_MANIFEST_NAME, _write_review_temp_root_marker

    root = Path(tempfile.mkdtemp(prefix="lu-review-snap-", dir=tmp_base))
    _write_review_temp_root_marker(root, prefix="lu-review-snap-")
    manifest_path = root / REVIEW_TEMP_ROOT_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["owner_pid"] = 999999
    manifest["created_at_epoch"] = 1000.0
    manifest_path.chmod(0o600)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(
        cleanup.worktree_git,
        "_query_pr_states",
        lambda _repo, _branch: ([], None),
    )

    # In report/dry-run mode (apply=False), root MUST NOT be reaped
    result_dry = cleanup._repo_result(repo, apply=False)
    assert result_dry.get("review_temp_sweep") is None
    assert root.exists(), "review temp orphan was deleted during report-only dry-run!"

    # In apply mode (apply=True), root IS reaped
    result_apply = cleanup._repo_result(repo, apply=True)
    assert result_apply.get("review_temp_sweep") is not None
    assert result_apply["review_temp_sweep"]["roots_reaped"] == 1
    assert not root.exists(), "review temp orphan should be reaped during apply mode"


def test_build_public_summary_zero_path_dumps(tmp_path: Path) -> None:
    receipt = {
        "schema_version": cleanup.SCHEMA_VERSION,
        "observed_at": "2026-09-06T20:00:00Z",
        "mode": "dry_run",
        "summary": {
            "repositories": 2,
            "branches_deleted": 1,
            "origin_branches_deleted": 0,
            "orphans_reported": 0,
            "errors": 0,
            "review_temp_reaped": 0,
            "review_temp_bytes_freed": 0,
        },
        "repositories": [
            {
                "repo_root": "/home/secret/host/learn-ukrainian",
                "branches": [{"branch": "codex/t1", "action": "deleted", "reason": "merged"}],
                "origin_branches": [],
                "orphans": [],
                "errors": [],
            },
            {
                "repo_root": "/home/secret/host/learn-ukrainian-infra-private",
                "branches": [],
                "origin_branches": [],
                "orphans": [
                    {
                        "path": "/home/secret/host/learn-ukrainian-infra-private/.worktrees/dispatch/claude/t2",
                        "reason": "unregistered worktree with missing gitdir",
                    },
                ],
                "errors": ["permission denied"],
            },
        ],
    }

    receipt_path = Path("/home/secret/state/receipts/v2/20260906T200000Z-abcdef123456.json")
    public = cleanup.build_public_summary(receipt, receipt_path)

    assert public["receipt_id"] == "20260906T200000Z-abcdef123456.json"
    assert "learn-ukrainian" in public["repositories"]
    assert "learn-ukrainian-infra-private" in public["repositories"]
    assert public["summary"]["branches_deleted"] == 1
    assert public["repositories"]["learn-ukrainian"]["branches_deleted"] == 1
    assert public["repositories"]["learn-ukrainian-infra-private"]["orphans_reported"] == 1
    assert public["repositories"]["learn-ukrainian-infra-private"]["errors"] == 1

    # Verify zero host paths dumped anywhere
    dumped = json.dumps(public)
    assert "/home/secret" not in dumped
    assert ".worktrees" not in dumped
    assert "t1" not in dumped
    assert "t2" not in dumped


def _stub_repo_hooks(monkeypatch) -> None:
    monkeypatch.setattr(cleanup, "_worktree_prune", lambda _repo, *, apply: {"ok": True})
    monkeypatch.setattr(cleanup.worktree_git, "_live_cwd_paths", lambda _repo: set())
    monkeypatch.setattr(cleanup, "cleanup_gone_local_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "cleanup_stale_origin_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "cleanup_untracked_local_branches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cleanup, "find_orphaned_worktree_directories", lambda _repo: [])
    monkeypatch.setattr(cleanup, "_git_maintenance", lambda _repo, *, apply: {"ok": True})
    monkeypatch.setattr(cleanup, "sweep_review_temp_orphans", lambda: {"errors": 0})


def _plant_dead_orphan(root: Path, *, age_s: float) -> Path:
    """Allocate a lease whose owner is a fake dead pid and age it."""
    scratch = task_scratch.allocate("8738-orphan", root=root)
    (scratch.payload_dir / "atlas.db").write_bytes(b"x" * 4096)
    scratch.lease["owner"] = {"pid": 2_000_000_000, "start_time": 1, "boot_id": scratch.lease["owner"]["boot_id"]}
    task_scratch._write_lease_at(scratch._dir_fd, scratch.lease)
    scratch.preserve()
    past = time.time() - age_s
    for path in [scratch.path, *scratch.path.rglob("*")]:
        os.utime(path, (past, past))
    return scratch.path


def test_scheduled_dry_run_reports_task_scratch_without_mutation(tmp_path: Path, monkeypatch) -> None:
    root = Path(os.environ["LU_SCRATCH_ROOT"])
    orphan = _plant_dead_orphan(root, age_s=10 * 3600)
    repo = _repo(tmp_path)
    _stub_repo_hooks(monkeypatch)

    result = cleanup._repo_result(repo, apply=False)

    assert orphan.is_dir()
    recovery = result["task_scratch_recovery"]
    assert recovery["candidates"] == 1
    assert recovery["reaped"] == 0
    assert recovery["errors"] == 0
    assert "entries" not in recovery
    assert str(orphan) not in json.dumps(result["task_scratch_recovery"])


def test_scheduled_apply_reclaims_proven_orphan_and_reports_counts_only(tmp_path: Path, monkeypatch) -> None:
    root = Path(os.environ["LU_SCRATCH_ROOT"])
    state = Path(os.environ["LU_STATE_ROOT"])
    orphan = _plant_dead_orphan(root, age_s=10 * 3600)
    release_orphan = _plant_dead_orphan(state, age_s=10 * 3600)
    live = task_scratch.allocate("8738-live", root=root)  # lock held: must be preserved
    repo = _repo(tmp_path)
    _stub_repo_hooks(monkeypatch)
    try:
        result = cleanup._repo_result(repo, apply=True)
    finally:
        live.preserve()

    assert not orphan.exists()
    assert not release_orphan.exists()
    assert live.path.is_dir()
    recovery = result["task_scratch_recovery"]
    assert recovery["reaped"] == 2
    assert recovery["bytes_freed"] >= 8192
    assert recovery["preserved_by_reason"] == {"in_use": 1}
    assert recovery["errors"] == 0
    assert result["errors"] == []

    receipt = cleanup.build_receipt([repo], apply=True, observed_at="2026-09-24T20:00:00Z")
    public = cleanup.build_public_summary(receipt, None)
    assert public["summary"]["task_scratch_reaped"] == 0  # second pass: already reclaimed
    serialized = json.dumps(public)
    assert str(root) not in serialized
    assert str(state) not in serialized
    assert "8738-orphan" not in serialized


def test_scheduled_recovery_failure_is_reported_not_fatal(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    _stub_repo_hooks(monkeypatch)

    def boom(*, apply: bool, root: Path):
        raise RuntimeError("namespace exploded")

    monkeypatch.setattr(cleanup, "recover_task_scratch", boom)
    result = cleanup._repo_result(repo, apply=False)
    assert any("task scratch recovery failed" in error for error in result["errors"])
    assert "task_scratch_recovery" not in result


def test_origin_branch_deleted_by_someone_else_is_already_absent_not_an_error(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    branch = "gh-readonly-queue/main/pr-1-abc"
    _git(repo, "branch", branch, "main")
    _git(repo, "push", "origin", branch)
    head_sha = _git(repo, "rev-parse", branch)

    def _prs(_repo: Path, candidate: str | None):
        if candidate != branch:
            return [], None
        # The merge queue drops its temporary branch while cleanup is running.
        _git(tmp_path / "origin.git", "update-ref", "-d", f"refs/heads/{branch}")
        return (
            [cleanup.worktree_git.PullRequestState(number=1, state="MERGED", head_sha=head_sha)],
            None,
        )

    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", _prs)

    rows = cleanup.cleanup_stale_origin_branches(repo, apply=True)

    row = next(item for item in rows if item["branch"] == branch)
    assert row["action"] == "already_absent"
    assert row["error"] is None


def test_origin_deletion_requires_a_fresh_pr_read_and_live_head(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a deletion proceeding without the final freshness and ownership check.

    A screening result must not satisfy the read immediately before deletion.
    An ancestor whose fresh read is OPEN stays. An ancestor whose live HEAD
    moved stays even when that fresh read has no open pull request.
    """
    repo = _repo(tmp_path)
    reopened = "codex/reopened"
    reopened_sha = _unique_pushed_branch(repo, reopened)
    ancestor_open = "codex/ancestor-open"
    ancestor_moved = "codex/ancestor-moved"
    _git(repo, "branch", ancestor_open, "main")
    _git(repo, "branch", ancestor_moved, "main")
    _git(repo, "push", "origin", ancestor_open, ancestor_moved)
    calls: list[str] = []

    def _prs(_repo: Path, candidate: str | None):
        calls.append(candidate or "")
        if candidate == reopened:
            state = "MERGED" if calls.count(reopened) == 1 else "OPEN"
            return ([cleanup.worktree_git.PullRequestState(number=3, state=state, head_sha=reopened_sha)], None)
        if candidate == ancestor_open:
            return ([cleanup.worktree_git.PullRequestState(number=4, state="OPEN", head_sha=reopened_sha)], None)
        if candidate == ancestor_moved:
            _git(tmp_path / "origin.git", "update-ref", f"refs/heads/{ancestor_moved}", reopened_sha)
            return [], None
        return [], None

    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", _prs)

    rows = cleanup.cleanup_stale_origin_branches(repo, apply=True)
    by_branch = {row["branch"]: row for row in rows}

    assert calls.count(reopened) == 2
    assert by_branch[reopened]["action"] == "skipped"
    assert "OPEN" in by_branch[reopened]["reason"]
    assert calls.count(ancestor_open) == 1
    assert by_branch[ancestor_open]["action"] == "skipped"
    assert "OPEN" in by_branch[ancestor_open]["reason"]
    assert calls.count(ancestor_moved) == 1
    assert by_branch[ancestor_moved]["action"] == "error"
    assert by_branch[ancestor_moved]["error"] == "origin HEAD changed during cleanup"
    remote = _git(tmp_path / "origin.git", "for-each-ref", "--format=%(refname:short)")
    assert reopened in remote.splitlines()
    assert ancestor_open in remote.splitlines()
    assert ancestor_moved in remote.splitlines()


@pytest.fixture
def rescue_repo(tmp_path: Path, monkeypatch):
    repo = _repo(tmp_path)
    worktree = repo / ".worktrees" / "dispatch" / "test" / "terminal"
    _git(repo, "worktree", "add", "-b", "test/terminal", str(worktree))
    tasks = repo / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setattr(cleanup.worktree_git, "control_plane_root", lambda _repo: repo)
    return repo, worktree, tasks


@pytest.mark.parametrize("schema", [1, 2])
@pytest.mark.parametrize("case", ["dirty", "unpushed", "clean", "running", "recent", "missing"])
def test_terminal_report_filters_and_never_writes(rescue_repo, schema: int, case: str, monkeypatch) -> None:
    """Defect classes: lost terminal work, active/recent false positives, and rescue writes."""
    repo, worktree, tasks = rescue_repo
    if case == "unpushed":
        (worktree / "README.md").write_text("unpublished commit\n")
        _git(worktree, "commit", "-am", "unpublished")
    if case in {"dirty", "running", "recent"}:
        (worktree / "README.md").write_text("uncommitted\n")
        (worktree / "new.txt").write_text("untracked\n")
    record = {
        "schema_version": schema,
        "task_id": "terminal",
        "status": "running" if case == "running" else "failed",
        "finished_at": (datetime.now(UTC) - timedelta(hours=5 if case == "recent" else 7)).isoformat(),
        "worktree_branch": "test/terminal",
        "worktree_path": str(worktree),
    }
    if case == "missing":
        record["finished_at"] = None
    directory = tasks if schema == 2 else tasks / "archive"
    directory.mkdir(exist_ok=True)
    task_file = directory / "terminal.json"
    task_file.write_text(json.dumps(record))
    if case == "missing":
        _git(repo, "worktree", "remove", str(worktree))
    calls = []
    real_git = cleanup.safe_git

    def inspect(args, **kwargs):
        calls.append(args[0])
        return real_git(args, **kwargs)

    monkeypatch.setattr(cleanup, "safe_git", inspect)
    before_refs = _git(repo, "show-ref")
    before_status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    before_record = task_file.read_bytes()
    before_work = _git(worktree, "status", "--porcelain") if worktree.exists() else None
    monkeypatch.setenv("GIT_DIR", str(tasks))
    report = cleanup.report_terminal_worktrees(repo)
    expected = case in {"dirty", "unpushed"}
    assert report["summary"]["candidate"] == int(expected)
    if expected:
        (row,) = report["tasks"]
        assert row == {
            "task_id": "terminal",
            "action": "report",
            "branch": "test/terminal",
            "worktree_path": ".worktrees/dispatch/test/terminal",
            "dirty": 2 if case == "dirty" else 0,
            "unpushed": int(case == "unpushed"),
            "age_seconds": row["age_seconds"],
        }
        assert 7 * 3600 <= row["age_seconds"] < 8 * 3600
    else:
        assert report["tasks"] == []
    assert set(calls) <= {"status", "rev-list", "rev-parse"}
    assert _git(repo, "show-ref") == before_refs
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == before_status
    assert task_file.read_bytes() == before_record
    if before_work is not None:
        assert _git(worktree, "status", "--porcelain") == before_work
        if case == "dirty":
            assert (worktree / "README.md").read_text() == "uncommitted\n"
            assert (worktree / "new.txt").read_text() == "untracked\n"


@pytest.mark.parametrize("status", ["done", "dry_run"])
@pytest.mark.parametrize("archived", [False, True])
def test_terminal_record_without_worktree_is_skipped(rescue_repo, monkeypatch, status: str, archived: bool) -> None:
    repo, _worktree, tasks = rescue_repo
    directory = tasks / "archive" if archived else tasks
    directory.mkdir(exist_ok=True)
    (directory / "no-worktree.json").write_text(
        json.dumps({"status": status, "finished_at": None, "worktree_path": None, "cwd": str(repo)})
    )
    monkeypatch.setattr(cleanup.worktree_git, "_live_cwd_paths", lambda _repo: set())
    result = cleanup._repo_result(repo, apply=True)
    assert result["errors"] == []
    assert result["rescue"] == {"summary": {"candidate": 0}, "tasks": []}


def test_rescue_skips_indexed_missing_trees_without_losing_shared_or_damaged_rows(rescue_repo, monkeypatch):
    """Matching by task name loses borrowers. Reading every payload defeats the folder filter."""
    from lu_machinery.orchestration import task_record_store

    repo, tree, tasks = rescue_repo
    archive = tasks / "archive"
    archive.mkdir()
    (tree / "dirty").touch()
    _git(tree, "commit", "--allow-empty", "-m", "unpublished")
    unrecorded = tree.with_name("unrecorded")
    _git(repo, "worktree", "add", "-b", "test/unrecorded", str(unrecorded))
    (unrecorded / "dirty").touch()
    now = datetime.now(UTC)
    old = (now - timedelta(hours=8)).isoformat()

    def write(directory, name, path, **extra):
        data = dict(schema_version=2, task_id=name, status="done", finished_at=old, worktree_path=path)
        target = directory / f"{name}.json"
        target.write_text(json.dumps(data | extra))
        os.utime(target, (1, 1))
        return target

    absent = set()
    for directory in (tasks, archive):
        for i in range(70):
            absent.add(write(directory, f"gone-{i}", str(tree.with_name(f"gone-{i}"))))
    write(tasks, "owner", str(tree))
    write(tasks, "held", str(tree), worktree_retention_hold=True)
    write(tasks, "recent", str(tree), finished_at=(now - timedelta(hours=5)).isoformat())
    write(tasks, "outside", str(repo.parent))
    absent.add(write(tasks, "pathless", None))
    write(archive, "borrower", str(tree.relative_to(repo)))
    damaged = write(archive, "damaged", None)
    # Seed the real sorted index, then invalidate one previously excluded entry.
    list(task_record_store.iter_indexed_task_records(tasks, include_archive=True, strict=True))
    damaged.write_bytes(b"{")
    reads = set()
    read = task_record_store._read_regular_with_stat

    def observe(path, *args, **kwargs):
        reads.add(path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(task_record_store, "_read_regular_with_stat", observe)
    report = cleanup.report_terminal_worktrees(repo)
    assert report["summary"] == {"candidate": 2}
    assert [(row["task_id"], row["action"]) for row in report["tasks"]] == [
        ("owner", "report"), ("borrower", "report"), ("damaged", "error"),
    ]
    for row in report["tasks"][:2]:
        assert (row["worktree_path"], row["dirty"], row["unpushed"]) == (str(tree.relative_to(repo)), 1, 1)
    assert (unrecorded / "dirty").is_file()
    assert not reads.intersection(absent)


def test_rescue_does_not_block_archive_moves_during_git(rescue_repo, monkeypatch):
    """Git probes must neither block a move nor report the moved record a second time."""
    import fcntl

    repo, tree, tasks = rescue_repo
    (tasks / "probe.json").write_text(json.dumps({
        "task_id": "probe", "status": "done", "finished_at": "2000-01-01T00:00:00Z", "worktree_path": str(tree),
    }))
    (tree / "dirty").touch()
    inspect = cleanup._inspect_terminal_git
    archive = tasks / "archive"
    archive.mkdir()

    def probe(*args):
        descriptor = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (tasks / "probe.json").exists():
                (tasks / "probe.json").rename(archive / "probe.json")
        finally:
            os.close(descriptor)
        return inspect(*args)

    monkeypatch.setattr(cleanup, "_inspect_terminal_git", probe)
    assert cleanup.report_terminal_worktrees(repo)["summary"] == {"candidate": 1}
    assert (archive / "probe.json").is_file()


def test_rescue_report_survives_a_listed_terminal_record_moving(tmp_path, monkeypatch):
    """Defect class: archiving a listed terminal task yields a false rescue error."""
    monkeypatch.setattr(cleanup.worktree_git, "control_plane_root", lambda repo: repo)
    tasks = tmp_path / "batch_state" / "tasks"
    hot = tasks / "retired.json"
    archived = tasks / "archive" / hot.name
    archived.parent.mkdir(parents=True)
    hot.write_text(json.dumps({"task_id": "retired", "status": "done"}))
    from lu_machinery.orchestration import task_record_store

    read_bytes = task_record_store._read_regular_with_stat

    def archive_before_read(path, identity=None):
        if path == hot and hot.exists():
            hot.rename(archived)
        return read_bytes(path, identity)

    monkeypatch.setattr(task_record_store, "_read_regular_with_stat", archive_before_read)

    assert cleanup.report_terminal_worktrees(tmp_path) == {"summary": {"candidate": 0}, "tasks": []}
    assert archived.is_file()


@pytest.mark.parametrize("failure", ["json", "recursion", "path_type", "read", "git", "finished_at"])
def test_rescue_read_errors_reach_caller_without_crashing(rescue_repo, monkeypatch, failure: str) -> None:
    """Defect classes: unreadable records, failed Git probes, and suppressed unknown finish metadata on real targets."""
    repo, worktree, tasks = rescue_repo
    task = tasks / "broken.json"
    task.write_text(
        "{"
        if failure == "json"
        else json.dumps(
            {
                "status": "failed",
                "finished_at": None if failure == "finished_at" else "2000-01-01T00:00:00Z",
                "worktree_path": 42 if failure == "path_type" else str(worktree),
            }
        )
    )
    if failure == "finished_at":
        companion = tasks / "stale.json"
        companion.write_text(json.dumps({"status": "failed", "finished_at": None, "worktree_path": None}))
        before_task = task.read_bytes()
        before_companion = companion.read_bytes()
    if failure == "recursion":
        task.write_text("[" * 10000 + "]" * 10000)
    if failure == "read":
        real_read = Path.read_bytes

        def read(path, *args, **kwargs):
            if path == task:
                raise PermissionError("synthetic read refusal")
            return real_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_bytes", read)
    if failure == "git":
        monkeypatch.setattr(cleanup, "safe_git", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(cleanup.worktree_git, "_live_cwd_paths", lambda _repo: set())
    result = cleanup._repo_result(repo, apply=True)
    (row,) = result["rescue"]["tasks"]
    assert row["action"] == "error"
    assert row["error"] in result["errors"]
    assert result["rescue"]["summary"] == {"candidate": 0}
    if failure == "finished_at":
        assert row["task_id"] == "broken"
        assert result["errors"] == [row["error"]]
        assert task.read_bytes() == before_task
        assert companion.read_bytes() == before_companion
        assert worktree.exists()


@pytest.mark.parametrize("mode", ["apply", "dry_run", "disabled"])
def test_caller_reports_without_delegate_script(rescue_repo, monkeypatch, mode: str) -> None:
    """Defect classes: dependency on deleted delegate and bypass of the reaper kill switch."""
    repo, worktree, tasks = rescue_repo
    (worktree / "README.md").write_text("uncommitted\n")
    (tasks / "terminal.json").write_text(
        json.dumps(
            {
                "task_id": "terminal",
                "status": "done",
                "finished_at": "2000-01-01T00:00:00Z",
                "worktree_path": str(worktree.relative_to(repo)),
            }
        )
    )
    monkeypatch.setenv("LU_REAPER_DISABLED", "1" if mode == "disabled" else "0")
    monkeypatch.setattr(cleanup.worktree_git, "_live_cwd_paths", lambda _repo: set())
    result = cleanup._repo_result(repo, apply=mode != "dry_run")
    assert result["errors"] == []
    assert (worktree / "README.md").read_text() == "uncommitted\n"
    if mode == "apply":
        assert result["rescue"]["summary"] == {"candidate": 1}
    else:
        assert result["rescue"] is None


def test_systemd_timer_does_not_leave_both_root_cleanup_on_four_hour_cadence() -> None:
    """A slow or randomized timer leaves eligible resources past the hourly sweep.

    The repository list comes from the fleet registry (``--fleet-repos``), never a hard-coded
    second checkout; ``--repo-root`` names only the checkout the wrapper resolves its interpreter from.
    """
    import configparser

    packaging = Path(__file__).resolve().parents[2] / "packaging" / "systemd"
    timer = configparser.ConfigParser()
    timer.read(packaging / "learn-ukrainian-worktree-gc.timer")
    assert timer["Timer"]["OnCalendar"] == "hourly"
    assert timer["Timer"].get("RandomizedDelaySec", "0") == "0"
    assert "OnUnitActiveSec" not in timer["Timer"]
    assert timer["Timer"]["OnBootSec"] == "15min"
    assert timer["Timer"]["Persistent"] == "true"
    assert timer["Timer"]["Unit"] == "learn-ukrainian-worktree-gc.service"
    service = configparser.ConfigParser()
    service.read(packaging / "learn-ukrainian-worktree-gc.service")
    assert service["Service"]["ExecStart"] == (
        "@REPO_ROOT@/.venv/bin/python -c 'import os,sys; from importlib.resources import files; "
        'os.execvp("bash", ["bash", str(files("lu_machinery.orchestration")'
        '.joinpath("run_scheduled_worktree_cleanup.sh")), *sys.argv[1:]])\''
        " --repo-root @REPO_ROOT@ --fleet-repos --apply"
    )


def test_atomic_write_keeps_replace_error_when_unlink_fails(tmp_path, monkeypatch, caplog):
    """Defect class: temp unlink failure replaced the atomic write error."""

    def fail_replace(*args, **kwargs):
        raise OSError("injected replace failure")

    def fail_unlink(self, missing_ok=False):
        raise OSError("injected unlink failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with (
        caplog.at_level("WARNING", logger="lu_machinery.orchestration.scheduled_worktree_cleanup"),
        pytest.raises(OSError, match="injected replace failure") as raised,
    ):
        cleanup.atomic_write(tmp_path / "out.json", b"{}")
    assert any("injected unlink failure" in note for note in raised.value.__notes__)
    assert "atomic write cleanup failed" in caplog.text


def _branch_sweep_git(repo, *args):
    from lu_machinery.hygiene import branch_sweep

    return branch_sweep._git(repo, *args)


@pytest.mark.parametrize(
    ("run", "push"),
    [
        (cleanup._run_git, ("push", "--force-with-lease=refs/heads/x:" + "a" * 40, "origin", ":refs/heads/x")),
        (_branch_sweep_git, ("push", "--porcelain", "--force-with-lease=refs/heads/x:" + "a" * 40, "origin", ":refs/heads/x")),
    ],
    ids=["scheduled_worktree_cleanup", "branch_sweep"],
)
def test_selector_failure_during_host_deletion_push_is_a_typed_refusal(tmp_path, monkeypatch, run, push):
    """Defect class: a selector failure during push escapes as an uncaught exception instead of a typed refusal."""
    from lu_machinery.common.git_credentials import SELECTOR_ENV
    from lu_machinery.dispatcher import write_boundary

    def boundary_git(cwd, *args, network=False, **kwargs):
        if args[:2] == ("remote", "get-url"):
            return "https://github.com/learn-ukrainian/machinery.git\n"
        raise AssertionError(f"pushed without a trusted selector: {args}")

    monkeypatch.setattr(write_boundary, "_git", boundary_git)
    monkeypatch.delenv(SELECTOR_ENV, raising=False)

    result = run(tmp_path, *push)

    assert result.returncode == 1
    assert result.stderr.startswith("host deletion refused: fleet repository selector")


@pytest.mark.parametrize("host_kind", ["main", "peer"])
def test_scheduled_cleanup_reports_live_task_overrun_on_either_host_and_preserves_recovery(tmp_path, monkeypatch, capsys, host_kind):
    """Defect class (#3198 AC-03): running task storage overrun on main or peer goes unreported, spams, leaks paths, or breaks live output/recovery."""
    from lu_machinery.config_layer import CONFIG_DIR_ENV
    from lu_machinery.dispatcher import environment, scratch

    (cfg_dir := tmp_path / "cfg").mkdir(mode=0o700)
    (cfg_dir / "task_log_retention.yaml").write_text("task_storage:\n  limit_bytes: 32768\n")
    (scratch_base := tmp_path / "var-tmp").mkdir()
    state, tasks = cleanup.state_root(), cleanup.state_root() / "batch_state" / "tasks"
    for k, v in ((CONFIG_DIR_ENV, str(cfg_dir)), ("LU_TASKS_DIR", str(tasks))):
        monkeypatch.setenv(k, v)
    sent: list[tuple[str, str, tuple[str, ...]]] = []
    for target, name, val in ((environment, "TASK_SCRATCH_BASE", scratch_base), (environment, "TASK_SCRATCH_PATH_MAX", 4096),
                              (cleanup.disk_watermark_alert, "resolve_hygiene_owner", lambda *_a, **_kw: cleanup.disk_watermark_alert.OwnerRoute("turn-hygiene2", active_hygiene_owner=True, stream_id="epic:5703", reason="active_hygiene_turn")),
                              (cleanup.disk_watermark_alert, "fleet_comms_publisher", lambda _r: lambda m, k, r: sent.append((m, k, r))),
                              (cleanup, "build_receipt", lambda *_a, **_kw: {"observed_at": "2026-12-27T13:00:00Z", "summary": {"errors": 0}, "repositories": []}),
                              (cleanup, "batch_state_retention_reports", lambda *_a, **_kw: []), (cleanup, "sweep_sessions", lambda **_kw: {"summary": {"errors": 0}}),
                              (cleanup, "disk_watermark_alert_report", lambda _d: {"detail": "ok", "errors": 0})):
        monkeypatch.setattr(target, name, val)
    tid, nonce = f"runaway-{host_kind}", "b" * 32
    scratch_id = scratch.create(tid)
    (payload := scratch_base / tid / "dump.bin").write_bytes(b"x" * 40960)
    for name, size in (("big\n\x1b" + "x" * 100, 80000), ("middle", 40000), ("small", 20000), ("tiny", 1000)):
        (folder := payload.parent / name / "nested").mkdir(parents=True)
        (folder / "data").write_bytes(b"private-data" * size)
    if host_kind == "main":
        for d in (tasks / "logs", tasks / f"{tid}.artifacts"):
            d.mkdir(parents=True)
        art_file, log_file, rec_file = tasks / f"{tid}.artifacts" / "out.bin", tasks / "logs" / f"{tid}.stdout.log", tasks / f"{tid}.json"
        rec = {"schema_version": 2, "task_id": tid, "run_nonce": nonce, "status": "running", "mode": "workspace-write", "task_scratch": scratch_id, "log_paths": {"stdout": str(log_file)}}
    else:
        out_dir = state / "hands" / "runs" / ("c" * 24) / "launches" / "1" / "out"
        (task_dir := out_dir / ".task").joinpath(f"{tid}.artifacts").mkdir(parents=True)
        art_file, log_file, rec_file = task_dir / f"{tid}.artifacts" / "out.bin", out_dir / "stdout", task_dir / "task.json"
        rec = {"schema_version": 2, "task_id": tid, "run_nonce": nonce, "status": "running", "mode": "workspace-write"}
    for p, data in ((art_file, b"a" * 8192), (log_file, b"live-stdout\n")):
        p.write_bytes(data)
    rec_file.write_text(json.dumps(rec))
    argv = ["--repo-root", str(tmp_path), "--apply", "--receipt-dir", str(tmp_path / "receipts"), "--alert-state-dir", str(tmp_path / "alerts")]
    preview = ["--task-storage-only", "--alert-state-dir", str(tmp_path / "alerts")]
    assert cleanup.main(preview) == 0 and json.loads(capsys.readouterr().out)["would_notify"] == [tid]
    assert not sent and not (tmp_path / "alerts").exists()
    assert cleanup.main(argv) == 0
    pub = json.loads(capsys.readouterr().out)
    assert pub["task_storage"] == {"limit_bytes": 32768, "running_tasks": 1, "overruns": 1, "incomplete": 0, "complete": True, "alert_errors": 0} and str(tmp_path) not in json.dumps(pub)
    assert len(sent) == 2 and sent[0][2] == ("turn-hygiene2",) and tid in sent[0][0] and "largest: scratch" in sent[0][0] and str(tmp_path) not in sent[0][0]
    assert sent[1][2] == (tid,)
    message = sent[1][0]
    assert message.index("big") < message.index("middle") < message.index("small")
    assert all(part not in message for part in ("tiny", "private-data", str(tmp_path), "\x1b", "x" * 65))
    assert all(part in message for part in ("32768", "finished copies", "hard links", "changed files"))
    assert cleanup.main(preview) == 0 and json.loads(capsys.readouterr().out)["would_notify"] == []
    assert cleanup.main(argv) == 0 and len(sent) == 2 and payload.read_bytes() == b"x" * 40960 and art_file.read_bytes() == b"a" * 8192 and log_file.read_bytes() == b"live-stdout\n"
    assert cleanup.task_storage_alert_report(tmp_path / "alerts", {"errors": ["task_storage_unavailable:OSError"], "overruns": [], "incomplete_tasks": []}, publish_to=lambda m, k, r: sent.append((m, k, r)))["reported"] == 0
    assert cleanup.main(argv) == 0 and len(sent) == 2
    capsys.readouterr()
    rec_file.write_text(json.dumps({**rec, "status": "done", "task_scratch": scratch_id}))
    scratch.settle(settled := {**rec, "status": "done", "task_scratch": scratch_id}, lambda: True)
    assert settled["task_scratch_disposition"] == "removed" and not (scratch_base / tid).exists()
    assert cleanup.main(argv) == 0 and json.loads(capsys.readouterr().out)["task_storage"]["overruns"] == 0 and not (tmp_path / "alerts" / cleanup.TASK_STORAGE_ALERT_STATE_NAME).exists()


def test_screening_reads_origin_once_and_refuses_a_retargeted_delete(tmp_path, monkeypatch):
    origins = []
    current = "o/first"

    def identity(root):
        origins.append(root)
        return current

    monkeypatch.setattr(cleanup, "_repository_key", identity)
    monkeypatch.setattr(cleanup, "_checked_out_branches", lambda _: set())
    monkeypatch.setattr(cleanup, "_untracked_local_branches", lambda _: [("codex/test", "a" * 40)])
    monkeypatch.setattr(cleanup, "_running_task_branches", lambda _: (frozenset(), None))
    merged = cleanup.worktree_git.PullRequestState(9, "MERGED", "a" * 40)
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda *_: ([merged], None))
    monkeypatch.setattr(cleanup, "_delete_local_branch", lambda *a, **kw: pytest.fail("origin changed"))
    github = cleanup.GitHubReads()
    assert cleanup.cleanup_untracked_local_branches(tmp_path, apply=False, github=github)[0]["action"] == "would_delete"
    assert origins == [tmp_path]
    current = "o/second"
    with pytest.raises(RuntimeError, match="origin changed"):
        cleanup.cleanup_untracked_local_branches(tmp_path, apply=True, github=github)


def test_closed_heads_share_diagnostic_read_but_deletion_needs_live_pull_ref(tmp_path, monkeypatch):
    heads = [(f"topic-{n}", str(n) * 40) for n in (1, 2, 3)]
    pulls = [cleanup.PullRecord(n, "CLOSED", name, sha, (("o/r", n, "CLOSED" if n == 3 else "OPEN"),), True, False)
             for n, (name, sha) in enumerate(heads, 1)]
    index = cleanup.PullIndex("o/r", pulls)
    monkeypatch.setattr(cleanup, "_read_pull_index", lambda _: (index, None))
    monkeypatch.setattr(cleanup, "_query_protected_branches", lambda _: (frozenset(), None))
    monkeypatch.setattr(cleanup, "_running_task_branches", lambda _: (frozenset(), None))
    monkeypatch.setattr(cleanup, "_checked_out_branches", lambda _: set())
    monkeypatch.setattr(cleanup, "_untracked_local_branches", lambda _: heads)
    monkeypatch.setattr(cleanup, "_branch_is_origin_main_ancestor", lambda *_: False)
    monkeypatch.setattr(cleanup, "_delete_local_branch", lambda *a, **kw: pytest.fail("pull ref disappeared"))
    reads = []

    def remote(_root, *args):
        if args[0] == "rev-list":
            return subprocess.CompletedProcess(args, 1, "", "")
        assert args[:2] == ("ls-remote", "origin")
        reads.append(args[2:])
        lines = [f"{pull.head_sha}\trefs/pull/{pull.number}/head" for pull in pulls]
        return subprocess.CompletedProcess(args, 0, "\n".join(lines) if len(reads) == 1 else "", "")

    monkeypatch.setattr(cleanup, "_run_git", remote)
    rows = cleanup.cleanup_untracked_local_branches(tmp_path, apply=True)
    assert [row["action"] for row in rows] == ["skipped"] * 3
    assert reads[1:] and set(reads[1:]) == {("refs/pull/3/head",)}


def test_closed_heads_fall_back_to_exact_read_when_bulk_times_out(tmp_path, monkeypatch):
    reads = []

    def remote(root, *args):
        reads.append(args[-1])
        if "*" in args[-1]:
            raise subprocess.TimeoutExpired(args, 120)
        return subprocess.CompletedProcess(args, 0, f"{'a' * 40}\t{args[-1]}\n", "")

    monkeypatch.setattr(cleanup, "_run_git", remote)
    github = cleanup.GitHubReads()
    for number in (7, 8):
        gate = github.closed_gate(tmp_path, None, number, "a" * 40)
        assert gate is not None and gate[0] is None
    assert reads == ["refs/pull/*/head", "refs/pull/7/head", "refs/pull/8/head"]


def test_gone_upstreams_screened_together_and_rechecked_on_delete(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
    _git(tmp_path, "remote", "add", "origin", ".")
    for name in ("live", "gone", "back"):
        _git(tmp_path, "branch", name)
        _git(tmp_path, "config", f"branch.{name}.remote", "origin")
        _git(tmp_path, "config", f"branch.{name}.merge", f"refs/heads/{name}")
    _git(tmp_path, "update-ref", "refs/remotes/origin/live", "HEAD")
    sha = _git(tmp_path, "rev-parse", "HEAD")
    calls = []
    original = cleanup._run_git

    def observe(root, *args):
        calls.append(args[0])
        return original(root, *args)

    monkeypatch.setattr(cleanup, "_run_git", observe)
    assert [row[0] for row in cleanup._gone_local_branches(tmp_path)] == ["back", "gone"]
    assert "show-ref" not in calls

    def merged(root, branch):
        _git(root, "update-ref", "refs/remotes/origin/back", "HEAD")
        return [cleanup.worktree_git.PullRequestState(9, "MERGED", sha)], None

    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", merged)
    monkeypatch.setattr(cleanup, "_running_task_branches", lambda _: (frozenset(), None))
    result = cleanup.cleanup_gone_local_branches(tmp_path, apply=True)
    assert {row["branch"]: row["action"] for row in result} == {"back": "skipped", "gone": "deleted"}
    assert _git(tmp_path, "rev-parse", "back") == sha


def test_host_sweeps_run_once_for_fleet_and_retry_an_incomplete_pass(tmp_path, monkeypatch):
    reviews = []
    recoveries = []
    _stub_repo_hooks(monkeypatch)
    monkeypatch.setattr(cleanup, "_fetch_origin", lambda _: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(cleanup, "settle_unrecorded_worktrees", lambda *a, **kw: [])
    monkeypatch.setattr(cleanup, "report_terminal_worktrees", lambda _: {"tasks": []})
    monkeypatch.setattr(cleanup, "archive_expired_branches", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(cleanup.fetch_refspecs, "reconcile_fetch_refspecs", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(cleanup, "sweep_review_temp_orphans", lambda: reviews.append(1) or {"errors": 0})
    monkeypatch.setattr(cleanup, "configured_state_root", lambda: None)
    monkeypatch.setattr(cleanup, "recover_task_scratch",
                        lambda **kw: recoveries.append(kw["root"]) or {"errors": int(len(recoveries) == 1)})
    github = cleanup.GitHubReads()
    results = []
    for i in range(3):
        repo = tmp_path / str(i)
        (repo / ".git").mkdir(parents=True)
        results.append(cleanup._repo_result_unlocked(repo, apply=True, github=github))
    assert [len(row["errors"]) for row in results] == [1, 0, 0]
    assert len(reviews) == len(recoveries) == 2
    assert "task_scratch_recovery" in results[1]
    assert "task_scratch_recovery" not in results[2]


def test_ancestor_screen_skips_negative_probes_but_moved_main_vetoes_deletion(tmp_path, monkeypatch):
    heads = [(f"topic-{n}", str(n) * 40) for n in (1, 2, 3)]
    monkeypatch.setattr(cleanup, "_read_pull_index", lambda _: (cleanup.PullIndex("o/r", []), None))
    monkeypatch.setattr(cleanup, "_running_task_branches", lambda _: (frozenset(), None))
    monkeypatch.setattr(cleanup, "_checked_out_branches", lambda _: set())
    monkeypatch.setattr(cleanup, "_untracked_local_branches", lambda _: heads)
    monkeypatch.setattr(cleanup, "_delete_local_branch", lambda *a, **kw: pytest.fail("stale ancestry"))
    probes = []

    def history(root, *args):
        probes.append(args)
        if args[0] == "rev-list":
            return subprocess.CompletedProcess(args, 0, heads[2][1] + "\n", "")
        assert args[0] == "merge-base"
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(cleanup, "_run_git", history)
    rows = cleanup.cleanup_untracked_local_branches(tmp_path, apply=True)
    assert [row["action"] for row in rows] == ["skipped"] * 3
    assert [args[2] for args in probes if args[0] == "merge-base"] == [heads[2][1]]


def test_receipt_keeps_deleted_branch_when_origin_changes_mid_pass(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-b", "main")
    sha = "a" * 40
    branches = [("codex/first", sha), ("codex/second", sha)]
    merged = cleanup.worktree_git.PullRequestState(9, "MERGED", sha)
    monkeypatch.setattr(cleanup.fetch_refspecs, "reconcile_fetch_refspecs", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(cleanup, "_fetch_origin", lambda _: subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(cleanup, "_worktree_prune", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(cleanup, "report_terminal_worktrees", lambda _: {"tasks": []})
    monkeypatch.setattr(cleanup, "_checked_out_branches", lambda _: set())
    monkeypatch.setattr(cleanup, "_origin_heads", lambda _: [])
    monkeypatch.setattr(cleanup, "_gone_local_branches", lambda _: [])
    monkeypatch.setattr(cleanup, "_untracked_local_branches", lambda _: branches)
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda *_: ([merged], None))
    monkeypatch.setattr(cleanup, "_running_task_branches", lambda _: (frozenset(), None))
    monkeypatch.setattr(cleanup, "settle_terminal_worktrees", lambda **kw: {"error": None, "trees": [], "complete": True})
    deleted = []
    monkeypatch.setattr(cleanup, "_repository_key", lambda _: "o/second" if deleted else "o/first")
    monkeypatch.setattr(cleanup, "_delete_local_branch", lambda _, *, branch, expected_head: deleted.append(branch))

    receipt = cleanup.build_receipt([tmp_path], apply=True, observed_at="2026-01-01T00:00:00Z")
    result = receipt["repositories"][0]
    assert "origin changed during cleanup" in result["errors"]
    assert deleted == ["codex/first"]
    assert [(row["branch"], row["action"]) for row in result["branches"]] == [("codex/first", "deleted")]
    assert receipt["summary"]["branches_deleted"] == sum(result["classes"].values()) == 1


def test_kept_runs_report_falls_back_to_cto_when_no_hygiene_owner_active(tmp_path, monkeypatch):
    """Defect class (#3170): overdue kept runs fail hourly cleanup instead of notifying the fallback owner once."""
    from lu_machinery.dispatcher import placement

    tasks = tmp_path / "tasks"
    index = placement.ChargeIndex(placement.state_directory(tasks))
    run_hash = "1" * 24
    journal = index._path("peer", "kept-fallback", "a" * 32).with_suffix(".kept")
    journal.parent.mkdir(parents=True)
    journal.write_text(
        json.dumps(
            {
                "task": "kept-fallback",
                "nonce": "a" * 32,
                "h": run_hash,
                "reason": "placement_import_refused:digest_mismatch",
                "since": 1000.0,
                "bytes": 2500,
            }
        ),
        encoding="utf-8",
    )
    fallback = cleanup.disk_watermark_alert.OwnerRoute(
        recipient="claude-cto",
        active_hygiene_owner=False,
        reason="no_active_hygiene_lease",
    )
    sent: list[tuple[str, str, tuple[str, ...]]] = []
    monkeypatch.setattr(cleanup.disk_watermark_alert, "resolve_hygiene_owner", lambda _root: fallback)
    monkeypatch.setattr(
        cleanup.disk_watermark_alert,
        "fleet_comms_publisher",
        lambda _root: lambda body, key, recipients: sent.append((body, key, recipients)),
    )

    first = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 86401.0)
    assert first == {"count": 1, "gb": pytest.approx(2500 / 1e9), "unknown_sizes": 0, "errors": 0}
    assert len(sent) == 1
    body, key, recipients = sent[0]
    assert recipients == ("claude-cto",)
    assert key == f"lu-kept-run-{run_hash}"
    assert "kept-fallback" in body and "2500" in body and "digest_mismatch" in body
    assert "claude-cto" in body and "no_active_hygiene_lease" in body
    assert json.loads(journal.read_text(encoding="utf-8"))["sent"] is True

    second = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 90000.0)
    assert second == {"count": 1, "gb": pytest.approx(2500 / 1e9), "unknown_sizes": 0, "errors": 0}
    assert len(sent) == 1


def test_kept_runs_report_counts_publish_error_without_marking_sent(tmp_path, monkeypatch):
    """Defect class (#3170): failed delivery marks a kept run sent or silently clears the error."""
    from lu_machinery.dispatcher import placement

    tasks = tmp_path / "tasks"
    index = placement.ChargeIndex(placement.state_directory(tasks))
    run_hash = "2" * 24
    journal = index._path("peer", "kept-retry", "b" * 32).with_suffix(".kept")
    journal.parent.mkdir(parents=True)
    journal.write_text(
        json.dumps(
            {
                "task": "kept-retry",
                "nonce": "b" * 32,
                "h": run_hash,
                "reason": "placement_import_refused:digest_mismatch",
                "since": 1000.0,
                "bytes": 4096,
            }
        ),
        encoding="utf-8",
    )
    fallback = cleanup.disk_watermark_alert.OwnerRoute(
        recipient="claude-cto",
        active_hygiene_owner=False,
        reason="no_active_hygiene_lease",
    )
    attempts: list[tuple[str, str, tuple[str, ...]]] = []

    def flaky_publish(body: str, key: str, recipients: tuple[str, ...]) -> None:
        attempts.append((body, key, recipients))
        if len(attempts) == 1:
            raise cleanup.backup_failure_alert.AlertError("fleet_comms delivery failed")

    monkeypatch.setattr(cleanup.disk_watermark_alert, "resolve_hygiene_owner", lambda _root: fallback)
    monkeypatch.setattr(cleanup.disk_watermark_alert, "fleet_comms_publisher", lambda _root: flaky_publish)

    first = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 86401.0)
    assert first["errors"] == 1 and first["count"] == 1
    assert len(attempts) == 1
    assert not json.loads(journal.read_text(encoding="utf-8")).get("sent")

    second = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 90000.0)
    assert second["errors"] == 0 and second["count"] == 1
    assert len(attempts) == 2
    assert attempts[0][0] == attempts[1][0]
    assert attempts[0][1] == attempts[1][1] == f"lu-kept-run-{run_hash}"
    assert attempts[0][2] == attempts[1][2] == ("claude-cto",)
    assert json.loads(journal.read_text(encoding="utf-8"))["sent"] is True

    third = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 93600.0)
    assert third["errors"] == 0 and len(attempts) == 2


def _idempotent_kept_publisher() -> tuple[
    cleanup.disk_watermark_alert.RecipientPublisher,
    list[tuple[tuple[str, ...], str, str]],
]:
    committed: dict[str, tuple[str, tuple[str, ...]]] = {}
    deliveries: list[tuple[tuple[str, ...], str, str]] = []

    def publish(body: str, key: str, recipients: tuple[str, ...]) -> None:
        payload = (body, recipients)
        if key in committed:
            if committed[key] != payload:
                raise cleanup.backup_failure_alert.IdempotencyConflictError("fleet_comms delivery exited 3")
            return
        committed[key] = payload
        deliveries.append((recipients, body, key))

    return publish, deliveries


def _install_isolated_kept_fleet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    state_root_dir: Path,
    stderr_sink: list[str] | None = None,
    stderr_prefix: str = "",
) -> Path:
    """Redirect Fleet Comms CLI calls from both publishers to an isolated AuthorityService under ``tmp_path``."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    state_root_dir.mkdir(parents=True, exist_ok=True)
    state_root_dir.chmod(0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_dir.chmod(0o700)
    authority_root = tmp_path / "authority"
    with AuthorityService(root=authority_root) as service:
        service.create_channel("cto")
    sandbox_ctx = tmp_path / "sandbox-state.v1.json"
    sandbox_ctx.write_text(
        json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state_root_dir.resolve())}),
        encoding="utf-8",
    )
    sandbox_ctx.chmod(0o600)
    real_run = subprocess.run

    def isolated_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[0] == sys.executable
        assert command[1:4] == ["-I", "-m", "lu_machinery.fleet_comms"]
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": os.environ.get("HOME", str(tmp_path)),
            "LU_CONFIG_DIR": str(config_dir),
            "LU_HOST_CONTEXT": str(sandbox_ctx),
        }
        completed = real_run(
            [sys.executable, *command[1:], "--root", str(authority_root)],
            **{**kwargs, "cwd": state_root_dir, "env": env},
        )
        if stderr_prefix and completed.returncode != 0:
            completed = subprocess.CompletedProcess(
                completed.args,
                completed.returncode,
                stdout=completed.stdout,
                stderr=stderr_prefix + (completed.stderr or ""),
            )
        if stderr_sink is not None:
            stderr_sink.append(completed.stderr or "")
        return completed

    monkeypatch.setattr(cleanup.disk_watermark_alert.subprocess, "run", isolated_run)
    monkeypatch.setattr(cleanup.backup_failure_alert.subprocess, "run", isolated_run)
    monkeypatch.setattr(cleanup, "state_root", lambda: state_root_dir)
    return authority_root


@pytest.mark.parametrize("mutation", ["placement_reason", "size", "fallback_reason", "owner"])
def test_kept_runs_report_recovers_after_sent_write_failure_across_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """Defect class (#3170): any field changing between Fleet commit and sent write conflicts or duplicates notices."""
    from lu_machinery.dispatcher import placement

    tasks = tmp_path / "tasks"
    index = placement.ChargeIndex(placement.state_directory(tasks))
    run_hash = "3" * 24
    journal = index._path("peer", f"kept-{mutation}", "c" * 32).with_suffix(".kept")
    journal.parent.mkdir(parents=True)
    initial_row: dict[str, object] = {
        "task": f"kept-{mutation}",
        "nonce": "c" * 32,
        "h": run_hash,
        "reason": "placement_import_refused:digest_mismatch",
        "since": 1000.0,
    }
    if mutation != "size":
        initial_row["bytes"] = 2500
    journal.write_text(json.dumps(initial_row), encoding="utf-8")

    initial_route = cleanup.disk_watermark_alert.OwnerRoute(
        recipient="claude-cto",
        active_hygiene_owner=False,
        reason="session_streams_unavailable",
    )
    next_route = (
        cleanup.disk_watermark_alert.OwnerRoute(
            recipient="claude-cto",
            active_hygiene_owner=False,
            reason="no_active_hygiene_lease",
        )
        if mutation == "fallback_reason"
        else cleanup.disk_watermark_alert.OwnerRoute(
            recipient="turn-ops-lead11",
            active_hygiene_owner=True,
            reason="active_hygiene_turn",
        )
        if mutation == "owner"
        else initial_route
    )
    routes = iter([initial_route, next_route, next_route])
    publish, deliveries = _idempotent_kept_publisher()
    real_write_json = placement._write_json
    write_attempts = 0

    def fail_first_write(*args, **kwargs):
        nonlocal write_attempts
        write_attempts += 1
        if write_attempts == 1:
            raise OSError("simulated failure before sent is persisted")
        return real_write_json(*args, **kwargs)

    monkeypatch.setattr(cleanup.disk_watermark_alert, "resolve_hygiene_owner", lambda _root: next(routes))
    monkeypatch.setattr(cleanup.disk_watermark_alert, "fleet_comms_publisher", lambda _root: publish)
    monkeypatch.setattr(placement, "_write_json", fail_first_write)

    first = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 86401.0)
    assert first["errors"] == 1 and first["count"] == 1
    assert len(deliveries) == 1
    assert deliveries[0][2] == f"lu-kept-run-{run_hash}"
    assert not json.loads(journal.read_text(encoding="utf-8")).get("sent")

    if mutation == "placement_reason":
        updated = json.loads(journal.read_text(encoding="utf-8"))
        updated["reason"] = "placement_unreachable"
        journal.write_text(json.dumps(updated), encoding="utf-8")
    elif mutation == "size":
        updated = json.loads(journal.read_text(encoding="utf-8"))
        updated["bytes"] = 2500
        journal.write_text(json.dumps(updated), encoding="utf-8")

    second = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 90000.0)
    assert second["errors"] == 0 and second["count"] == 1
    assert len(deliveries) == 1
    assert json.loads(journal.read_text(encoding="utf-8"))["sent"] is True

    third = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 93600.0)
    assert third["errors"] == 0 and len(deliveries) == 1


@pytest.mark.parametrize(
    "scenario",
    [
        "main_same_owner",
        "main_fallback_owner",
        "reason_changed",
        "size_changed",
        "owner_changed",
        "incomplete_roster_owner_changed",
        "other_fleet_error",
        "earlier_line_conflict_then_other_error",
    ],
)
def test_kept_runs_report_with_real_fleet_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """Defect class (#3170): duplicate deliveries on upgrade or owner change, stuck conflict retries
    after a Fleet roster warning or payload change, and false sent markers on non-conflict errors.
    """
    from lu_machinery.dispatcher import placement
    from lu_machinery.fleet_comms.authority import AuthorityService
    from lu_machinery.orchestration.validate_fleet_taxonomy import load_validated_assignments

    state_dir = tmp_path / "state"
    tasks = state_dir / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    stderr_sink: list[str] = []
    stderr_prefix = (
        f"{cleanup.backup_failure_alert.IDEMPOTENCY_CONFLICT_CODE}\n"
        if scenario == "earlier_line_conflict_then_other_error"
        else ""
    )
    authority_root = _install_isolated_kept_fleet(
        tmp_path,
        monkeypatch,
        state_root_dir=state_dir,
        stderr_sink=stderr_sink,
        stderr_prefix=stderr_prefix,
    )

    def write_turn(task_id: str, *, status: str = "running") -> None:
        (tasks / f"{task_id}.json").write_text(
            json.dumps(
                {
                    "task_id": task_id,
                    "run_nonce": "f" * 32,
                    "status": status,
                    "agent": "codex",
                    "mode": "workspace-write",
                }
            ),
            encoding="utf-8",
        )

    write_turn("turn-hygiene-a")
    write_turn("turn-hygiene-b")

    index = placement.ChargeIndex(placement.state_directory(tasks))
    run_hash = "7" * 24
    journal = index._path("peer", f"kept-real-{scenario}", "d" * 32).with_suffix(".kept")
    journal.parent.mkdir(parents=True)
    row: dict[str, object] = {
        "task": f"kept-real-{scenario}",
        "nonce": "d" * 32,
        "h": run_hash,
        "reason": "placement_import_refused:digest_mismatch",
        "since": 1000.0,
    }
    if scenario != "size_changed":
        row["bytes"] = 4096
    journal.write_text(json.dumps(row), encoding="utf-8")

    if scenario in {"other_fleet_error", "earlier_line_conflict_then_other_error"}:
        monkeypatch.setattr(
            cleanup.disk_watermark_alert,
            "resolve_hygiene_owner",
            lambda _root: cleanup.disk_watermark_alert.OwnerRoute(
                recipient="claude-cto",
                active_hygiene_owner=False,
                reason="no_active_hygiene_lease",
            ),
        )
        # Drop the cto channel so real Fleet rejects channel publish with a non-conflict error.
        with AuthorityService(root=authority_root) as service:
            service._conn.execute("DELETE FROM authority_channels WHERE name = 'cto'")
            service._conn.commit()
        report = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 86401.0)
        assert report["errors"] == 1 and report["count"] == 1
        assert not json.loads(journal.read_text(encoding="utf-8")).get("sent")
        if scenario == "earlier_line_conflict_then_other_error":
            lines = [line for line in stderr_sink[-1].splitlines() if line.strip()]
            assert len(lines) >= 2
            assert lines[0] == "idempotency_key_reused_with_different_payload"
            assert lines[-1] != "idempotency_key_reused_with_different_payload"
        with AuthorityService(root=authority_root) as service:
            assert service._conn.execute("SELECT COUNT(*) FROM authority_deliveries").fetchone()[0] == 0
        return

    if scenario in {"main_same_owner", "main_fallback_owner"}:
        # Simulate main's publisher committing under lu-kept-run-<h> before crashing prior to writing sent=True.
        main_body = (
            f"Placed run {row['task']} retained over 24 hours, "
            f"{row.get('bytes', 'unknown')} bytes, reason {row['reason']}."
        )
        cleanup.disk_watermark_alert.fleet_comms_publisher(state_dir)(
            main_body,
            f"lu-kept-run-{run_hash}",
            ("turn-hygiene-a",),
        )
        next_route = (
            cleanup.disk_watermark_alert.OwnerRoute(
                recipient="turn-hygiene-a",
                active_hygiene_owner=True,
                reason="active_hygiene_turn",
            )
            if scenario == "main_same_owner"
            else cleanup.disk_watermark_alert.OwnerRoute(
                recipient="claude-cto",
                active_hygiene_owner=False,
                reason="no_active_hygiene_lease",
            )
        )
        monkeypatch.setattr(cleanup.disk_watermark_alert, "resolve_hygiene_owner", lambda _root: next_route)
        report = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 90000.0)
        assert report["errors"] == 0 and report["count"] == 1
        assert json.loads(journal.read_text(encoding="utf-8"))["sent"] is True
        with AuthorityService(root=authority_root) as service:
            rows = service._conn.execute("SELECT message_id, recipient FROM authority_deliveries").fetchall()
            assert len(rows) == 1 and rows[0]["recipient"] == "turn-hygiene-a"
        return

    first_route = (
        cleanup.disk_watermark_alert.OwnerRoute(
            recipient="turn-hygiene-a",
            active_hygiene_owner=True,
            reason="active_hygiene_turn",
        )
        if scenario in {"size_changed", "incomplete_roster_owner_changed"}
        else cleanup.disk_watermark_alert.OwnerRoute(
            recipient="claude-cto",
            active_hygiene_owner=False,
            reason="session_streams_unavailable",
        )
    )
    second_route = (
        cleanup.disk_watermark_alert.OwnerRoute(
            recipient="turn-hygiene-b",
            active_hygiene_owner=True,
            reason="active_hygiene_turn",
        )
        if scenario == "owner_changed"
        else cleanup.disk_watermark_alert.OwnerRoute(
            recipient="claude-cto",
            active_hygiene_owner=False,
            reason="hygiene_turn_inactive",
        )
        if scenario == "incomplete_roster_owner_changed"
        else first_route
    )
    routes = iter([first_route, second_route, second_route])
    real_write_json = placement._write_json
    write_attempts = 0

    def fail_first_write(*args, **kwargs):
        nonlocal write_attempts
        write_attempts += 1
        if write_attempts == 1:
            raise OSError("simulated failure before sent is persisted")
        return real_write_json(*args, **kwargs)

    monkeypatch.setattr(cleanup.disk_watermark_alert, "resolve_hygiene_owner", lambda _root: next(routes))
    monkeypatch.setattr(placement, "_write_json", fail_first_write)

    first = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 86401.0)
    assert first["errors"] == 1 and first["count"] == 1
    assert not json.loads(journal.read_text(encoding="utf-8")).get("sent")

    if scenario == "reason_changed":
        updated = json.loads(journal.read_text(encoding="utf-8"))
        updated["reason"] = "placement_unreachable"
        journal.write_text(json.dumps(updated), encoding="utf-8")
    elif scenario == "size_changed":
        updated = json.loads(journal.read_text(encoding="utf-8"))
        updated["bytes"] = 2500
        journal.write_text(json.dumps(updated), encoding="utf-8")
    elif scenario == "incomplete_roster_owner_changed":
        write_turn("turn-hygiene-a", status="done")
        profile_dir = state_dir / ".lu-machinery"
        profile_dir.mkdir(parents=True, exist_ok=True)
        assignments_path = profile_dir / "area_assignments.yaml"
        assignments_path.write_text(
            "schema_version: 1\nassignments: {}\n",
            encoding="utf-8",
        )
        assert load_validated_assignments(assignments_path) == {"schema_version": 1, "assignments": {}}
        (profile_dir / "profile.v1.json").write_text(
            json.dumps(
                {
                    "schema": "lu-machinery.profile",
                    "version": 1,
                    "profile_id": "test-empty-roster",
                    "github_slug": "agentic-machinery/machinery",
                    "config": {"area_assignments": ".lu-machinery/area_assignments.yaml"},
                }
            ),
            encoding="utf-8",
        )

    second = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 90000.0)
    if scenario == "incomplete_roster_owner_changed":
        retry_lines = [line for line in stderr_sink[-1].splitlines() if line.strip()]
        assert len(retry_lines) >= 2
        assert retry_lines[-1] == "idempotency_key_reused_with_different_payload"
    assert second["errors"] == 0 and second["count"] == 1
    assert json.loads(journal.read_text(encoding="utf-8"))["sent"] is True

    third = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 93600.0)
    assert third["errors"] == 0

    with AuthorityService(root=authority_root) as service:
        rows = service._conn.execute("SELECT message_id, recipient FROM authority_deliveries").fetchall()
        assert len(rows) == 1
        assert rows[0]["recipient"] == first_route.recipient


def test_kept_runs_report_skips_preexisting_sent_journal(tmp_path, monkeypatch):
    """Defect class (#3170): kept runs already marked sent are re-notified under a new key format."""
    from lu_machinery.dispatcher import placement

    tasks = tmp_path / "tasks"
    index = placement.ChargeIndex(placement.state_directory(tasks))
    journal = index._path("peer", "kept-already-sent", "e" * 32).with_suffix(".kept")
    journal.parent.mkdir(parents=True)
    journal.write_text(
        json.dumps(
            {
                "task": "kept-already-sent",
                "nonce": "e" * 32,
                "h": "5" * 24,
                "reason": "placement_import_refused:digest_mismatch",
                "since": 1000.0,
                "bytes": 1024,
                "sent": True,
            }
        ),
        encoding="utf-8",
    )
    publish, deliveries = _idempotent_kept_publisher()
    monkeypatch.setattr(
        cleanup.disk_watermark_alert,
        "resolve_hygiene_owner",
        lambda _root: cleanup.disk_watermark_alert.OwnerRoute(
            recipient="claude-cto",
            active_hygiene_owner=False,
            reason="no_active_hygiene_lease",
        ),
    )
    monkeypatch.setattr(cleanup.disk_watermark_alert, "fleet_comms_publisher", lambda _root: publish)

    report = cleanup.kept_runs_report(tasks, apply=True, now=1000.0 + 90000.0)
    assert report == {"count": 1, "gb": pytest.approx(1024 / 1e9), "unknown_sizes": 0, "errors": 0}
    assert deliveries == []

