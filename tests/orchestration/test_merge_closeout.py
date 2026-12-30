from __future__ import annotations

import json
import os
import re
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lu_machinery.orchestration import merge_closeout as mc
from lu_machinery.orchestration import task_lifecycle as tl
from lu_machinery.orchestration import worktree_git as rw
from tests.orchestration import closeout_fixtures
from tests.orchestration.test_task_lifecycle import NOW, _identity

bound_case = closeout_fixtures.bound_case

_REAL_RUN = subprocess.run


def git_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and not key.startswith("PRE_COMMIT") and key != "AGENT_NO_MERGE"
    }


def git(cwd: Path, *args: str) -> str:
    proc = _REAL_RUN(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=git_env(),
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return (proc.stdout or "").strip()


def init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "--initial-branch=main", str(repo))
    git(repo, "config", "user.email", "tester@example.com")
    git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", ".gitignore", "README.md")
    git(repo, "commit", "-m", "base")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-u", "origin", "main")
    return repo


def add_worktree(repo: Path, branch: str) -> Path:
    worktree = repo / ".worktrees" / "dispatch" / branch.replace("/", "-")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", branch, str(worktree), "main")
    return worktree


def add_detached_worktree(repo: Path, name: str, sha: str) -> Path:
    worktree = repo / ".worktrees" / "review" / name
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", str(worktree), sha)
    return worktree


def commit_on_branch(repo: Path, branch: str, filename: str) -> str:
    """Create a commit on a new branch off main, without touching main."""
    git(repo, "branch", branch, "main")
    worktree = repo / ".worktrees" / "dispatch" / branch.replace("/", "-")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", str(worktree), branch)
    (worktree / filename).write_text("content\n", encoding="utf-8")
    git(worktree, "add", filename)
    git(worktree, "commit", "-m", f"add {filename}")
    sha = git(worktree, "rev-parse", "HEAD")
    git(worktree, "push", "-u", "origin", branch)
    git(repo, "worktree", "remove", "--force", str(worktree))
    return sha


def publish_pr_head(repo: Path, number: int, branch: str, pr_head: str) -> None:
    """Publish a live PR ref and its branch head in the temporary bare origin."""
    git(repo, "push", "origin", f"{pr_head}:refs/heads/{branch}")
    git(repo, "push", "origin", f"{pr_head}:refs/pull/{number}/head")


def make_pr_head_after(repo: Path, branch: str, filename: str) -> tuple[str, str]:
    local_head = commit_on_branch(repo, branch, filename)
    worktree = repo / ".worktrees" / "dispatch" / f"update-{branch.replace('/', '-')}"
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", str(worktree), local_head)
    git(worktree, "commit", "--allow-empty", "-m", "update-branch merge commit")
    pr_head = git(worktree, "rev-parse", "HEAD")
    git(repo, "worktree", "remove", "--force", str(worktree))
    return local_head, pr_head


def make_pr_merge_head_after_main_advance(repo: Path, branch: str, filename: str) -> tuple[str, str, str]:
    """Create a PR head that merges a new main commit into an existing branch."""
    local_head = commit_on_branch(repo, branch, filename)
    (repo / "main-update.txt").write_text("main update\n", encoding="utf-8")
    git(repo, "add", "main-update.txt")
    git(repo, "commit", "-m", "advance main")
    main_head = git(repo, "rev-parse", "HEAD")

    worktree = repo / ".worktrees" / "dispatch" / f"merge-{branch.replace('/', '-')}"
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", str(worktree), local_head)
    git(worktree, "merge", "--no-ff", "main", "-m", "merge main into PR branch")
    pr_head = git(worktree, "rev-parse", "HEAD")
    git(repo, "worktree", "remove", "--force", str(worktree))
    return local_head, main_head, pr_head


def patch_gh(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pr_number: int,
    state: str,
    head_ref_name: str | None,
    head_sha: str | None,
    branch_prs: dict[str, list[dict[str, Any]]] | None = None,
    sha_prs: dict[str, list[dict[str, Any]]] | None = None,
) -> list[list[str]]:
    branch_prs = branch_prs or {}
    sha_prs = sha_prs or {}
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "gh":
            calls.append(args)
            if args[1:3] == ["api", "-X"]:
                payload = {
                    "number": pr_number,
                    "state": "closed" if state == "MERGED" else state.lower(),
                    "merged_at": "2026-01-02T03:04:05Z" if state == "MERGED" else None,
                    "head": {"ref": head_ref_name, "sha": head_sha},
                }
                return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
            if args[1:3] == ["pr", "view"]:
                payload = {
                    "number": pr_number,
                    "state": state,
                    "headRefName": head_ref_name,
                    "headRefOid": head_sha,
                }
                return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
            if args[1:3] == ["pr", "list"]:
                branch = args[args.index("--head") + 1]
                return subprocess.CompletedProcess(args, 0, json.dumps(branch_prs.get(branch, [])), "")
            if args[1:3] == ["search", "prs"]:
                sha = args[3]
                return subprocess.CompletedProcess(args, 0, json.dumps(sha_prs.get(sha, [])), "")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(rw, "_github_owner_repo", lambda _: ("learn-ukrainian", "learn-ukrainian.github.io"))
    monkeypatch.setattr(mc.github_client, "run", fake_run)
    monkeypatch.setattr(rw, "_run_gh", fake_run)
    monkeypatch.setattr(rw.subprocess, "run", fake_run)
    return calls


def test_fetch_pr_info_parses_gh_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    patch_gh(
        monkeypatch,
        pr_number=42,
        state="MERGED",
        head_ref_name="codex/feature",
        head_sha="deadbeef",
    )

    pr = mc.fetch_pr_info(repo, 42)

    assert pr == mc.PullRequestInfo(number=42, state="MERGED", head_ref_name="codex/feature", head_sha="deadbeef", repository="learn-ukrainian/learn-ukrainian.github.io")


@pytest.mark.parametrize(
    ("raw_state", "merged_at", "expected_state"),
    [("closed", "2026-01-02T03:04:05Z", "MERGED"), ("open", None, "OPEN"), ("closed", None, "CLOSED")],
)
def test_fetch_pr_info_maps_rest_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_state: str,
    merged_at: str | None,
    expected_state: str,
) -> None:
    repo = init_repo(tmp_path)
    calls: list[list[str]] = []
    payload = {
        "number": 42,
        "state": raw_state,
        "merged_at": merged_at,
        "head": {"ref": "codex/feature", "sha": "deadbeef"},
    }

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["gh", "api", "-X"]:
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(rw, "_github_owner_repo", lambda _: ("learn-ukrainian", "learn-ukrainian.github.io"))
    monkeypatch.setattr(mc.github_client, "run", fake_run)

    pr = mc.fetch_pr_info(repo, 42)

    assert pr == mc.PullRequestInfo(42, expected_state, "codex/feature", "deadbeef", repository="learn-ukrainian/learn-ukrainian.github.io")
    assert len(calls) == 1
    assert calls[0][-1] == "repos/learn-ukrainian/learn-ukrainian.github.io/pulls/42"


def test_fetch_pr_info_rest_failure_falls_back_to_graphql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "gh":
            calls.append(args)
            if args[1:3] == ["api", "-X"]:
                return subprocess.CompletedProcess(args, 1, "", "REST unavailable")
            if args[1:3] == ["pr", "view"]:
                payload = {"number": 42, "state": "MERGED", "headRefName": "fallback", "headRefOid": "bead"}
                return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(rw, "_github_owner_repo", lambda _: ("learn-ukrainian", "learn-ukrainian.github.io"))
    monkeypatch.setattr(mc.github_client, "run", fake_run)

    pr = mc.fetch_pr_info(repo, 42)

    assert pr == mc.PullRequestInfo(42, "MERGED", "fallback", "bead", repository="learn-ukrainian/learn-ukrainian.github.io")
    assert [call[1:3] for call in calls] == [["api", "-X"], ["pr", "view"]]


def test_fetch_pr_info_both_fail_includes_both_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "gh":
            if args[1:3] == ["api", "-X"]:
                return subprocess.CompletedProcess(args, 1, "", "REST unavailable")
            return subprocess.CompletedProcess(args, 1, "", "GraphQL unavailable")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(rw, "_github_owner_repo", lambda _: ("learn-ukrainian", "learn-ukrainian.github.io"))
    monkeypatch.setattr(mc.github_client, "run", fake_run)

    with pytest.raises(mc.MergeCloseoutError) as exc_info:
        mc.fetch_pr_info(repo, 42)

    assert "REST unavailable" in str(exc_info.value)
    assert "GraphQL unavailable" in str(exc_info.value)


def test_fetch_pr_info_malformed_rest_falls_back_instead_of_guessing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "gh":
            calls.append(args)
            if args[1:3] == ["api", "-X"]:
                return subprocess.CompletedProcess(args, 0, json.dumps({"number": 42, "state": "unknown"}), "")
            if args[1:3] == ["pr", "view"]:
                payload = {"number": 42, "state": "OPEN", "headRefName": "safe", "headRefOid": "sha"}
                return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(rw, "_github_owner_repo", lambda _: ("learn-ukrainian", "learn-ukrainian.github.io"))
    monkeypatch.setattr(mc.github_client, "run", fake_run)

    pr = mc.fetch_pr_info(repo, 42)

    assert pr == mc.PullRequestInfo(42, "OPEN", "safe", "sha", repository="learn-ukrainian/learn-ukrainian.github.io")
    assert [call[1:3] for call in calls] == [["api", "-X"], ["pr", "view"]]


def test_fetch_pr_info_honors_repo_override_for_rest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    calls: list[list[str]] = []
    payload = {"number": 42, "state": "open", "merged_at": None, "head": {"ref": "override", "sha": "sha"}}

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "gh":
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(mc.github_client, "run", fake_run)

    pr = mc.fetch_pr_info(repo, 42, repo="other/project")

    assert pr == mc.PullRequestInfo(42, "OPEN", "override", "sha", repository="other/project")
    assert calls[0][-1] == "repos/other/project/pulls/42"


def test_run_merge_closeout_fails_closed_when_not_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    patch_gh(
        monkeypatch,
        pr_number=7,
        state="OPEN",
        head_ref_name="codex/wip",
        head_sha="abc123",
    )

    with pytest.raises(mc.MergeCloseoutError, match="not MERGED"):
        mc.run_merge_closeout(repo, 7, apply=True)


def test_run_merge_closeout_fails_closed_when_gh_pr_view_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "gh":
            return subprocess.CompletedProcess(args, 1, "", "no such PR")
        return _REAL_RUN(args, **kwargs)

    monkeypatch.setattr(mc.github_client, "run", fake_run)

    with pytest.raises(mc.MergeCloseoutError, match="gh pr view 99 failed"):
        mc.run_merge_closeout(repo, 99, apply=True)


def test_apply_deletes_branches_after_dispatcher_removed_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    worktree = add_worktree(repo, "codex/feature")
    head_sha = git(worktree, "rev-parse", "HEAD")
    git(worktree, "push", "-u", "origin", "codex/feature")
    # The dispatcher removes a settled task's worktree; the branch remains.
    git(repo, "worktree", "remove", str(worktree))

    patch_gh(
        monkeypatch,
        pr_number=101,
        state="MERGED",
        head_ref_name="codex/feature",
        head_sha=head_sha,
        branch_prs={"codex/feature": [{"number": 101, "state": "MERGED", "headRefOid": head_sha}]},
    )

    result = mc.run_merge_closeout(repo, 101, apply=True)

    assert result.matched_worktrees == []
    assert result.branch_status is not None
    assert result.branch_status.local_gone is True
    assert result.branch_status.remote_gone is True
    assert result.errors == []
    assert result.ok is True

    assert git(repo, "ls-remote", "--heads", "origin", "codex/feature") == ""
    local = _REAL_RUN(
        ["git", "rev-parse", "--verify", "refs/heads/codex/feature"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    assert local.returncode != 0


def test_apply_matches_detached_review_sibling_by_exact_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    head_sha = commit_on_branch(repo, "codex/reviewed", "notes.txt")
    publish_pr_head(repo, 202, "codex/reviewed", head_sha)
    review_worktree = add_detached_worktree(repo, "pr-202", head_sha)

    patch_gh(
        monkeypatch,
        pr_number=202,
        state="MERGED",
        head_ref_name="codex/reviewed",
        head_sha=head_sha,
        sha_prs={head_sha: [{"number": 202, "state": "MERGED"}]},
    )

    result = mc.run_merge_closeout(repo, 202, apply=True)

    matched = {Path(p).resolve() for p in result.matched_worktrees}
    assert review_worktree.resolve() in matched
    assert review_worktree.exists()
    assert result.ok is False


def test_dry_run_does_not_delete_anything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    worktree = add_worktree(repo, "codex/dry-run")
    head_sha = git(worktree, "rev-parse", "HEAD")
    git(worktree, "push", "-u", "origin", "codex/dry-run")

    patch_gh(
        monkeypatch,
        pr_number=303,
        state="MERGED",
        head_ref_name="codex/dry-run",
        head_sha=head_sha,
        branch_prs={"codex/dry-run": [{"number": 303, "state": "MERGED", "headRefOid": head_sha}]},
    )

    result = mc.run_merge_closeout(repo, 303, apply=False)

    assert result.apply is False
    assert result.matched_worktrees == [str(worktree)]
    assert worktree.exists()
    assert git(repo, "rev-parse", "--verify", "codex/dry-run")
    assert git(repo, "ls-remote", "--heads", "origin", "codex/dry-run") != ""
    # A kept matched worktree is a residual a dry run must report, as apply refuses on it.
    assert result.ok is False
    assert any("worktree still registered" in error for error in result.errors)
    applied = mc.run_merge_closeout(repo, 303, apply=True)
    assert applied.ok is False
    assert applied.errors[0] == result.errors[0]


def test_apply_deletes_stale_remote_branch_when_no_worktree_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    head_sha = commit_on_branch(repo, "codex/already-reaped", "note.txt")
    # No worktree remains for this branch, but the remote head survived merge.
    publish_pr_head(repo, 404, "codex/already-reaped", head_sha)

    patch_gh(
        monkeypatch,
        pr_number=404,
        state="MERGED",
        head_ref_name="codex/already-reaped",
        head_sha=head_sha,
    )

    result = mc.run_merge_closeout(repo, 404, apply=True)

    assert result.matched_worktrees == []
    assert result.branch_status is not None
    assert result.branch_status.remote_gone is True
    assert git(repo, "ls-remote", "--heads", "origin", "codex/already-reaped") == ""
    assert result.ok is True


def test_apply_deletes_local_branch_when_tip_is_ancestor_of_live_pr_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    local_head, main_head, pr_head = make_pr_merge_head_after_main_advance(repo, "codex/updated", "note.txt")
    assert git(repo, "rev-parse", "refs/heads/codex/updated") == local_head
    publish_pr_head(repo, 8560, "codex/updated", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8560,
        state="MERGED",
        head_ref_name="codex/updated",
        head_sha=pr_head,
        branch_prs={"codex/updated": [{"number": 8560, "state": "MERGED", "headRefOid": pr_head}]},
    )

    result = mc.run_merge_closeout(repo, 8560, apply=True)

    assert result.matched_worktrees == []
    assert result.branch_status is not None
    assert result.branch_status.local_gone is True
    assert result.branch_status.local_error is None
    assert result.ok is True
    assert local_head != pr_head
    assert git(repo, "rev-parse", f"{pr_head}^1") == local_head
    assert git(repo, "rev-parse", f"{pr_head}^2") == main_head
    local = _REAL_RUN(
        ["git", "show-ref", "--verify", "--quiet", "refs/heads/codex/updated"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    assert local.returncode != 0


def test_apply_exact_head_delete_does_not_fetch_live_pr_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    pr_head = commit_on_branch(repo, "codex/exact-head-no-fetch", "note.txt")
    publish_pr_head(repo, 8565, "codex/exact-head-no-fetch", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8565,
        state="MERGED",
        head_ref_name="codex/exact-head-no-fetch",
        head_sha=pr_head,
    )
    original_run = rw._run
    fetch_calls: list[dict[str, Any]] = []

    def record_fetch(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["git", "fetch", "--no-tags"]:
            fetch_calls.append(kwargs)
        return original_run(args, **kwargs)

    monkeypatch.setattr(rw, "_run", record_fetch)

    status = mc.verify_branch_gone(
        repo,
        mc.PullRequestInfo(8565, "MERGED", "codex/exact-head-no-fetch", pr_head),
        apply=True,
    )

    assert status is not None
    assert status.local_gone is True
    assert status.local_error is None
    assert fetch_calls == []


def test_apply_refuses_local_branch_with_commit_outside_live_pr_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    pr_head = commit_on_branch(repo, "codex/extra-local", "note.txt")
    tree = git(repo, "rev-parse", f"{pr_head}^{{tree}}")
    extra = git(repo, "commit-tree", tree, "-p", pr_head, "-m", "extra local commit")
    git(repo, "update-ref", "refs/heads/codex/extra-local", extra)
    publish_pr_head(repo, 8561, "codex/extra-local", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8561,
        state="MERGED",
        head_ref_name="codex/extra-local",
        head_sha=pr_head,
    )

    status = mc.verify_branch_gone(
        repo,
        mc.PullRequestInfo(8561, "MERGED", "codex/extra-local", pr_head),
        apply=True,
    )

    assert status is not None
    assert status.local_gone is False
    assert status.local_error == "local head does not match merged PR head; refusing to delete"
    assert git(repo, "rev-parse", "refs/heads/codex/extra-local") == extra


def test_apply_deletes_local_branch_when_head_equals_live_pr_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    pr_head = commit_on_branch(repo, "codex/equal-head", "note.txt")
    publish_pr_head(repo, 8562, "codex/equal-head", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8562,
        state="MERGED",
        head_ref_name="codex/equal-head",
        head_sha=pr_head,
    )

    status = mc.verify_branch_gone(
        repo,
        mc.PullRequestInfo(8562, "MERGED", "codex/equal-head", pr_head),
        apply=True,
    )

    assert status is not None
    assert status.local_gone is True
    assert status.local_error is None


def test_apply_refuses_ancestor_delete_when_fetching_live_pr_head_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    local_head, pr_head = make_pr_head_after(repo, "codex/fetch-fails", "note.txt")
    publish_pr_head(repo, 8563, "codex/fetch-fails", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8563,
        state="MERGED",
        head_ref_name="codex/fetch-fails",
        head_sha=pr_head,
    )
    original_run = rw._run

    def fail_pr_fetch(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["git", "fetch", "--no-tags"]:
            return subprocess.CompletedProcess(args, 1, "", "network unavailable")
        return original_run(args, **kwargs)

    monkeypatch.setattr(rw, "_run", fail_pr_fetch)

    status = mc.verify_branch_gone(
        repo,
        mc.PullRequestInfo(8563, "MERGED", "codex/fetch-fails", pr_head),
        apply=True,
    )

    assert status is not None
    assert status.local_gone is False
    assert status.local_error is not None
    assert "cannot fetch live PR head refs/pull/8563/head" in status.local_error
    assert local_head != pr_head
    assert git(repo, "rev-parse", "refs/heads/codex/fetch-fails") == local_head


def test_apply_refuses_timed_out_live_pr_head_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    local_head, pr_head = make_pr_head_after(repo, "codex/fetch-timeout", "note.txt")
    publish_pr_head(repo, 8566, "codex/fetch-timeout", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8566,
        state="MERGED",
        head_ref_name="codex/fetch-timeout",
        head_sha=pr_head,
    )
    original_run = rw._run
    fetch_kwargs: dict[str, Any] | None = None

    def timeout_fetch(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_kwargs
        if args[:3] == ["git", "fetch", "--no-tags"]:
            fetch_kwargs = kwargs
            raise subprocess.TimeoutExpired(args, timeout=kwargs["timeout"])
        return original_run(args, **kwargs)

    monkeypatch.setattr(rw, "_run", timeout_fetch)

    status = mc.verify_branch_gone(
        repo,
        mc.PullRequestInfo(8566, "MERGED", "codex/fetch-timeout", pr_head),
        apply=True,
    )

    assert status is not None
    assert status.local_gone is False
    assert status.local_error == ("cannot fetch live PR head refs/pull/8566/head: timed out after 30 seconds")
    assert fetch_kwargs is not None
    assert fetch_kwargs["timeout"] == 30
    assert fetch_kwargs["env_overrides"] == {"GIT_TERMINAL_PROMPT": "0"}
    assert git(repo, "rev-parse", "refs/heads/codex/fetch-timeout") == local_head


def test_apply_refuses_local_delete_when_ancestry_check_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = init_repo(tmp_path)
    local_head, pr_head = make_pr_head_after(repo, "codex/ancestry-fails", "note.txt")
    publish_pr_head(repo, 8564, "codex/ancestry-fails", pr_head)
    patch_gh(
        monkeypatch,
        pr_number=8564,
        state="MERGED",
        head_ref_name="codex/ancestry-fails",
        head_sha=pr_head,
    )
    original_run = rw._run

    def fail_ancestry(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:4] == ["git", "merge-base", "--is-ancestor", local_head]:
            return subprocess.CompletedProcess(args, 128, "", "repository corrupt")
        return original_run(args, **kwargs)

    monkeypatch.setattr(rw, "_run", fail_ancestry)

    status = mc.verify_branch_gone(
        repo,
        mc.PullRequestInfo(8564, "MERGED", "codex/ancestry-fails", pr_head),
        apply=True,
    )

    assert status is not None
    assert status.local_gone is False
    assert status.local_error == "cannot verify local ancestry: repository corrupt"
    assert git(repo, "rev-parse", "refs/heads/codex/ancestry-fails") == local_head


def test_apply_reports_residual_when_branch_head_diverges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A branch whose live head no longer matches the merged PR head is left
    alone and reported as residual, never force-deleted."""
    repo = init_repo(tmp_path)
    head_sha = commit_on_branch(repo, "codex/diverged", "note.txt")
    # Advance the remote branch past the recorded merged PR head.
    worktree = repo / ".worktrees" / "dispatch" / "codex-diverged"
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", str(worktree), "codex/diverged")
    (worktree / "extra.txt").write_text("more\n", encoding="utf-8")
    git(worktree, "add", "extra.txt")
    git(worktree, "commit", "-m", "extra commit after PR head was recorded")
    git(worktree, "push", "origin", "codex/diverged")
    git(repo, "worktree", "remove", "--force", str(worktree))

    patch_gh(
        monkeypatch,
        pr_number=505,
        state="MERGED",
        head_ref_name="codex/diverged",
        head_sha=head_sha,
    )

    result = mc.run_merge_closeout(repo, 505, apply=True)

    assert result.branch_status is not None
    assert result.branch_status.remote_gone is False
    assert result.branch_status.remote_error is not None
    assert result.ok is False
    assert git(repo, "ls-remote", "--heads", "origin", "codex/diverged") != ""


def test_apply_exits_nonzero_when_matched_worktree_stays_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A matched worktree the dispatcher kept (here: dirty) must not report a
    successful closeout -- CF F1. Closeout never removes it."""
    repo = init_repo(tmp_path)
    head_sha = commit_on_branch(repo, "codex/dirty-retained", "note.txt")
    review_worktree = add_detached_worktree(repo, "pr-707", head_sha)
    (review_worktree / "scratch.txt").write_text("uncommitted\n", encoding="utf-8")

    patch_gh(
        monkeypatch,
        pr_number=707,
        state="MERGED",
        head_ref_name="codex/dirty-retained",
        head_sha=head_sha,
        sha_prs={head_sha: [{"number": 707, "state": "MERGED"}]},
    )

    exit_code = mc.main(["707", "--repo-root", str(repo), "--apply", "--json"])

    assert review_worktree.exists()
    payload = json.loads(capsys.readouterr().out)
    assert "reap_results" not in payload
    assert payload["ok"] is False
    assert any("merge_closeout does not remove worktrees" in error for error in payload["errors"])
    assert exit_code == 1


def test_apply_fails_closed_when_origin_is_unreachable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed ``git ls-remote`` (unreachable/auth-failing origin) must never
    be read as "branch already gone" -- CF F2."""
    repo = init_repo(tmp_path)
    head_sha = commit_on_branch(repo, "codex/origin-down", "note.txt")
    # No worktree remains for this branch.

    patch_gh(
        monkeypatch,
        pr_number=808,
        state="MERGED",
        head_ref_name="codex/origin-down",
        head_sha=head_sha,
    )
    git(repo, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))

    result = mc.run_merge_closeout(repo, 808, apply=True)

    assert result.branch_status is not None
    assert result.branch_status.remote_gone is False
    assert result.branch_status.remote_error is not None
    assert result.ok is False


def test_apply_refuses_fallback_branch_delete_when_open_pr_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-branch OPEN PR must block the fallback branch delete even when
    no worktree remains to run the reaper's own open-PR guard -- CF F3."""
    repo = init_repo(tmp_path)
    head_sha = commit_on_branch(repo, "codex/reused-branch", "note.txt")
    # No worktree remains for this branch.
    publish_pr_head(repo, 42, "codex/reused-branch", head_sha)

    patch_gh(
        monkeypatch,
        pr_number=42,
        state="MERGED",
        head_ref_name="codex/reused-branch",
        head_sha=head_sha,
        branch_prs={
            "codex/reused-branch": [
                {"number": 42, "state": "MERGED", "headRefOid": head_sha},
                {"number": 43, "state": "OPEN", "headRefOid": head_sha},
            ]
        },
    )

    result = mc.run_merge_closeout(repo, 42, apply=True)

    assert result.branch_status is not None
    assert result.branch_status.remote_gone is False
    assert result.branch_status.local_gone is False
    assert result.branch_status.remote_error is not None
    assert "open PR" in result.branch_status.remote_error
    assert result.branch_status.local_error is not None
    assert "open PR" in result.branch_status.local_error
    assert result.ok is False
    assert git(repo, "ls-remote", "--heads", "origin", "codex/reused-branch") != ""
    assert git(repo, "rev-parse", "--verify", "codex/reused-branch")


def test_apply_expected_head_missing_still_refuses_branch_with_open_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    local_head = commit_on_branch(repo, "codex/open-pr-no-expected-head", "note.txt")
    publish_pr_head(repo, 8567, "codex/open-pr-no-expected-head", local_head)
    patch_gh(
        monkeypatch,
        pr_number=8567,
        state="MERGED",
        head_ref_name="codex/open-pr-no-expected-head",
        head_sha=None,
        branch_prs={"codex/open-pr-no-expected-head": [{"number": 8568, "state": "OPEN", "headRefOid": local_head}]},
    )

    result = mc.run_merge_closeout(repo, 8567, apply=True)

    assert result.branch_status is not None
    assert result.branch_status.local_gone is False
    assert result.branch_status.local_error == ("branch has an open PR (#8568); refusing to delete")
    assert result.ok is False
    assert git(repo, "rev-parse", "refs/heads/codex/open-pr-no-expected-head") == local_head


def test_main_exits_nonzero_and_prints_json_when_pr_not_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init_repo(tmp_path)
    patch_gh(
        monkeypatch,
        pr_number=9,
        state="CLOSED",
        head_ref_name="codex/closed",
        head_sha="deadbeef",
    )

    exit_code = mc.main(["9", "--repo-root", str(repo), "--json"])

    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "not MERGED" in payload["error"]


def test_main_dry_run_default_reports_worktree_residual_without_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init_repo(tmp_path)
    worktree = add_worktree(repo, "codex/main-cli")
    head_sha = git(worktree, "rev-parse", "HEAD")
    git(worktree, "push", "-u", "origin", "codex/main-cli")
    patch_gh(
        monkeypatch,
        pr_number=606,
        state="MERGED",
        head_ref_name="codex/main-cli",
        head_sha=head_sha,
        branch_prs={"codex/main-cli": [{"number": 606, "state": "MERGED", "headRefOid": head_sha}]},
    )
    exit_code = mc.main(["606", "--repo-root", str(repo)])

    assert exit_code == 1  # the kept matched worktree is a residual in dry-run too
    assert worktree.exists()
    out = capsys.readouterr().out
    assert "mode: dry-run" in out
    assert "worktree still registered" in out
    assert "RESIDUAL / ERROR" in out


def test_detached_earlier_pr_commit_matches_and_main_checkout_does_not(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    branch_wt = repo / ".worktrees" / "dispatch" / "feature"
    branch_wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "branch", "grok/feature", "main")
    git(repo, "worktree", "add", str(branch_wt), "grok/feature")
    (branch_wt / "a.txt").write_text("a\n", encoding="utf-8")
    git(branch_wt, "add", "a.txt")
    git(branch_wt, "commit", "-m", "first")
    earlier = git(branch_wt, "rev-parse", "HEAD")
    (branch_wt / "b.txt").write_text("b\n", encoding="utf-8")
    git(branch_wt, "add", "b.txt")
    git(branch_wt, "commit", "-m", "second")
    pr_sha = git(branch_wt, "rev-parse", "HEAD")
    git(branch_wt, "push", "-u", "origin", "grok/feature")
    git(repo, "worktree", "remove", "--force", str(branch_wt))
    detached = add_detached_worktree(repo, "review-feature-r1", earlier)
    on_main = add_detached_worktree(repo, "review-other", git(repo, "rev-parse", "origin/main"))
    pr = mc.PullRequestInfo(
        number=7,
        state="MERGED",
        head_ref_name="grok/feature",
        head_sha=pr_sha,
    )

    matched = {info.path.resolve() for info in mc.find_matching_worktrees(repo, pr)}

    assert detached.resolve() in matched
    assert on_main.resolve() not in matched


def test_apply_keeps_same_tree_divergent_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling commit with the merged PR's tree is not removed or pruned."""
    repo = init_repo(tmp_path)
    worktree = add_worktree(repo, "codex/feature")
    git(worktree, "push", "-u", "origin", "codex/feature")
    git(worktree, "commit", "--allow-empty", "-m", "sibling of merged head")
    tree = git(worktree, "rev-parse", "HEAD^{tree}")
    parent = git(repo, "rev-parse", "main")
    pr_head = git(repo, "commit-tree", tree, "-p", parent, "-m", "merged pr head")
    patch_gh(
        monkeypatch,
        pr_number=7070,
        state="MERGED",
        head_ref_name="codex/feature",
        head_sha=pr_head,
        branch_prs={"codex/feature": [{"number": 7070, "state": "MERGED", "headRefOid": pr_head}]},
    )

    result = mc.run_merge_closeout(repo, 7070, apply=True)

    assert worktree.exists()
    assert git(repo, "rev-parse", "--verify", "codex/feature")
    assert result.ok is False


def test_closeout_records_gate_and_cleanup_without_inventing_criterion_tests(bound_case, tmp_path, monkeypatch):
    """Defect class: successful merged CI and cleanup leave typed lifecycle evidence missing."""
    from lu_machinery.orchestration import task_closeout

    repo = tmp_path
    ledger, observation, pull, *_ = bound_case
    issue = observation["github"]["issue"]
    checked_body = issue["body"] + "- [x] **AC-DELIVERY** — The merge-group gate and cleanup succeeded.\n"
    issue["body"] = checked_body
    ledger["ac_snapshot"] = tl.build_ac_snapshot(
        checked_body,
        {
            "AC-RUN": {"due_state": "MERGED", "required_evidence": ["test", "review"]},
            "AC-DELIVERY": {"due_state": "MERGED", "required_evidence": ["ci", "cleanup"]},
        },
        finalized_at=NOW,
    )
    test_evidence, = [row for row in ledger["evidence"] if row["type"] == "test"]
    ledger["evidence"].remove(test_evidence)
    path = tl.issue_lifecycle_path(tmp_path, "org/repo", ledger["identity"]["github_issue_number"])
    tl.write_lifecycle(path, ledger)
    original = path.read_bytes()
    pr = mc.PullRequestInfo(77, "MERGED", None, pull["head"]["sha"])
    monkeypatch.setattr(mc, "fetch_pr_info", lambda *a, **k: pr)
    monkeypatch.setattr(mc, "find_matching_worktrees", lambda *a, **k: [])
    monkeypatch.setattr(tl, "canonical_state_root", lambda _: tmp_path)
    monkeypatch.setattr(task_closeout.GhGitHubAdapter, "observe", lambda *a, **k: deepcopy(observation))
    monkeypatch.setattr(mc, "_closeout_api", closeout_fixtures.closeout_reads(bound_case, repo))
    closeout_fixtures.fleet_row(monkeypatch)

    incomplete = mc.run_merge_closeout(repo, 77, repo="org/repo")
    assert incomplete.ok is True
    missing, = incomplete.criterion_receipts
    assert {row["ac_id"]: row["missing"] for row in missing["criteria"]} == {
        "AC-RUN": ["test"], "AC-DELIVERY": [],
    }
    assert missing["closure_ready"] is False
    assert path.read_bytes() == original

    issue["body"] = checked_body.replace("[x]", "[ ]")
    ledger["evidence"].append(test_evidence)
    tl.write_lifecycle(path, ledger)
    original = path.read_bytes()
    preview = mc.run_merge_closeout(repo, 77, repo="org/repo")
    assert preview.ok is True
    report, = mc._result_to_dict(preview)["criterion_receipts"]
    assert report["criteria"][0]["executed"]
    assert report["closure_ready"] is False
    assert report["unchecked_criteria"] == ["AC-RUN", "AC-DELIVERY"]
    assert "mutate sync-acs" in report["next_command"]
    assert str(path) in report["next_command"]
    assert "receipt_id" not in report
    assert path.read_bytes() == original
    assert '"closure_ready": false' in mc._format_text(preview)

    captured, = mc.collect_criterion_receipts(repo, pr, repo="org/repo")
    saved_ledger = tl.load_lifecycle(path)
    saved = saved_ledger["observation_receipts"][-1]
    assert captured["receipt_id"] == saved["id"]
    assert saved_ledger["evidence"][:-2] == ledger["evidence"]
    ci, cleanup = saved_ledger["evidence"][-2:]
    assert ci["type"] == "ci"
    assert ci["url"] == captured["run_url"]
    assert ci["details"]["run_id"] == captured["run_id"]
    assert cleanup["type"] == "cleanup"
    assert all(row["details"]["merge_sha"] == captured["merge_sha"] for row in (ci, cleanup))
    assert saved["observation"]["github"]["closeout_run"]["unchecked_criteria"] == ["AC-RUN", "AC-DELIVERY"]

    applied = mc.run_merge_closeout(repo, 77, repo="org/repo", apply=True)
    assert applied.ok is True
    assert applied.criterion_receipts[0]["receipt_id"] == saved["id"]
    assert tl.load_lifecycle(path)["evidence"] == saved_ledger["evidence"]

    issue["body"] = checked_body
    ready = mc.run_merge_closeout(repo, 77, repo="org/repo", apply=True)
    assert ready.criterion_receipts[0]["closure_ready"] is True
    assert "mutate close-issue" in ready.criterion_receipts[0]["next_command"]


def test_criterion_receipts_skip_non_ledger_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lu_machinery.orchestration import task_closeout

    monkeypatch.setattr(tl, "canonical_state_root", lambda _: tmp_path)
    snapshot = tl.build_ac_snapshot(
        "- [x] **AC-ONE** — Done.\n",
        {"AC-ONE": {"due_state": "MERGED", "required_evidence": ["github"]}},
        finalized_at=NOW,
    )
    ledger = tl.build_lifecycle(
        _identity(), author_family="codex", ac_snapshot=snapshot,
        required_checks=["CI Gate"], now=NOW, pr_number=12345,
    )
    path = tl.lifecycle_path(tmp_path, ledger["identity"])
    tl.write_lifecycle(path, ledger)
    path.with_name("issue-12345-behavior-proof.json").write_text(
        json.dumps({"receipt": "not a lifecycle ledger"}), encoding="utf-8",
    )
    path.with_name("issue-\u0661\u0662\u0663\u0664\u0665.json").write_text(
        json.dumps({"receipt": "unicode digits are not a ledger name"}), encoding="utf-8",
    )
    path.with_name("issue-12345\u0666.json").write_text(
        json.dumps({"receipt": "mixed digits are not a ledger name"}), encoding="utf-8",
    )

    reports = mc.collect_criterion_receipts(
        tmp_path, mc.PullRequestInfo(77, "MERGED", "codex/branch", "a" * 40), repo="org/repo",
    )

    assert reports == []

    old, current = "learn-ukrainian/machinery", "agentic-machinery/machinery"
    identity = _identity()
    identity.update(
        repository=old,
        github_issue_url=f"https://github.com/{old}/issues/{identity['github_issue_number']}",
        stream_epic_url=f"https://github.com/{old}/issues/{identity['stream_epic']}",
    )
    legacy = tl.build_lifecycle(
        identity, author_family="codex", ac_snapshot=snapshot,
        required_checks=["CI Gate"], now=NOW, pr_number=77,
    )
    tl.write_lifecycle(tl.lifecycle_path(tmp_path, identity), legacy)
    monkeypatch.setattr(
        task_closeout.GhGitHubAdapter, "observe", lambda *a, **k: {"github": {"pr": {"head_sha": "b" * 40}}},
    )
    reports = mc.collect_criterion_receipts(
        tmp_path, mc.PullRequestInfo(77, "MERGED", "codex/branch", "a" * 40), repo=current,
    )
    assert reports == [{"closure_ready": False, "error": "CLOSEOUT_PR_HEAD_MOVED"}]


def test_merged_run_evidence_reads_the_repository_required_workflow(bound_case, tmp_path, monkeypatch) -> None:
    """Defect class: a repository whose required gate is not ci.yml can never prove a merged run (#516 blocker)."""
    ledger, observation, _, run, _ = bound_case
    run["path"] = ".github/workflows/ci-gate.yml"
    closeout_fixtures.fleet_row(monkeypatch, required_workflow=".github/workflows/ci-gate.yml")
    monkeypatch.setattr(mc, "_closeout_api", closeout_fixtures.closeout_reads(bound_case, tmp_path))

    _, report = mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)

    assert (report["run_id"], report["run_attempt"], report["merge_sha"]) == (123, 2, run["head_sha"])
    assert report["execution"]["run"]["path"] == ".github/workflows/ci-gate.yml"


def test_merged_run_evidence_default_workflow_still_refuses_other_runs(bound_case, tmp_path, monkeypatch) -> None:
    """Defect class: a row without required_workflow accepting a run of some workflow other than ci.yml."""
    ledger, observation, _, run, _ = bound_case
    run["path"] = ".github/workflows/ci-gate.yml"
    closeout_fixtures.fleet_row(monkeypatch)
    monkeypatch.setattr(mc, "_closeout_api", closeout_fixtures.closeout_reads(bound_case, tmp_path))

    with pytest.raises(mc.MergeCloseoutError, match="CLOSEOUT_MERGE_RUN_MISSING"):
        mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)


def test_text_report_renders_cleanup_and_criterion_residuals():
    result = mc.CloseoutResult(
        pr=mc.PullRequestInfo(77, "MERGED", "codex/branch", "a" * 40), apply=True,
        matched_worktrees=[".worktrees/dispatch/codex/example"],
        branch_status=mc.BranchStatus("codex/branch", False, False, "remote unavailable", "local retained"),
        ok=False, errors=["cleanup residual"], lifecycle_observations=[{"status": "recorded"}],
        criterion_receipts=[{"criteria_passed": True, "cleanup_residual": True, "closure_ready": False}],
    )
    text = mc._format_text(result)
    assert "  .worktrees/dispatch/codex/example" in text
    assert '"criteria_passed": true' in text
    assert '"closure_ready": false' in text
    assert "remote_error: remote unavailable" in text
    assert "local_error: local retained" in text
    assert text.endswith("errors:\n  cleanup residual\nRESIDUAL / ERROR")


def test_cross_repository_pr_identity_collision_does_not_block_closeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    branch = "codex/repository-collision"
    head = commit_on_branch(repo, branch, "collision.txt")
    publish_pr_head(repo, 42, branch, head)
    repository = "learn-ukrainian/learn-ukrainian.github.io"
    second_repository = "example/second-repository"
    merged = {
        "number": 42, "state": "MERGED", "headRefOid": head,
        "repository": {"nameWithOwner": repository},
        "url": f"https://github.com/{repository}/pull/42",
    }
    opened = {
        **merged, "state": "OPEN",
        "repository": {"nameWithOwner": second_repository},
        "url": f"https://github.com/{second_repository}/pull/42",
    }
    calls = patch_gh(
        monkeypatch, pr_number=42, state="MERGED", head_ref_name=branch, head_sha=head,
        branch_prs={branch: [merged]}, sha_prs={head: [merged]},
    )

    result = mc.run_merge_closeout(repo, 42, apply=True)

    assert result.ok is True, result.errors
    assert result.matched_worktrees == []
    assert result.branch_status is not None
    assert result.branch_status.remote_gone and result.branch_status.local_gone
    assert git(repo, "ls-remote", "--heads", "origin", branch) == ""
    lookups = [call for call in calls if "--repo" in call]
    assert lookups
    assert all(call[call.index("--repo") + 1] == repository for call in lookups)

    # Requests are repository restricted; a foreign row makes their proof unknown.
    for transport in ("rest", "graphql"):
        with monkeypatch.context() as scoped:
            rows = [opened, merged]
            if transport == "rest":
                rows = [
                    {
                        "number": row["number"], "state": "closed" if row["state"] == "MERGED" else "open",
                        "merged_at": "2026-01-02T03:04:05Z" if row["state"] == "MERGED" else None,
                        "head": {"sha": head, "ref": branch, "repo": {"full_name": "example/fork"}},
                        "base": {"repo": {"full_name": row["repository"]["nameWithOwner"]}},
                        "url": f"https://api.github.com/repos/{row['repository']['nameWithOwner']}/pulls/42",
                        "html_url": row["url"],
                    }
                    for row in rows
                ]
            scoped.setattr(
                rw, "_run_gh",
                lambda *args, rows=rows, transport=transport, **kwargs: subprocess.CompletedProcess(
                    [], 0, json.dumps([rows] if transport == "rest" else rows), ""
                ),
            )
            if transport == "rest":
                states, error = rw._query_pr_states_rest(repo, branch)
            else:
                states, error = rw._query_pr_states_graphql(repo, branch)
            assert states == []
            assert "repository does not match" in (error or "")
            if transport == "rest":
                scoped.setattr(
                    rw, "_run_gh",
                    lambda *args, row=rows[1], **kwargs: subprocess.CompletedProcess([], 0, json.dumps(row), ""),
                )
                states, error = rw._query_pr_by_number_rest(repo, 42)
                assert error is None and len(states) == 1
                assert states[0].repository == repository and states[0].head_sha == head
                scoped.setattr(
                    rw, "_run_gh",
                    lambda *args, row=rows[0], **kwargs: subprocess.CompletedProcess([], 0, json.dumps(row), ""),
                )
                states, error = rw._query_pr_by_number_rest(repo, 42)
                assert states == [] and "repository does not match" in (error or "")
                scoped.setattr(
                    mc, "_run_gh",
                    lambda *args, row=rows[1], **kwargs: subprocess.CompletedProcess([], 0, json.dumps(row), ""),
                )
                own_pr, error = mc._fetch_pr_info_rest(repo, 42, repo=repository)
                assert error == "" and own_pr is not None
                assert own_pr.repository == repository and own_pr.head_sha == head

    # A foreign row also invalidates the entire batched branch snapshot.
    from lu_machinery.hygiene import branch_sweep

    with monkeypatch.context() as scoped:
        scoped.setattr(
            branch_sweep.github_client, "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                [], 0, json.dumps({"data": {"repository": {"b0": {
                    "nodes": [opened, merged], "pageInfo": {"hasNextPage": False},
                }}}}), "",
            ),
        )
        states, error = branch_sweep._archive_pr_snapshot(repo, [branch], rw._query_pr_states)[branch]
        assert states == [] and "repository does not match" in (error or "")

    from lu_machinery.orchestration.task_family import git_safety

    for pr_number in (None, 42):
        with monkeypatch.context() as scoped:
            scoped.setattr(
                git_safety, "run_gh",
                lambda *args, pr_number=pr_number, **kwargs: subprocess.CompletedProcess(
                    [], 0, json.dumps(opened if pr_number else [opened]), "",
                ),
            )
            with pytest.raises(git_safety.GitHubQueryError, match="repository does not match"):
                git_safety.query_pr_by_head(repo, branch=branch, pr_number=pr_number)

    # An OPEN PR in the checkout's own repository must still block branch deletion.
    patch_gh(
        monkeypatch, pr_number=42, state="MERGED", head_ref_name=branch, head_sha=head,
        branch_prs={branch: [{**merged, "state": "OPEN"}]},
    )
    assert "open PR" in (mc._guard_branch_not_open(repo, branch) or "")


def test_renamed_repository_open_pr_refuses_branch_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redirected restricted lookup must not turn an OPEN PR into deletion proof."""
    repo = init_repo(tmp_path)
    branch = "codex/renamed-repository"
    head = commit_on_branch(repo, branch, "renamed.txt")
    repository = "example/original"
    renamed_repository = "example/renamed"
    monkeypatch.setattr(rw, "_github_owner_repo", lambda _: tuple(repository.split("/")))

    def redirected_lookup(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[1] == "api":
            payload = [[{
                "number": 43, "state": "open", "merged_at": None,
                "head": {"ref": branch, "sha": head},
                "base": {"repo": {"full_name": renamed_repository}},
            }]]
        else:
            assert args[1:3] == ["pr", "list"]
            assert args[args.index("--repo") + 1] == repository
            payload = [{
                "number": 43, "state": "OPEN", "headRefOid": head,
                "url": f"https://github.com/{renamed_repository}/pull/43",
            }]
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    monkeypatch.setattr(rw, "_run_gh", redirected_lookup)
    status = mc.verify_branch_gone(
        repo, mc.PullRequestInfo(42, "MERGED", branch, head, repository), apply=True,
    )

    assert status is not None
    assert status.remote_gone is False, "restricted lookup lost the OPEN PR and deleted its remote branch"
    assert status.local_gone is False
    assert "PR guard unavailable" in (status.remote_error or "")
    assert "PR guard unavailable" in (status.local_error or "")
    assert git(repo, "rev-parse", f"refs/heads/{branch}") == head
    assert git(repo, "ls-remote", "--heads", "origin", branch).split()[0] == head


def _forbid_cwd_checkout_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defect class is a closeout checkout chosen from the working directory."""

    def discovered(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("cwd checkout discovery")

    monkeypatch.setattr(mc.rw, "resolve_repo_root", discovered)
    monkeypatch.setattr(mc.rw, "primary_checkout_root", discovered)


def _capture_closeout(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake_run(repo_root: Path, pr_number: int, **kwargs: Any) -> mc.CloseoutResult:
        seen["repo_root"] = repo_root
        seen["pr_number"] = pr_number
        seen["repo"] = kwargs.get("repo")
        return mc.CloseoutResult(
            pr=mc.PullRequestInfo(pr_number, "MERGED", "branch", "abc", "learn-ukrainian/machinery"),
            apply=False,
            matched_worktrees=[],
            branch_status=None,
            ok=True,
        )

    monkeypatch.setattr(mc, "run_merge_closeout", fake_run)
    return seen


def test_main_explicit_repo_root_does_not_discover_a_checkout_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: an explicit --repo-root must stay that path, including when cwd is not a checkout."""
    explicit = tmp_path / "explicit-checkout"
    explicit.mkdir()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    _forbid_cwd_checkout_discovery(monkeypatch)

    def no_state(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("state root consulted")

    monkeypatch.setattr(mc, "state_root", no_state)
    seen = _capture_closeout(monkeypatch)

    exit_code = mc.main(["9", "--repo-root", str(explicit), "--repo", "not-a-slug", "--json"])

    assert exit_code == 0
    assert seen["repo_root"] == explicit.resolve()
    assert seen["repo"] == "not-a-slug"
    assert json.loads(capsys.readouterr().out)["ok"] is True


@pytest.mark.parametrize("active", ["learn-ukrainian/machinery", "agentic-machinery/machinery"])
def test_main_without_repo_root_selects_catalog_checkout_from_unrelated_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active: str,
) -> None:
    """Defect class: either slug must select the same sibling and dispatch reads to the active slug."""
    from lu_machinery.common import git_credentials

    monkeypatch.setattr(
        git_credentials, "load_selector",
        lambda **_kwargs: git_credentials.SelectorState({"machinery": active}, "d" * 64),
    )
    layout = tmp_path / "layout"
    primary = layout / "learn-ukrainian"
    checkout = layout / "machinery"
    primary.mkdir(parents=True)
    checkout.mkdir()
    git(checkout, "init", "--initial-branch=main")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    _forbid_cwd_checkout_discovery(monkeypatch)
    monkeypatch.setattr(mc, "state_root", lambda start=None, env=None: primary)
    seen = _capture_closeout(monkeypatch)

    for spelling in ("learn-ukrainian/machinery", "agentic-machinery/machinery", "machinery"):
        assert mc.main(["113", "--repo", spelling, "--json"]) == 0
        assert seen["repo_root"] == checkout.resolve()
        assert seen["repo"] == active


def test_main_unknown_or_missing_repo_refuses_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: an unknown or omitted --repo must exit 2 with the allowlist, and must not read cwd."""
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    _forbid_cwd_checkout_discovery(monkeypatch)

    def no_state(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("state root consulted for an unknown repo")

    monkeypatch.setattr(mc, "state_root", no_state)

    unknown = mc.main(["113", "--repo", "no-such/repo", "--json"])
    unknown_payload = json.loads(capsys.readouterr().out)
    missing = mc.main(["113", "--json"])
    missing_payload = json.loads(capsys.readouterr().out)

    assert unknown == 2
    assert unknown_payload["ok"] is False
    assert "no-such/repo" in unknown_payload["error"]
    assert "learn-ukrainian/machinery" in unknown_payload["error"]
    assert "working directory" in unknown_payload["error"]
    assert missing == 2
    assert missing_payload["ok"] is False
    assert "allowlisted" in missing_payload["error"]


def test_main_missing_catalog_checkout_refuses_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: a catalog repo whose sibling checkout is absent exits 2 with the clone remedy."""
    primary = tmp_path / "layout" / "learn-ukrainian"
    primary.mkdir(parents=True)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    _forbid_cwd_checkout_discovery(monkeypatch)
    monkeypatch.setattr(mc, "state_root", lambda start=None, env=None: primary)

    exit_code = mc.main(["113", "--repo", "learn-ukrainian/machinery", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 2
    assert payload["ok"] is False
    assert "sibling checkout" in payload["error"]
    assert "agentic-machinery/machinery" in payload["error"]


@pytest.mark.parametrize("spelling", ["infra-private", "learn-ukrainian/learn-ukrainian-infra-private"])
def test_main_missing_private_checkout_refusal_names_no_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], spelling: str
) -> None:
    """Defect class: a missing private-catalog checkout must refuse neutrally, never printing its expected path."""
    layout = tmp_path / "layout"
    primary = layout / "learn-ukrainian"
    primary.mkdir(parents=True)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    _forbid_cwd_checkout_discovery(monkeypatch)
    monkeypatch.setattr(mc, "state_root", lambda start=None, env=None: primary)

    exit_code = mc.main(["113", "--repo", spelling, "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 2
    assert payload["ok"] is False
    assert payload["error"].startswith("PRIVATE_REVIEW_TARGET_UNRESOLVED")
    assert str(layout) not in payload["error"]


def test_main_known_repo_without_state_anchor_refuses_with_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: a known --repo with no state anchor exits 2 and names the anchor to set."""
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    _forbid_cwd_checkout_discovery(monkeypatch)
    monkeypatch.delenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", raising=False)
    monkeypatch.delenv("LEARN_UKRAINIAN_STATE_ROOT", raising=False)

    exit_code = mc.main(["113", "--repo", "learn-ukrainian/machinery"])
    error = capsys.readouterr().err

    assert exit_code == 2
    assert "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT" in error
    assert "merge_closeout:" in error


def test_main_help_resolves_no_checkout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: --help must succeed with no root configured and must not select a checkout."""

    def no_state(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("state root consulted during --help")

    monkeypatch.setattr(mc, "state_root", no_state)
    _forbid_cwd_checkout_discovery(monkeypatch)

    with pytest.raises(SystemExit) as caught:
        mc.main(["--help"])

    help_text = capsys.readouterr().out
    assert caught.value.code == 0
    assert "fleet catalog" in help_text
    assert "current directory" not in help_text


@pytest.mark.parametrize(("payload_slug", "accepted"), [("org/repo", True), ("neworg/repo", True), ("evil/repo", False)])
@pytest.mark.parametrize("active", ["org/repo", "neworg/repo"])
def test_fetch_pr_info_binds_either_baked_slug_of_the_requested_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload_slug: str, accepted: bool, active: str,
) -> None:
    """Defect class: a payload naming the other baked slug of the same repository is refused, or a slug
    with the same repository name under another owner is accepted (--repo spells the old slug)."""
    from lu_machinery.common import git_credentials
    from tests.test_fleet_repos import transferred_catalog

    row = transferred_catalog(monkeypatch)
    monkeypatch.setattr(
        git_credentials, "load_selector",
        lambda **_kwargs: git_credentials.SelectorState({row.key: active}, "d" * 64),
    )
    rest = {
        "number": 42, "state": "closed", "merged_at": "2026-01-02T03:04:05Z", "head": {"ref": "b", "sha": "a" * 40},
        "base": {"repo": {"full_name": payload_slug}}, "html_url": f"https://github.com/{payload_slug}/pull/42",
    }
    graphql = {"number": 42, "state": "MERGED", "headRefName": "b", "headRefOid": "a" * 40,
               "url": f"https://github.com/{payload_slug}/pull/42"}

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[0] == "gh", args
        if args[1] == "api":
            assert args[-1] == f"repos/{active}/pulls/42"
        else:
            assert args[args.index("--repo") + 1] == active
        return subprocess.CompletedProcess(args, 0, json.dumps(rest if args[1] == "api" else graphql), "")

    monkeypatch.setattr(mc.github_client, "run", fake_run)

    if not accepted:
        with pytest.raises(mc.MergeCloseoutError, match="does not match requested"):
            mc.fetch_pr_info(tmp_path, 42, repo="org/repo")
        return
    assert mc.fetch_pr_info(tmp_path, 42, repo="org/repo") == mc.PullRequestInfo(
        42, "MERGED", "b", "a" * 40, repository="org/repo"
    )


direct_case = closeout_fixtures.direct_case


def test_direct_closeout_preserves_author_and_checks_across_workflows(direct_case, tmp_path, monkeypatch):
    """A direct merge must not need a group or lose criterion steps outside the first workflow."""
    from lu_machinery.orchestration import task_closeout

    ledger, observation, pull, _, runs, _ = direct_case
    body = observation["github"]["issue"]["body"] + "- [x] **AC-CLEAN** — CI and cleanup.\n"
    observation["github"]["issue"]["body"] = body
    ledger["ac_snapshot"] = tl.build_ac_snapshot(body, {
        "AC-RUN": {"due_state": "MERGED", "required_evidence": ["test", "review", "ci"]},
        "AC-CLEAN": {"due_state": "CLEANED_UP", "required_evidence": ["ci", "cleanup"]},
    }, finalized_at=NOW)
    path = tl.issue_lifecycle_path(tmp_path, "org/repo", 42)
    tl.write_lifecycle(path, ledger)
    pr = mc.PullRequestInfo(77, "MERGED", "codex/42-closeout", pull["head"]["sha"])
    monkeypatch.setattr(tl, "canonical_state_root", lambda _: tmp_path)
    monkeypatch.setattr(task_closeout.GhGitHubAdapter, "observe", lambda *a, **k: deepcopy(observation))
    report, = mc.collect_criterion_receipts(tmp_path, pr, repo="org/repo")
    assert report["closure_ready"], report
    assert [row["id"] for row in report["execution"]["runs"]] == [run["id"] for run in runs]
    assert "merge_group" not in json.dumps(report)
    assert report["criteria"][0]["executed"][0]["job_id"] == 456
    saved = tl.load_lifecycle(path)
    assert saved["observation_receipts"][:-1] == ledger["observation_receipts"]
    assert saved["evidence"][:2] == ledger["evidence"]
    assert saved["evidence"][-2]["details"]["required_job_ids"] == list(range(452, 457))
    assert saved["evidence"][-1]["type"] == "cleanup"
    observed = saved["observation_receipts"][-1]["observation"]
    assert observed["github"]["pr"] == observation["github"]["pr"]
    assert mc.lifecycle_observation.validated_merged_criteria(saved, observed)["closure_ready"]


@pytest.mark.parametrize("defect", [
    "unknown_mode", "moved_head", "wrong_merge", "missing_check", "superseded_green",
    "wrong_workflow", "wrong_path", "other_pr", "wrong_attempt", "group_required", "missing_job",
    "ambiguous_branch", "same_second_overlap", "newer_red", "unknown_branch", "no_flag", "conflicting_attempt", "wrong_app",
])
def test_direct_closeout_refuses_unbound_or_superseded_execution(direct_case, tmp_path, monkeypatch, defect):
    ledger, observation, pull, mode, runs, jobs = direct_case
    checks = observation["github"]["pr"]["checks"]
    if defect == "unknown_mode":
        mode["isMergeQueueEnabled"] = 0
    elif defect == "moved_head":
        mode["headRefOid"] = "d" * 40
    elif defect == "wrong_merge":
        pull["merge_commit_sha"] = "e" * 40
    elif defect == "missing_check":
        checks.pop(1)
    elif defect == "superseded_green":
        checks.append(dict(checks[0], startedAt=NOW, conclusion="FAILURE"))
    elif defect == "wrong_workflow":
        checks[2]["workflowId"] = 888
    elif defect == "wrong_app":
        checks[0]["appId"] = 42
    elif defect == "wrong_path":
        runs[1]["path"] = ".github/workflows/unrelated.yml"
    elif defect == "other_pr":
        runs[0]["pull_requests"] = [{"number": 78}]
    elif defect == "wrong_attempt":
        jobs[121][0]["run_attempt"] = 1
    elif defect == "ambiguous_branch":
        monkeypatch.setattr(mc, "_gh_json", lambda *a, **k: [[
            {"number": number, "head": {"label": "org:codex/42-closeout"}, "created_at": pull["created_at"]}
            for number in (77, 78)
        ]])
    elif defect == "same_second_overlap":
        monkeypatch.setattr(mc, "_gh_json", lambda *a, **k: [[
            {"number": 77, "head": {"label": "org:codex/42-closeout"}},
            {"number": 78, "head": {"label": "org:codex/42-closeout"},
             "created_at": "2026-07-15T12:00:00Z", "closed_at": pull["created_at"]},
        ]])
    elif defect == "unknown_branch":
        pull["base"].pop("ref")
    elif defect == "no_flag":
        mode.pop("isMergeQueueEnabled")
    elif defect == "newer_red":
        runs.append(dict(runs[0], id=999, conclusion="failure", html_url="https://github.com/org/repo/actions/runs/999"))
        jobs[999] = []
    elif defect == "conflicting_attempt":
        runs[0]["run_attempt"] = False
    elif defect == "group_required":
        mode["isMergeQueueEnabled"] = True
    else:
        jobs[121].pop()
    with pytest.raises((mc.MergeCloseoutError, mc.lifecycle_observation.ObservationRefusal), match="CLOSEOUT_"):
        mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert "closeout_run" not in observation["github"]


@pytest.mark.parametrize("enabled", [False, True, None, 0])
def test_single_workflow_empty_group_search_requires_explicit_direct_mode(
    direct_case, tmp_path, monkeypatch, enabled,
):
    """Missing group runs alone cannot qualify even an otherwise green PR."""
    ledger, observation, _, mode, runs, _ = direct_case
    ledger["required_checks"] = ["CI Gate"]
    closeout_fixtures.fleet_row(monkeypatch, required_workflow=runs[-1]["path"])
    mode["isMergeQueueEnabled"] = enabled
    if enabled is False:
        updated, report = mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
        assert report["execution"]["queue_enabled"] is False
        assert report["execution"]["runs"][0]["id"] == runs[-1]["id"]
        assert mc.lifecycle_observation.validated_merged_criteria(updated, observation)["closure_ready"]
    else:
        reason = "CLOSEOUT_MERGE_RUN_MISSING" if enabled is True else "CLOSEOUT_QUEUE_MODE_UNKNOWN"
        with pytest.raises(mc.MergeCloseoutError, match=reason):
            mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)


@pytest.mark.parametrize("defect", ["failed", "wrong_workflow", "wrong_branch"])
def test_bad_candidate_never_downgrades_to_green_direct_run(
    direct_case, tmp_path, monkeypatch, defect,
):
    """A bad candidate remains blocking even if the current queue flag is false."""
    ledger, observation, pull, _, runs, _ = direct_case
    ledger["required_checks"] = ["CI Gate"]
    closeout_fixtures.fleet_row(monkeypatch, required_workflow=runs[-1]["path"])
    candidate = dict(runs[-1], id=999, event="merge_group", head_sha=pull["merge_commit_sha"],
                     head_branch="gh-readonly-queue/main/pr-77-abcdef",
                     html_url="https://github.com/org/repo/actions/runs/999")
    if defect == "failed":
        candidate["conclusion"] = "failure"
    elif defect == "wrong_workflow":
        candidate["path"] = runs[0]["path"]
    else:
        candidate["head_branch"] = "gh-readonly-queue/main/pr-78-abcdef"
    read = mc._closeout_api

    def api(root, request):
        if request.verb == "read-runs":
            return [{"total_count": 1, "workflow_runs": [candidate]}]
        if request.verb == "read-run" and request.fields["number"] == 999:
            return candidate
        if request.verb == "read-jobs" and request.fields["number"] == 999:
            return [{"total_count": 0, "jobs": []}]
        return read(root, request)

    monkeypatch.setattr(mc, "_closeout_api", api)
    with pytest.raises((mc.MergeCloseoutError, mc.lifecycle_observation.ObservationRefusal),
                       match=r"CLOSEOUT_MERGE_RUN_(MISSING|MISMATCH)"):
        mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert "closeout_run" not in observation["github"]


def test_direct_registry_preserves_conditional_repair_and_separates_status_producers():
    """A missing producer or lost repair workflow must not silently narrow the gate."""
    import yaml

    from lu_machinery.opsec import prepublish

    fixture = yaml.safe_load((Path(__file__).resolve().parents[1] / "review/fixtures/fleet_repo_workflows.yaml").read_text())
    rows = prepublish._packaged_catalog()
    assert {key: row["direct_checks"] for key, row in rows.items() if "direct_checks" in row} == fixture["direct_checks"]
    for key, rules in fixture["direct_checks"].items():
        assert set(rows[key]["required_workflow"]) == set(rules["pull_request"].values()) | {rules["conditional"]}
        assert set(rows[key]["required_workflow"]) == set(fixture["repos"][key]["pull_request"])
        assert set(rules["pull_request_target"].values()).isdisjoint(rows[key]["required_workflow"])


@pytest.fixture
def filtered_case(direct_case, tmp_path, monkeypatch):
    ledger, observation, pull, _, runs, jobs = direct_case
    pr = observation["github"]["pr"]
    pr["files"] = ["notes.md"]
    pull["base"]["sha"] = "c" * 40
    pull["changed_files"] = 1
    conditional = ".github/workflows/filtered.yml"
    runs[2]["event"] = "pull_request_target"
    producers = {job["name"]: run["path"] for run in runs for job in jobs[run["id"]]}
    rules = {"pull_request_target": {"Smoke": producers.pop("Smoke")}, "conditional": conditional, "pull_request": producers}
    closeout_fixtures.fleet_row(monkeypatch, required_workflow=[runs[i]["path"] for i in (0, 1, 3)] + [conditional],
                                direct_checks=rules)
    # Model the gh rollup without numeric IDs. The independent check-run response
    # supplies the app and suite that a copied details URL cannot prove.
    rest = []
    for run in runs:
        run["check_suite_id"] = 800 + run["id"]
        run["name"] = f"Workflow {run['id']}"
        for job in jobs[run["id"]]:
            rest.append({"id": job["id"], "name": job["name"], "head_sha": run["head_sha"],
                         "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": run["check_suite_id"]},
                         "details_url": job["html_url"], "status": "completed", "conclusion": "success"})
            check = next(c for c in pr["checks"] if c["url"] == job["html_url"])
            for key in ("workflowId", "appSlug", "appId"):
                check.pop(key)
            check["workflowName"] = run["name"]
    original = mc._closeout_api

    def api(root, request):
        if request.verb == "read-checks":
            assert request.fields["sha"] == pull["head"]["sha"]
            return [{"total_count": len(rest), "check_runs": rest}]
        return original(root, request)

    monkeypatch.setattr(mc, "_closeout_api", api)
    source = {"yaml": "on:\n  pull_request:\n    paths: ['src/**', 'one.txt', 'two.txt', 'three.txt']\n"}
    paths = ["notes.md"]

    def pinned_git(root, args):
        if args[0] == "merge-base":
            return "c" * 40
        if args[0] == "rev-parse":
            return "\n".join(("d" if not source.get("drift") or arg.startswith("a") else "e") * 40
                             for arg in args[1:] if ":" in arg)
        if args[0] == "cat-file":
            return source["yaml"]
        if args[0] == "diff":
            return "\0".join(paths) + "\0"
        raise AssertionError(args)

    monkeypatch.setattr(tl, "_run_git", pinned_git)
    return ledger, observation, runs, jobs, rest, source, paths


def _add_filtered_run(runs, jobs):
    url = "https://github.com/org/repo/actions/runs/124"
    runs.append(dict(runs[0], id=124, workflow_id=704, path=".github/workflows/filtered.yml", html_url=url))
    jobs[124] = [dict(jobs[120][0], id=457, run_id=124, name="Conditional", html_url=url + "/job/457")]


@pytest.mark.parametrize("filename", ["notes.md", "src/nested/file", "two.txt"])
def test_filtered_direct_closeout_keeps_target_out_of_execution(filtered_case, tmp_path, filename, monkeypatch):
    """A green target status and absent out-of-scope run must not hide valid PR execution."""
    from lu_machinery.orchestration import task_closeout

    ledger, observation, runs, jobs, _, _, paths = filtered_case
    observation["github"]["pr"]["files"] = paths[:] = [filename]
    if filename != "notes.md":
        _add_filtered_run(runs, jobs)
    path = tl.issue_lifecycle_path(tmp_path, "org/repo", 42)
    tl.write_lifecycle(path, ledger)
    monkeypatch.setattr(tl, "canonical_state_root", lambda _: tmp_path)
    monkeypatch.setattr(task_closeout.GhGitHubAdapter, "observe", lambda *a, **k: deepcopy(observation))
    pr = mc.PullRequestInfo(77, "MERGED", "codex/42-closeout", runs[0]["head_sha"])
    report, = mc.collect_criterion_receipts(tmp_path, pr, repo="org/repo")
    assert report["closure_ready"], report
    assert {row["job_id"] for row in report["criteria"][0]["executed"]} == {456}
    updated = tl.load_lifecycle(path)
    saved = updated["observation_receipts"][-1]["observation"]
    assert saved["github"]["pr"] == observation["github"]["pr"]
    assert mc.lifecycle_observation.validated_merged_criteria(updated, saved)["closure_ready"]


@pytest.mark.parametrize("defect", [
    "missing_required", "missing_target", "wrong_event", "wrong_branch", "wrong_head", "stale", "failed",
    "wrong_app", "wrong_suite", "wrong_url", "wrong_producer", "missing_check", "wrong_status", "later_red",
    "inside_missing", "conditional_failed", "conditional_failed_drift", "conditional_foreign_pr_drift",
    "unknown_files", "incomplete_files", "drift", "unsupported",
    "unbound_app", "extra_ledger_check", "short_ledger", "contradictory_ids", "missing_rest",
])
def test_direct_status_or_filter_uncertainty_blocks_closeout(filtered_case, tmp_path, defect):
    """Neither incomplete execution nor uncertain applicability can prove a direct landing."""
    ledger, observation, runs, jobs, rest, source, paths = filtered_case
    pr = observation["github"]["pr"]
    if defect == "missing_required":
        runs.pop(0)
    elif defect == "missing_target":
        runs.pop(2)
    elif defect == "wrong_event":
        runs[2]["event"] = "pull_request"
    elif defect == "wrong_branch":
        runs[2]["head_branch"] = "other"
    elif defect == "wrong_head":
        runs[2]["head_sha"] = "f" * 40
    elif defect == "stale":
        runs[2]["created_at"] = "2026-07-14T09:00:00Z"
    elif defect == "failed":
        jobs[122][0]["conclusion"] = "failure"
    elif defect == "wrong_app":
        rest[3]["app"]["id"] = 1
    elif defect == "unbound_app":
        rest[3].pop("app")
    elif defect == "missing_rest":
        rest.pop(3)
    elif defect == "extra_ledger_check":
        ledger["required_checks"].append("Other")
    elif defect == "short_ledger":
        ledger["required_checks"].remove("Smoke")
        jobs[122][0]["conclusion"] = "skipped"
    elif defect == "contradictory_ids":
        pr["checks"][3]["workflowId"] = 17
    elif defect == "wrong_suite":
        rest[3]["check_suite"]["id"] = 1
    elif defect == "wrong_url":
        pr["checks"][3]["url"] = pr["checks"][0]["url"]
    elif defect == "wrong_producer":
        runs[0]["path"], runs[1]["path"] = runs[1]["path"], runs[0]["path"]
    elif defect == "missing_check":
        pr["checks"].pop(3)
    elif defect == "wrong_status":
        pr["checks"][3]["conclusion"] = "SKIPPED"
    elif defect == "later_red":
        runs.append(dict(runs[2], id=999, conclusion="failure", html_url="https://github.com/org/repo/actions/runs/999"))
        jobs[999] = []
    elif defect == "inside_missing":
        pr["files"] = paths[:] = ["src/changed"]
    elif defect == "conditional_failed":
        _add_filtered_run(runs, jobs)
        runs[-1]["conclusion"] = "failure"
    elif defect == "conditional_failed_drift":
        _add_filtered_run(runs, jobs)
        runs[-1]["conclusion"] = "failure"
        source["drift"] = True
    elif defect == "conditional_foreign_pr_drift":
        _add_filtered_run(runs, jobs)
        runs[-1]["pull_requests"] = [{"number": 999}]
        source["drift"] = True
    elif defect == "unknown_files":
        pr.pop("files")
    elif defect == "incomplete_files":
        paths.append("src/hidden")
    elif defect == "drift":
        source["drift"] = True
    else:
        source["yaml"] = "on: {pull_request: {paths: ['!docs/**']}}"
    # A drifted filter must not be consulted when a conditional run is recorded:
    # the exact run refusal proves verification happened instead of Git proof.
    expected = {"conditional_failed_drift": r"^CLOSEOUT_MERGE_RUN_MISMATCH$",
                "conditional_foreign_pr_drift": r"^CLOSEOUT_PR_RUN_MISMATCH$"}.get(defect, "CLOSEOUT_")
    with pytest.raises((mc.MergeCloseoutError, mc.lifecycle_observation.ObservationRefusal), match=expected):
        mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert "closeout_run" not in observation["github"]


def test_green_conditional_run_is_accepted_without_filter_proof(filtered_case, tmp_path):
    """Defect class: a changed or unreadable filter must not refuse a conditional run that executed green."""
    ledger, observation, runs, jobs, _, source, paths = filtered_case
    observation["github"]["pr"]["files"] = paths[:] = ["src/nested/file"]
    _add_filtered_run(runs, jobs)
    source.update(drift=True, yaml="{")
    updated, report = mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert report["closure_ready"], report
    assert ".github/workflows/filtered.yml" in {row["path"] for row in report["execution"]["runs"]}
    assert mc.lifecycle_observation.validated_merged_criteria(updated, observation)["closure_ready"]


def test_target_job_cannot_supply_criterion_test_even_with_exact_steps(filtered_case, tmp_path):
    """A lifecycle job with the same successful step cannot prove execution on PR code."""
    ledger, observation, _, jobs, *_ = filtered_case
    jobs[123][0]["steps"] = []
    ledger = closeout_fixtures.evidence(ledger, "test", url=jobs[122][0]["html_url"],
                                       details={"step_names": ["Run criterion tests"]})
    updated, report = mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert not report["closure_ready"]
    assert report["criteria"][0]["executed"] == []
    assert "test" in mc.lifecycle_observation.validated_merged_criteria(updated, observation)["criteria"][0]["missing"]


@pytest.mark.parametrize("defect", ["target", "proof", "wrong_suite", "paths", "incomplete", "target_removed"])
def test_direct_replay_rechecks_target_and_path_proof(filtered_case, tmp_path, defect):
    """A rehashed receipt cannot change target identity, Git applicability or required evidence."""
    ledger, observation, *_ = filtered_case
    updated, report = mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert report["closure_ready"]
    execution = report["execution"]
    if defect == "target":
        execution["runs"][-1]["event"] = "pull_request"
    elif defect == "proof":
        execution.pop("check_runs")
    elif defect == "wrong_suite":
        execution["check_runs"][3]["suite_id"] = 1
    elif defect == "paths":
        observation["github"]["pr"]["files"] = ["src/changed"]
    elif defect == "incomplete":
        execution["pull"]["base"].pop("sha")
    else:
        execution["runs"].pop()
    report["execution_sha256"] = tl.digest(execution)
    with pytest.raises(mc.lifecycle_observation.ObservationRefusal, match="CLOSEOUT_"):
        mc.lifecycle_observation.validated_merged_criteria(updated, observation)


def test_pinned_workflow_ignores_checkout_and_rejects_landing_drift(tmp_path):
    """Only equal committed trigger blobs and the exact Git diff can prove exclusion."""
    repo = init_repo(tmp_path)
    workflow = ".github/workflows/filtered.yml"
    path = repo / workflow
    path.parent.mkdir(parents=True)
    path.write_text("on:\n  pull_request:\n    paths: ['src/**', 'one.txt']\n")
    git(repo, "add", workflow)
    git(repo, "commit", "-m", "Define filter")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "notes.md").write_text("change")
    git(repo, "add", "notes.md")
    git(repo, "commit", "-m", "Change outside filter")
    head = git(repo, "rev-parse", "HEAD")
    pull = {"base": {"sha": base, "ref": "main"}, "head": {"sha": head}, "merge_commit_sha": head, "changed_files": 1}
    path.write_text("on: {pull_request: {paths: ['notes.md']}}")
    with mc.lifecycle_observation.repository_context(repo):
        assert not mc.lifecycle_observation._conditional_applies(pull, {"files": ["notes.md"]}, workflow)
        git(repo, "commit", "-am", "Change filter in landing")
        pull["merge_commit_sha"] = git(repo, "rev-parse", "HEAD")
        with pytest.raises(mc.lifecycle_observation.ObservationRefusal, match="CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN"):
            mc.lifecycle_observation._conditional_applies(pull, {"files": ["notes.md"]}, workflow)


def test_missing_local_revision_has_its_own_actionable_refusal(tmp_path):
    """Defect class: an unfetched revision must not masquerade as an unreadable filter."""
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", "--initial-branch=main", str(repo))
    git(repo, "config", "user.email", "tester@example.com")
    git(repo, "config", "user.name", "Test User")
    workflow = ".github/workflows/filtered.yml"
    (repo / workflow).parent.mkdir(parents=True)
    (repo / workflow).write_text("on:\n  pull_request:\n    paths: ['src/**']\n")
    git(repo, "add", workflow)
    git(repo, "commit", "-m", "Define filter")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "notes.md").write_text("change")
    git(repo, "add", "notes.md")
    git(repo, "commit", "-m", "Change outside filter")
    head = git(repo, "rev-parse", "HEAD")
    unfetched = "0123456789abcdef" * 2 + "01234567"
    pull = {"number": 77, "base": {"sha": unfetched, "ref": "main"}, "head": {"sha": head},
            "merge_commit_sha": head, "changed_files": 1}
    refusal = mc.lifecycle_observation.ObservationRefusal
    with mc.lifecycle_observation.repository_context(repo):
        with pytest.raises(refusal, match=(
            rf"^CLOSEOUT_CONDITIONAL_REVISION_MISSING: {unfetched}; run git fetch --no-tags origin main "
            r"refs/pull/77/head in the closeout checkout, then rerun closeout$"
        )):
            mc.lifecycle_observation._conditional_applies(pull, {"files": ["notes.md"]}, workflow)
        # A valid branch name with shell metacharacters stays one quoted argument.
        pull["base"]["ref"] = "release/(v1)"
        with pytest.raises(refusal, match=re.escape("origin 'release/(v1)' refs/pull/77/head in")):
            mc.lifecycle_observation._conditional_applies(pull, {"files": ["notes.md"]}, workflow)
        pull["base"].update(sha=base, ref="main")
        assert not mc.lifecycle_observation._conditional_applies(pull, {"files": ["notes.md"]}, workflow)
        git(repo, "rm", "-q", workflow)
        git(repo, "commit", "-m", "Remove filter in landing")
        pull["merge_commit_sha"] = git(repo, "rev-parse", "HEAD")
        # Every revision exists, so an absent workflow keeps the filter code.
        with pytest.raises(refusal, match=r"^CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN$"):
            mc.lifecycle_observation._conditional_applies(pull, {"files": ["notes.md"]}, workflow)


_FIRST, _FINAL = "a" * 40, "b" * 40


@pytest.fixture
def ungated_pr(monkeypatch):
    """A merged PR of a repository without a CI Gate check: two required workflows ran on both of its heads."""
    paths = [".github/workflows/build.yml", ".github/workflows/scan.yml"]
    closeout_fixtures.fleet_row(monkeypatch, required_workflow=paths)
    head = {"ref": "topic", "sha": _FINAL, "repo": {"full_name": "org/repo"}}
    pull = {"number": 77, "head": {**head, "label": "org:topic"}, "created_at": "2026-12-29T08:00:00Z",
            "merged_at": "2026-12-29T12:00:00Z"}

    def run(number, workflow, sha, hour, attempt=1):
        return {"id": number, "workflow_id": 700 + workflow, "path": f"{paths[workflow]}@main", "event": "pull_request",
                "head_branch": "topic", "head_sha": sha, "head_repository": {"full_name": "org/repo"},
                "pull_requests": [], "run_attempt": attempt, "status": "completed",
                "created_at": f"2026-12-29T{hour:02}:00:00Z", "run_started_at": f"2026-12-29T{hour:02}:0{attempt}:00Z",
                "updated_at": f"2026-12-29T{hour:02}:3{attempt}:00Z"}

    listings = {"build.yml": [run(1, 0, _FIRST, 9), run(2, 0, _FINAL, 10, attempt=2)],
                "scan.yml": [run(3, 1, _FIRST, 9), run(4, 1, _FINAL, 10), run(5, 1, _FINAL, 7)]}
    checks: list = []

    def github(_root, path, *, paginate=False):
        path = path.removeprefix("repos/org/repo/")
        if path.startswith("pulls?"):
            return [[pull]]
        if "/check-runs?" in path:
            return [{"total_count": len(checks), "check_runs": checks}]
        if path.startswith("actions/workflows/"):
            rows = listings[path.split("/")[2]]
            return [{"total_count": len(rows), "workflow_runs": rows}]
        assert path == "actions/runs/2/attempts/1"
        return {**listings["build.yml"][1], "run_attempt": 1, "run_started_at": "2026-12-29T10:00:30Z"}

    monkeypatch.setattr(mc, "_gh_json", github)
    return SimpleNamespace(listings=listings, checks=checks,
                           read=lambda: mc._ci_attempts(Path("."), "org/repo", 77, _FINAL, pull))


def test_landing_without_a_ci_gate_records_every_required_workflow(ungated_pr):
    """A repository with no check named CI Gate landed every pull request with unknown CI."""
    attempts = ungated_pr.read()
    # Run 5 started before the pull request was opened: it is not part of its wait.
    assert attempts is not None
    assert sorted((row["id"], row["run_attempt"], row["head_sha"]) for row in attempts) == [
        (1, 1, _FIRST), (2, 1, _FINAL), (2, 2, _FINAL), (3, 1, _FIRST), (4, 1, _FINAL)]


@pytest.mark.parametrize("defect", ["final_head_unchecked", "foreign_workflow", "unreadable_gate", "registry_refuses"])
def test_landing_without_proof_of_its_ci_stays_unknown(ungated_pr, monkeypatch, defect):
    """Missing evidence must never read as a complete CI history."""
    from lu_machinery.review import repair_round

    if defect == "final_head_unchecked":
        for rows in ungated_pr.listings.values():
            rows[:] = [row for row in rows if row["head_sha"] != _FINAL]
    elif defect == "foreign_workflow":
        ungated_pr.listings["scan.yml"][0]["path"] = ".github/workflows/other.yml"
    elif defect == "unreadable_gate":
        ungated_pr.checks.append({"id": 9, "name": "CI Gate", "head_sha": _FINAL})
    else:
        def refuse(_slug):
            raise repair_round.RepairRefused(repair_round.EVIDENCE, "no such row")

        monkeypatch.setattr(repair_round, "required_workflows", refuse)
    assert ungated_pr.read() is None
