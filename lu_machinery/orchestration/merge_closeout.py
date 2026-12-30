#!/usr/bin/env python3
"""Prove a PR is MERGED, then close it out: prove no dispatch worktree still
holds it and that its remote and local branch are gone.

``gh pr merge`` (or the merge queue) reporting MERGED is not closeout --
branch deletion is frequently skipped afterward. This CLI makes the full
closeout a single command instead of a checklist an orchestrator can forget.
The dispatcher removes each task's worktree when the task settles; a worktree
it kept is reported here as a residual, never removed.

    .venv/bin/python -m lu_machinery.orchestration.merge_closeout <pr-number> --repo owner/name --apply

Default is dry-run; it reports a kept matched worktree as residual, as apply does. See docs/runbooks/worktree-cleanup.md
§ Immediate cleanup after merge.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import quote

_IMPORT_ROOT = str(Path(__file__).resolve().parents[2])
if _IMPORT_ROOT not in sys.path:
    sys.path.insert(0, _IMPORT_ROOT)
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.repo_root import MachineryConfigError, state_root
from lu_machinery.orchestration import lifecycle_observation
from lu_machinery.orchestration import scheduled_worktree_cleanup as swc
from lu_machinery.orchestration import worktree_git as rw
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    FleetRepoError,
    canonical_repository,
    load_fleet_repos,
    pull_request_repository,
    repository_slugs,
    resolve_active_fleet_repo,
    resolve_fleet_repo,
    resolve_fleet_repo_by_slug,
    resolve_payload_fleet_repo,
    same_repository,
)
from lu_machinery.publish.github import Request, request_run
from lu_machinery.review.target_resolution import repository_target_error

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"
_MODULE = f"{_PACKAGE}.{Path(__file__).stem}"

DEFAULT_TIMEOUT = 30
LIVE_PR_FETCH_TIMEOUT = 30


class MergeCloseoutError(RuntimeError):
    """Raised when the PR's MERGED state cannot be proven via GitHub."""


@dataclass(frozen=True)
class PullRequestInfo:
    number: int
    state: str
    head_ref_name: str | None
    head_sha: str | None
    repository: str | None = None


@dataclass(frozen=True)
class BranchStatus:
    branch: str
    remote_gone: bool
    local_gone: bool
    remote_error: str | None = None
    local_error: str | None = None


@dataclass(frozen=True)
class CloseoutResult:
    pr: PullRequestInfo
    apply: bool
    matched_worktrees: list[str]
    branch_status: BranchStatus | None
    ok: bool
    errors: list[str] = field(default_factory=list)
    lifecycle_observations: list[dict[str, Any]] = field(default_factory=list)
    criterion_receipts: list[dict[str, Any]] = field(default_factory=list)


def _run_gh(
    args: list[str],
    *,
    cwd: Path,
    timeout: int = DEFAULT_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    return github_client.run(
        args,
        cwd=cwd,
        fresh=True,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=rw.sanitized_git_env(),
    )


def fetch_pr_info(repo_root: Path, pr_number: int, *, repo: str | None = None) -> PullRequestInfo:
    """Read PR state from GitHub, preferring REST's core quota."""
    if repo is None and (origin := rw._github_owner_repo(repo_root)) is not None:
        repo = "/".join(origin)
    try:
        if repo is not None and len(repository_slugs(repo)) > 1:
            repo = resolve_payload_fleet_repo(repo).active_github
    except FleetRepoError as exc:
        raise MergeCloseoutError(str(exc)) from exc
    info, rest_error = _fetch_pr_info_rest(repo_root, pr_number, repo=repo)
    if info is not None:
        return info

    info, graphql_error = _fetch_pr_info_graphql(repo_root, pr_number, repo=repo)
    if info is not None:
        return info
    raise MergeCloseoutError(f"{rest_error}; {graphql_error}")


def _fetch_pr_info_rest(
    repo_root: Path, pr_number: int, *, repo: str | None
) -> tuple[PullRequestInfo | None, str]:
    if repo is None:
        slug = rw._github_owner_repo(repo_root)
        if slug is None:
            return None, "REST PR lookup failed: origin owner/repo could not be determined"
        owner, repo_name = slug
    else:
        parts = repo.split("/")
        if len(parts) != 2 or not all(parts):
            return None, f"REST PR lookup failed: invalid --repo value {repo!r}; expected owner/name"
        owner, repo_name = parts

    args = ["gh", "api", "-X", "GET", f"repos/{owner}/{repo_name}/pulls/{pr_number}"]
    try:
        proc = _run_gh(args, cwd=repo_root, timeout=LIVE_PR_FETCH_TIMEOUT)
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        return None, f"REST PR lookup failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return None, f"REST PR lookup failed: {detail or f'exit {proc.returncode}'}"
    try:
        payload = json_depth.loads(proc.stdout or "null", max_depth=512)
    except json.JSONDecodeError as exc:
        return None, f"REST PR lookup returned invalid JSON: {exc}"

    if not isinstance(payload, dict):
        return None, "REST PR lookup returned a non-object payload"
    if "merged_at" not in payload:
        return None, "REST PR payload is missing merged_at"
    number = payload.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number != pr_number:
        return None, "REST PR payload has an unusable PR number"
    merged_at = payload.get("merged_at")
    if merged_at is not None:
        if not isinstance(merged_at, str) or not merged_at:
            return None, "REST PR payload has an unusable merged_at value"
        state = "MERGED"
    else:
        raw_state = payload.get("state")
        if not isinstance(raw_state, str) or raw_state.lower() not in {"open", "closed"}:
            return None, "REST PR payload has an unusable state"
        state = raw_state.upper()

    head = payload.get("head")
    if not isinstance(head, dict):
        return None, "REST PR payload has an unusable head"
    head_ref = head.get("ref")
    head_sha = head.get("sha")
    if not isinstance(head_ref, str) or not head_ref or not isinstance(head_sha, str) or not head_sha:
        return None, "REST PR payload has unusable head ref or sha"
    try:
        expected = canonical_repository(f"{owner}/{repo_name}")
        repository = pull_request_repository(payload, scoped_repository=expected)
    except (TypeError, ValueError) as exc:
        return None, str(exc)
    if repository != expected:
        return None, "REST PR payload repository does not match requested repository"
    return PullRequestInfo(pr_number, state, head_ref, head_sha, repository), ""


def _fetch_pr_info_graphql(
    repo_root: Path, pr_number: int, *, repo: str | None
) -> tuple[PullRequestInfo | None, str]:
    try:
        repository = canonical_repository(repo) if repo else rw._pr_repository(repo_root)
    except (TypeError, ValueError) as exc:
        return None, str(exc)
    args = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "number,state,headRefName,headRefOid,url",
    ]
    if target := repo or repository:
        args += ["--repo", target]
    try:
        proc = _run_gh(args, cwd=repo_root)
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        return None, f"gh pr view {pr_number} failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return None, f"gh pr view {pr_number} failed: {detail or f'exit {proc.returncode}'}"
    try:
        payload = json_depth.loads(proc.stdout or "{}", max_depth=512)
    except json.JSONDecodeError as exc:
        return None, f"gh pr view {pr_number} returned invalid JSON: {exc}"
    if not isinstance(payload, dict):
        return None, f"gh pr view {pr_number} returned a non-object payload"

    try:
        actual = pull_request_repository(payload, scoped_repository=repository)
    except (TypeError, ValueError) as exc:
        return None, str(exc)
    if actual != repository or payload.get("number") != pr_number:
        return None, "gh pr view payload repository or number does not match requested PR"
    state = str(payload.get("state") or "").upper()
    head_ref = payload.get("headRefName")
    head_sha = payload.get("headRefOid")
    return (
        PullRequestInfo(
            number=pr_number,
            state=state,
            head_ref_name=str(head_ref) if head_ref else None,
            head_sha=str(head_sha) if head_sha else None,
            repository=actual,
        ),
        "",
    )


def _head_is_ancestor_of_pr(repo_root: Path, head: str, pr_sha: str) -> tuple[bool, str | None]:
    """Return whether ``head`` is on the PR, failing closed on Git errors."""
    if head == pr_sha:
        return True, None
    on_pr = rw._run(
        ["git", "merge-base", "--is-ancestor", head, pr_sha],
        cwd=repo_root,
    )
    if on_pr.returncode == 0:
        return True, None
    if on_pr.returncode == 1:
        return False, None
    return False, f"cannot verify local ancestry: {(on_pr.stderr or '').strip() or 'git merge-base failed'}"


def _head_belongs_only_to_pr(repo_root: Path, head: str, pr_sha: str, *, strict: bool = False) -> bool:
    """True when ``head`` is on the PR and not already on ``origin/main``.

    A detached review of an earlier PR commit is not the merged tip and is
    not the PR branch, so branch-name and exact-SHA matching both miss it.
    Commits already on main are excluded: every older main checkout is an
    ancestor of a PR that branched from main. ``strict`` raises when either
    ancestry cannot be read, instead of treating it as "not on the PR".
    """
    on_pr, error = _head_is_ancestor_of_pr(repo_root, head, pr_sha)
    if error is not None:
        if strict:
            raise MergeCloseoutError(error)
        return False
    if not on_pr:
        return False
    on_main = rw._run(
        ["git", "merge-base", "--is-ancestor", head, "origin/main"],
        cwd=repo_root,
    )
    # 1 means "not an ancestor". Any other nonzero exit is an unreadable ref.
    if strict and on_main.returncode not in (0, 1):
        raise MergeCloseoutError("cannot verify origin/main ancestry of a worktree head")
    return on_main.returncode == 1


def _fetch_live_pr_head(repo_root: Path, pr_number: int) -> tuple[str | None, str | None]:
    """Fetch GitHub's current PR head and return its commit SHA.

    The explicit source ref avoids relying on stale local or remote-tracking
    refs. A failed fetch (including a typed safe-Git refusal) or unreadable
    fetched commit is never deletion proof; its reason is returned to closeout.
    """
    ref = f"refs/pull/{pr_number}/head"
    repo_root = rw.primary_checkout_root(repo_root)
    try:
        fetch = rw._run(
            ["git", "fetch", "--no-tags", "origin", ref],
            cwd=repo_root,
            timeout=LIVE_PR_FETCH_TIMEOUT,
            env_overrides={"GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        return None, f"cannot fetch live PR head {ref}: timed out after {LIVE_PR_FETCH_TIMEOUT} seconds"
    if fetch.returncode != 0:
        detail = (fetch.stderr or fetch.stdout or "git fetch failed").strip()
        return None, f"cannot fetch live PR head {ref}: {detail}"
    resolved = rw._run(["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"], cwd=repo_root)
    if resolved.returncode != 0:
        detail = (resolved.stderr or resolved.stdout or "git rev-parse failed").strip()
        return None, f"cannot verify fetched PR head {ref}: {detail}"
    sha = (resolved.stdout or "").strip()
    if not sha:
        return None, f"cannot verify fetched PR head {ref}: empty commit SHA"
    return sha, None


def find_matching_worktrees(
    repo_root: Path, pr: PullRequestInfo, *, strict: bool = False,
) -> list[rw.WorktreeInfo]:
    """Worktrees under ``.worktrees/`` that belong to this merged PR.

    A match is the PR branch, the exact merged head, or a detached checkout
    of an earlier commit that exists only on that PR. ``strict`` raises
    :class:`MergeCloseoutError` when a worktree's ancestry cannot be read.
    """
    if pr.repository is not None and pr.repository != rw._pr_repository(repo_root):
        raise MergeCloseoutError("PR repository does not match cleanup repository")
    primary = rw.primary_checkout_root(repo_root)
    matches: list[rw.WorktreeInfo] = []
    for info in rw.list_git_worktrees(repo_root):
        resolved = info.path.resolve()
        if resolved in (repo_root.resolve(), primary.resolve()):
            continue
        if not rw.is_under_worktrees(repo_root, resolved):
            continue
        branch_match = pr.head_ref_name is not None and info.branch == pr.head_ref_name
        sha_match = pr.head_sha is not None and info.head == pr.head_sha
        earlier_pr_commit = (
            pr.head_sha is not None
            and info.head is not None
            and not sha_match
            and _head_belongs_only_to_pr(repo_root, info.head, pr.head_sha, strict=strict)
        )
        if branch_match or sha_match or earlier_pr_commit:
            matches.append(info)
    return matches


def _guard_branch_not_open(repo_root: Path, branch: str) -> str | None:
    """Return an error message when it is unsafe to delete ``branch``.

    Reuses the P0 reaper's ``gh pr list`` guard (``rw._query_pr_states``):
    a branch with a currently OPEN PR -- even one opened after the merged PR
    this closeout targets -- must never be deleted, and a failed guard query
    must fail closed rather than be read as "no open PR".
    """
    prs, pr_error = rw._query_pr_states(repo_root, branch)
    if pr_error is not None:
        return f"PR guard unavailable; refusing to delete: {pr_error}"
    for pr_state in prs:
        if pr_state.state == "OPEN":
            return f"branch has an open PR (#{pr_state.number}); refusing to delete"
    return None


def _local_branch_head(repo_root: Path, branch: str) -> tuple[str | None, str | None]:
    """Return ``(sha, error)`` for a local branch ref.

    ``--quiet`` suppresses git's error message only when the ref genuinely
    does not exist, so a nonzero exit with no stderr means "absent" and a
    nonzero exit with stderr means the lookup itself failed -- the latter
    must never be read as "branch is gone".
    """
    proc = rw._run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo_root,
    )
    if proc.returncode == 0:
        return (proc.stdout or "").strip(), None
    stderr = (proc.stderr or "").strip()
    return (None, stderr) if stderr else (None, None)


def verify_branch_gone(
    repo_root: Path,
    pr: PullRequestInfo,
    *,
    apply: bool,
) -> BranchStatus | None:
    """Prove the merged PR's remote and local branch are gone.

    Only ever deletes a branch whose live head exactly matches the merged PR
    head -- the same exact-head proof the P0 reaper requires -- and only
    when the reaper's open-PR guard clears it. A failed lookup
    (unreachable origin, failed gh call) is never read as "branch is gone";
    it leaves the branch alone and is reported as an error.
    """
    if pr.repository is not None and pr.repository != rw._pr_repository(repo_root):
        raise MergeCloseoutError("PR repository does not match cleanup repository")
    branch = pr.head_ref_name
    if not branch:
        return None
    expected_head = pr.head_sha

    guard_error: str | None = None
    if apply:
        guard_error = _guard_branch_not_open(repo_root, branch)

    remote_error: str | None = None
    live_remote, live_remote_error = swc._live_origin_head(repo_root, branch)
    if live_remote_error is not None:
        remote_error = f"cannot verify origin HEAD: {live_remote_error}"
    elif apply and live_remote is not None:
        if expected_head is not None and live_remote == expected_head:
            remote_error = guard_error or swc._delete_origin_branch(
                repo_root, branch=branch, expected_head=expected_head
            )
        else:
            remote_error = "origin head does not match merged PR head; refusing to delete"
    remote_after, remote_after_error = swc._live_origin_head(repo_root, branch)
    if remote_after_error is not None:
        remote_gone = False
        remote_error = remote_error or f"cannot verify origin HEAD: {remote_after_error}"
    else:
        remote_gone = remote_after is None

    local_error: str | None = None
    local_head, local_lookup_error = _local_branch_head(repo_root, branch)
    if local_lookup_error is not None:
        local_error = f"cannot verify local branch: {local_lookup_error}"
    elif apply and local_head is not None:
        if expected_head is not None and local_head == expected_head:
            local_error = guard_error or rw._prune_branch(
                repo_root, branch, force=True, expected_head=local_head
            )
        else:
            live_pr_head, fetch_error = _fetch_live_pr_head(repo_root, pr.number)
            if fetch_error is not None:
                local_error = fetch_error
            elif live_pr_head is not None:
                on_pr, ancestry_error = _head_is_ancestor_of_pr(repo_root, local_head, live_pr_head)
                if ancestry_error is not None:
                    local_error = ancestry_error
                elif on_pr:
                    local_error = guard_error or rw._prune_branch(
                        repo_root, branch, force=True, expected_head=local_head
                    )
                else:
                    local_error = "local head does not match merged PR head; refusing to delete"
            else:
                local_error = "local head does not match merged PR head; refusing to delete"
    local_after, local_after_error = _local_branch_head(repo_root, branch)
    if local_after_error is not None:
        local_gone = False
        local_error = local_error or f"cannot verify local branch: {local_after_error}"
    else:
        local_gone = local_after is None

    return BranchStatus(
        branch=branch,
        remote_gone=remote_gone,
        local_gone=local_gone,
        remote_error=remote_error,
        local_error=local_error,
    )


def observe_cleanup(repo_root: Path, pr: PullRequestInfo) -> dict[str, bool]:
    """Live cleanup facts for a merged PR, from the checks this command runs.

    Read-only: it runs ``find_matching_worktrees`` (strict) and the dry-run
    ``verify_branch_gone``. A fact that cannot be read is reported as present,
    so an unreadable cleanup never reads as a clean one.
    """
    primary = rw.primary_checkout_root(repo_root)
    present = {"worktree_present": True, "local_branch_present": True, "remote_branch_present": True}
    failures = (MergeCloseoutError, RuntimeError, OSError, subprocess.SubprocessError)
    if not pr.head_ref_name:
        return present
    with contextlib.suppress(*failures):
        present["worktree_present"] = bool(find_matching_worktrees(primary, pr, strict=True))
    try:
        status = verify_branch_gone(primary, pr, apply=False)
    except failures:
        status = None
    if status is not None:
        present["local_branch_present"] = not (status.local_gone and status.local_error is None)
        present["remote_branch_present"] = not (status.remote_gone and status.remote_error is None)
    return present


def _closeout_api(repo_root: Path, request: Request) -> Any:
    """Use named, fresh read operations; unreadable execution is not proof."""
    try:
        proc = request_run(
            request, runner=partial(github_client.run, fresh=True),
            cwd=repo_root, capture_output=True, text=True, check=False, timeout=DEFAULT_TIMEOUT,
        )
        value = json_depth.loads(proc.stdout, max_depth=512) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        raise MergeCloseoutError("CLOSEOUT_EXECUTION_UNREADABLE") from exc
    expected = list if request.fields.get("slurp") else dict
    if not isinstance(value, expected):
        raise MergeCloseoutError("CLOSEOUT_EXECUTION_UNREADABLE")
    return value


def _closeout_pages(repo_root: Path, request: Request, key: str) -> list[dict[str, Any]]:
    """Require complete counted collections from the named paginated reads."""
    pages = _closeout_api(repo_root, request)
    if not isinstance(pages, list) or not pages:
        raise MergeCloseoutError("CLOSEOUT_EXECUTION_INCOMPLETE")
    rows: list[dict[str, Any]] = []
    total = pages[0].get("total_count") if isinstance(pages[0], dict) else None
    for page in pages:
        if (not isinstance(page, dict) or type(total) is not int or total < 0
                or page.get("total_count") != total or not isinstance(page.get(key), list)
                or not all(isinstance(item, dict) for item in page[key])):
            raise MergeCloseoutError("CLOSEOUT_EXECUTION_INCOMPLETE")
        rows.extend(page[key])
    ids = [row.get("id") for row in rows]
    if len(rows) != total or any(type(value) is not int or value < 1 for value in ids) or len(set(ids)) != len(ids):
        raise MergeCloseoutError("CLOSEOUT_EXECUTION_INCOMPLETE")
    return rows


def collect_merged_run_evidence(
    repo_root: Path, ledger: dict[str, Any], observation: dict[str, Any], *, now: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Freshly validate one bound ledger against its actual merged execution."""
    repository = ledger["identity"]["repository"]
    pr_number = ledger["pr"]["number"]
    if len(repository_slugs(repository)) > 1:
        repository = resolve_payload_fleet_repo(repository).active_github
    pull = _closeout_api(repo_root, Request("read-pull", repo=repository, number=pr_number))
    if not isinstance(pull.get("head"), dict) or pull["head"].get("sha") != observation["github"]["pr"].get("head_sha"):
        raise MergeCloseoutError("CLOSEOUT_PR_HEAD_MOVED")
    merge_sha = pull.get("merge_commit_sha")
    if not isinstance(merge_sha, str) or not merge_sha:
        raise MergeCloseoutError("CLOSEOUT_MERGE_SHA_MISSING")
    base = pull.get("base")
    branch = base.get("ref") if isinstance(base, dict) else None
    if not branch or not isinstance(branch, str) or merge_sha != observation["github"]["pr"].get("merge_sha"):
        raise MergeCloseoutError("CLOSEOUT_MERGED_PR_MISMATCH")
    # A complete merge-group candidate is affirmative queue proof. Once a
    # candidate exists, any failure must stop here, even on a now-direct branch.
    listing = _closeout_pages(
        repo_root, Request("read-runs", repo=repository, start=pull.get("created_at"), end=pull.get("merged_at"),
                           sha=merge_sha, paginate=True, slurp=True), "workflow_runs",
    )
    queued = bool(listing)
    enabled = None
    workflows, producers, conditional = lifecycle_observation.closeout_workflows(ledger["identity"]["repository"], queued)
    sha = merge_sha
    if not queued:
        # No group is not proof of a direct merge. Require full head identity
        # before asking GitHub about the base branch's queue setting.
        ref, source = pull["head"].get("ref"), pull["head"].get("repo")
        if not _github_name(ref) or not isinstance(source, dict) or not _github_name(source.get("full_name")):
            raise MergeCloseoutError("CLOSEOUT_MERGE_RUN_MISSING")
        status = _closeout_api(repo_root, Request("read-queue-status", repo=repository, number=pr_number, branch=branch))
        try:
            mode = status["data"]["repository"]["pullRequest"]
            enabled = mode["isMergeQueueEnabled"]
        except (KeyError, TypeError) as exc:
            raise MergeCloseoutError("CLOSEOUT_QUEUE_MODE_UNKNOWN") from exc
        if status.get("errors") or type(enabled) is not bool:
            raise MergeCloseoutError("CLOSEOUT_QUEUE_MODE_UNKNOWN")
        if enabled:
            raise MergeCloseoutError("CLOSEOUT_MERGE_RUN_MISSING")
        sha = pull["head"]["sha"]
        if (mode.get("number") != pr_number or mode.get("baseRefName") != branch
                or mode.get("state") != "MERGED" or mode.get("merged") is not True
                or mode.get("headRefOid") != sha or mode.get("headRefName") != ref
                or ref != observation["github"]["pr"].get("head_branch")):
            raise MergeCloseoutError("CLOSEOUT_MERGED_PR_MISMATCH")
        # GitHub can empty pull_requests on merge. Compare both lifetimes
        # at the same precision and in the same timezone as the history rows.
        from lu_machinery.telemetry import emit  # lazy-ok: keep telemetry off the import path

        since, until = emit.github_ts(pull.get("created_at")), emit.github_ts(pull.get("merged_at"))
        if (not since or not until
                or not _branch_is_this_prs(repo_root, repository, pr_number, source["full_name"], ref, since, until)):
            raise MergeCloseoutError("CLOSEOUT_PR_BRANCH_UNPROVEN")
        listing = _closeout_pages(
            repo_root, Request("read-head-runs", repo=repository, sha=sha, paginate=True, slurp=True), "workflow_runs",
        )
    runs, jobs = [], []
    for path, event in workflows.items():
        candidates = [row for row in listing if row.get("path") == path and row.get("head_sha") == sha
                      and row.get("event") == event]
        if not candidates:
            if path == conditional:
                # The verifier still requires affirmative Git proof of non-applicability.
                continue
            if queued:
                raise MergeCloseoutError("CLOSEOUT_MERGE_RUN_MISSING")
            raise MergeCloseoutError(f"CLOSEOUT_MERGE_RUN_MISSING: {event} {path}")
        # Never fall back to an older green execution when the latest is red.
        latest = max(candidates, key=lambda row: row["id"])
        run_id, attempt = latest["id"], latest.get("run_attempt")
        if not _github_id(attempt):
            raise MergeCloseoutError("CLOSEOUT_RUN_ID_INVALID")
        run = _closeout_api(repo_root, Request("read-run", repo=repository, number=run_id))
        if (run.get("id") != run_id or run.get("run_attempt") != attempt
                or (not queued and (not _github_id(latest.get("workflow_id"))
                                    or run.get("workflow_id") != latest["workflow_id"]))):
            raise MergeCloseoutError("CLOSEOUT_RUN_ATTEMPT_MOVED")
        runs.append(run)
        jobs.extend(_closeout_pages(
            repo_root, Request("read-jobs", repo=repository, number=run_id, paginate=True, slurp=True), "jobs",
        ))
    check_runs = None
    if producers:
        # A gh PR rollup may omit both app and workflow IDs. Bind through
        # the check suite on the exact head, never through a display name.
        check_runs = []
        for row in _closeout_pages(
            repo_root, Request("read-checks", repo=repository, sha=sha, paginate=True, slurp=True), "check_runs",
        ):
            if row.get("name") not in producers and row.get("name") not in ledger["required_checks"]:
                continue
            app, suite = row.get("app"), row.get("check_suite")
            if not isinstance(app, dict) or not isinstance(suite, dict):
                raise MergeCloseoutError("CLOSEOUT_PR_CHECK_MISMATCH")
            check_runs.append({
                **{key: row.get(key) for key in ("id", "name", "head_sha", "details_url", "status", "conclusion")},
                "app_id": app.get("id"), "app_slug": app.get("slug"), "suite_id": suite.get("id"),
            })
    with lifecycle_observation.repository_context(repo_root):
        return lifecycle_observation.merged_run_evidence(
            ledger, observation, pull=pull, run=runs[0] if queued else None, pr_runs=None if queued else runs,
            queue_enabled=enabled, check_runs=check_runs,
            jobs=jobs, now=now, record_delivery_evidence=True,
        )


def collect_criterion_receipts(
    repo_root: Path, pr: PullRequestInfo, *, repo: str | None, apply: bool = True,
) -> list[dict[str, Any]]:
    """Report fresh proof for bound ledgers and persist it only on apply.

    This supplies evidence to the existing explicit issue-close workflow. It
    performs no remote mutation and leaves the cleanup CLI's exit contract intact.
    """
    from datetime import UTC, datetime

    from lu_machinery.orchestration import task_closeout
    from lu_machinery.orchestration import task_lifecycle as tl

    primary = tl.canonical_state_root(repo_root)
    slug = canonical_repository(repo) if repo else rw._pr_repository(repo_root)
    if not slug:
        return [{"closure_ready": False, "error": "CLOSEOUT_REPOSITORY_UNKNOWN"}]
    # The namespace hashes the immutable identity's spelling. Prior ledgers stay where they were written.
    namespaces = {
        hashlib.sha256(name.encode()).hexdigest()[:16]
        for name in {slug, *repository_slugs(slug)}
        if same_repository(name, slug)
    }
    state = primary / ".agent/task-lifecycle"
    reports = []
    for path in sorted(path for namespace in namespaces for path in (state / namespace).glob("issue-*.json")):
        if not re.fullmatch(r"issue-[0-9]+\.json", path.name):
            continue
        try:
            lock = tl.lifecycle_lock(path) if apply else contextlib.nullcontext()
            with lifecycle_observation.repository_context(repo_root), lock:
                ledger = tl.load_lifecycle(path)
                if ledger["pr"]["number"] != pr.number:
                    continue
                if canonical_repository(ledger["identity"]["repository"]) != slug:
                    raise MergeCloseoutError("CLOSEOUT_REPOSITORY_MISMATCH")
                now = datetime.now(UTC).isoformat()
                prior = tl._latest_premerge_local(ledger)
                worktree = prior.get("worktree") if prior else None
                if worktree and not Path(worktree).is_absolute():
                    worktree = str(primary / worktree)
                observation = task_closeout.GhGitHubAdapter(repo_root).observe(ledger, now=now, worktree=worktree)
                if observation["github"]["pr"].get("head_sha") != pr.head_sha:
                    raise MergeCloseoutError("CLOSEOUT_PR_HEAD_MOVED")
                updated, report = collect_merged_run_evidence(repo_root, ledger, observation, now=now)
                entry = dict(report)
                if apply:
                    updated, receipt, _ = tl.reconcile(updated, observation, now=now)
                    tl.write_lifecycle(path, updated)
                    entry["receipt_id"] = receipt["id"]
                if action := report.get("next_mutation"):
                    command = shlex.join([
                        sys.executable, "-m", task_closeout.__name__, "--repo-root", str(repo_root),
                        "mutate", action, "--state-file", str(path), "--authorize", "--actor",
                    ])
                    entry["next_command"] = command + ' "${CLOSEOUT_ACTOR:?Set CLOSEOUT_ACTOR to your identity}"'
                reports.append(entry)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            reports.append({"closure_ready": False, "error": str(exc)})
    return reports


def run_merge_closeout(
    repo_root: Path,
    pr_number: int,
    *,
    repo: str | None = None,
    apply: bool = False,
    no_lifecycle_observation: str | None = None,
) -> CloseoutResult:
    pr = fetch_pr_info(repo_root, pr_number, repo=repo)
    if pr.repository is not None and pr.repository != rw._pr_repository(repo_root):
        raise MergeCloseoutError("PR repository does not match cleanup repository")
    if pr.state != "MERGED":
        raise MergeCloseoutError(f"PR #{pr_number} is not MERGED (state={pr.state or 'UNKNOWN'})")

    matches = find_matching_worktrees(repo_root, pr)
    observations = []
    if apply:
        try:
            for info in matches:
                observations.extend(lifecycle_observation.before_reap(
                    repo_root, info.path, no_lifecycle_observation=no_lifecycle_observation,
                ))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            return CloseoutResult(
                pr=pr, apply=apply, matched_worktrees=[str(info.path) for info in matches],
                branch_status=None, ok=False,
                errors=[f"lifecycle observation refused: {exc}"], lifecycle_observations=observations,
            )
    errors: list[str] = []

    # The dispatcher removes a task's worktree when the task settles and keeps
    # it only for a reason (dirty, unpublished, live process ...). A kept
    # worktree blocks a clean closeout; this command never removes it. The dry
    # run reports it too: apply would refuse on it, so a dry run may not hide it.
    worktree_residuals: list[str] = []
    if matches:
        still_present = {str(info.path) for info in rw.list_git_worktrees(repo_root)}
        for info in matches:
            path_str = str(info.path)
            if path_str in still_present:
                worktree_residuals.append(path_str)
                errors.append(f"{path_str}: worktree still registered (merge_closeout does not remove worktrees)")

    branch_status = verify_branch_gone(repo_root, pr, apply=apply)
    if branch_status is not None:
        if branch_status.remote_error:
            errors.append(f"remote branch {branch_status.branch}: {branch_status.remote_error}")
        if branch_status.local_error:
            errors.append(f"local branch {branch_status.branch}: {branch_status.local_error}")

    # A dry run deletes no branch, so only apply counts a surviving branch as residual.
    residual = bool(worktree_residuals) or (
        apply and branch_status is not None and not (branch_status.remote_gone and branch_status.local_gone)
    )

    criterion_receipts = collect_criterion_receipts(repo_root, pr, repo=repo, apply=apply)
    return CloseoutResult(
        pr=pr,
        apply=apply,
        matched_worktrees=[str(info.path) for info in matches],
        branch_status=branch_status,
        ok=not errors and not residual,
        errors=errors,
        lifecycle_observations=observations,
        criterion_receipts=criterion_receipts,
    )


# --- Landing telemetry (#1752) ------------------------------------------------------------------------------------
#
# Merged closeout runs once for every merged PR, so it reads the PR's history once: GitHub's issue timeline (queue
# add/remove edges and the merge) and the PR CI workflow's run attempts on the PR branch (every head, including heads
# superseded before any keeper sweep saw them). One ``pr.landed`` event per PR, written once. Telemetry never
# changes the closeout result: every failure is logged and the read state says what is unknown.

_CI_GATE = "CI Gate"
_MAX_CI_ATTEMPTS = 200  # not-a-parameter: bounds the GitHub reads of one landing


def _gh_json(repo_root: Path, path: str, *, paginate: bool = False) -> Any:
    args = ["gh", "api", "-X", "GET", *(("--paginate", "--slurp") if paginate else ()), path]
    proc = _run_gh(args, cwd=repo_root, timeout=LIVE_PR_FETCH_TIMEOUT)
    if proc.returncode != 0:
        raise MergeCloseoutError(f"GitHub read failed: exit {proc.returncode}")
    return json_depth.loads(proc.stdout or "null", max_depth=64)


def _pages(pages: Any, member: str | None = None) -> list[Any] | None:
    """The items of a ``--slurp`` read (a list of pages), or None unless the read is provably complete.

    Without ``member`` every page is a bare list. With ``member`` (a counted listing such as ``workflow_runs``)
    every page is an object whose ``member`` is a list and whose ``total_count`` is the same integer, equal to the
    number of items read: a partial, capped or malformed listing is unknown, never a shorter set."""
    if not isinstance(pages, list) or not pages:
        return None
    items: list[Any] = []
    counts = set()
    for page in pages:
        if member is None:
            rows = page
        elif isinstance(page, dict) and type(page.get("total_count")) is int:
            rows = page.get(member)
            counts.add(page["total_count"])
        else:
            return None
        if not isinstance(rows, list):
            return None
        items.extend(rows)
    if member is not None and counts != {len(items)}:
        return None
    return items


def _github_id(value: Any) -> bool:
    """A GitHub numeric id: a positive int (a bool is not one, though ``True == 1``)."""
    return type(value) is int and value > 0


def _github_name(value: Any) -> TypeGuard[str]:
    """A GitHub name (repository, branch, event): non-empty printable ASCII without whitespace. Anything else is
    malformed, never a different name: blank or whitespace-only values and non-ASCII spellings that casefold onto
    an ASCII name (U+212A KELVIN SIGN) cannot prove a run foreign or ours."""
    return (isinstance(value, str) and bool(value) and value.isascii() and value.isprintable()
            and not any(char.isspace() for char in value))


def _branch_is_this_prs(repo_root: Path, slug: str, number: int, head_repo: str, head_ref: str, since: str,
                        until: str) -> bool:
    """True only when GitHub lists this PR, and no other PR, from ``head_repo:head_ref`` open at any time in
    ``[since, until]``. A run's ``pull_requests`` is emptied once its PR merges, so this is the only positive proof
    at closeout that a branch run is this PR's; a malformed listing proves nothing."""
    from lu_machinery.telemetry import emit  # lazy-ok: telemetry stays off the closeout import path

    owner = head_repo.split("/", 1)[0]
    pulls = _pages(_gh_json(repo_root, f"repos/{slug}/pulls?state=all&per_page=100"
                                       f"&head={quote(owner, safe='')}:{quote(head_ref, safe='')}", paginate=True))
    if not pulls:
        return False
    seen = False
    for pull in pulls:
        head = pull.get("head") if isinstance(pull, dict) else None
        if (not _github_id(pull.get("number") if isinstance(pull, dict) else None) or not isinstance(head, dict)
                or head.get("label") != f"{owner}:{head_ref}"):
            return False  # malformed, or a row the head filter should have excluded: proves nothing
        if pull["number"] == number:
            seen = True
            continue
        opened = emit.github_ts(pull.get("created_at"))
        closed = emit.github_ts(pull.get("closed_at")) if pull.get("closed_at") is not None else None
        if opened is None or (pull.get("closed_at") is not None and closed is None):
            return False
        if opened <= until and (closed is None or closed >= since):
            return False  # another PR from this branch was open at the same time: its runs are indistinguishable
    return seen


def _attempt_of(run: dict[str, Any], attempt: Any, number: int) -> bool:
    """A rerun-attempt payload is that run's own attempt ``number`` for the same head."""
    return (isinstance(attempt, dict) and _github_id(attempt.get("id")) and attempt["id"] == run.get("id")
            and type(attempt.get("run_attempt")) is int and attempt["run_attempt"] == number
            and attempt.get("head_sha") == run.get("head_sha"))


def _ci_attempts(repo_root: Path, slug: str, number: int, head_sha: str, pull: dict[str, Any]) -> list[Any] | None:
    """Every attempt of the PR CI workflow on this PR, or None when that set cannot be established.

    Membership is positive: the PR's head branch carried no other PR while this one was open
    (``_branch_is_this_prs``), and a run counts only when it ran on that branch from the PR's head repository and
    was created while the PR was open (``created_at`` to ``merged_at``). The workflow is the one whose pull-request
    CI Gate run is for the final head on that branch. Where the final head has no CI Gate check at all, the workflows
    are those the fleet registry names as required for the repository, and one of them must have run on the final
    head. Every listing must be provably complete (``_pages``) and every
    row must match the listing's own filters (head, check name, workflow, event, branch); each CI Gate check row
    must name the run fetched for it (id, head, check suite) and appear once, and the workflow listing must hold
    every CI Gate run of this PR, each once. Ids must be positive ints (``_github_id``) and names well-formed
    (``_github_name``). Every candidate then goes through one three-way classifier (``ours``): the time, branch
    and repository bounds first, then the PR-number check. A missing or blank branch, head repository, event or
    time, a malformed, partial or contradictory listing, run, membership or attempt payload, or a run inside those
    bounds naming another PR is None (unknown), never an empty or partial set. An
    attempt that started after the merge is not part of the PR's CI wait. More than ``_MAX_CI_ATTEMPTS`` are None.
    """
    from lu_machinery.github_check_rollup import actions_run_id  # lazy-ok: telemetry only
    from lu_machinery.telemetry import emit  # lazy-ok: telemetry stays off the closeout import path

    head = pull.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else None
    head_repo = head.get("repo") if isinstance(head, dict) else None
    head_repo_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    since, until = emit.github_ts(pull.get("created_at")), emit.github_ts(pull.get("merged_at"))
    if not (_github_name(head_ref) and _github_name(head_repo_name) and since and until):
        return None
    if not _branch_is_this_prs(repo_root, slug, number, head_repo_name, head_ref, since, until):
        return None

    def ours(run: Any) -> bool | None:
        """One three-way classifier for every candidate run: a malformed run is None (unknown); a run outside this
        PR's event, branch, head repository or lifetime is False (foreign); a run inside those bounds is True
        unless it names another PR, which contradicts ``_branch_is_this_prs`` and is None (unknown)."""
        if not isinstance(run, dict):
            return None
        created, repo, prs = emit.github_ts(run.get("created_at")), run.get("head_repository"), run.get("pull_requests")
        name = repo.get("full_name") if isinstance(repo, dict) else None
        if (created is None or not _github_name(name) or not _github_name(run.get("event"))
                or not _github_name(run.get("head_branch")) or not isinstance(prs, list)
                or any(not isinstance(item, dict) or not _github_id(item.get("number")) for item in prs)):
            return None
        if (run["event"] != "pull_request" or run["head_branch"] != head_ref
                or name.casefold() != head_repo_name.casefold() or not since <= created <= until):
            return False
        return None if any(item["number"] != number for item in prs) else True

    rows = _pages(_gh_json(repo_root, f"repos/{slug}/commits/{head_sha}/check-runs?check_name="
                                      f"{quote(_CI_GATE, safe='')}&filter=all&per_page=100", paginate=True),
                  "check_runs")
    if rows is None:
        return None  # an unreadable, partial or malformed CI Gate listing
    suites: dict[int, set[Any]] = {}
    check_ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
    if not all(_github_id(check_id) for check_id in check_ids) or len(set(check_ids)) != len(check_ids):
        return None  # a repeated or malformed check run: the listing is not a set of distinct checks
    for row in rows:
        # Every row matches the listing's own filters and locates one Actions run; anything else is unknown.
        run_id = actions_run_id(row, slug)
        suite = row.get("check_suite")
        suite_id = suite.get("id") if isinstance(suite, dict) else None
        if run_id is None or row.get("name") != _CI_GATE or row.get("head_sha") != head_sha \
                or not _github_id(suite_id):
            return None
        suites.setdefault(run_id, set()).add(suite_id)
    workflows: set[int | str] = set()
    gate_ids = set()
    for run_id, suite_ids in sorted(suites.items()):
        gate_run = _gh_json(repo_root, f"repos/{slug}/actions/runs/{run_id}")
        if (not isinstance(gate_run, dict) or not _github_id(gate_run.get("id")) or gate_run["id"] != run_id
                or gate_run.get("head_sha") != head_sha or not _github_id(gate_run.get("check_suite_id"))
                or suite_ids != {gate_run["check_suite_id"]} or not _github_id(gate_run.get("workflow_id"))):
            return None  # the fetched run is not the one its check rows name: unknown
        verdict = ours(gate_run)
        if verdict is False:
            continue
        if verdict is None:
            return None
        workflows.add(gate_run["workflow_id"])
        gate_ids.add(run_id)
    if not rows:
        from lu_machinery.review import repair_round  # lazy-ok: telemetry only

        try:
            workflows.update(repair_round.required_workflows(slug))
        except repair_round.RepairRefused:
            return None  # the registry cannot say which workflows count
    elif len(workflows) != 1:
        return None  # no CI Gate run of this PR for the final head, or several workflows claim it
    runs: list[Any] = []
    for workflow in sorted(workflows, key=str):
        name = workflow if isinstance(workflow, int) else workflow.rsplit("/", 1)[-1]
        found = _pages(_gh_json(repo_root, f"repos/{slug}/actions/workflows/{name}/runs?event=pull_request"
                                           f"&branch={quote(head_ref, safe='')}&per_page=100", paginate=True),
                       "workflow_runs")
        if found is None or any(
                not isinstance(run, dict) or not _github_id(run.get("workflow_id"))
                or (run["workflow_id"] != workflow if isinstance(workflow, int)
                    else str(run.get("path")).split("@", 1)[0] != workflow)
                or run.get("event") != "pull_request" or run.get("head_branch") != head_ref for run in found):
            return None  # an unreadable listing, or rows its own filters should have excluded
        runs.extend(found)
    ids = [run.get("id") for run in runs]
    if not all(_github_id(run_id) for run_id in ids) or len(set(ids)) != len(ids) or not gate_ids <= set(ids):
        return None  # duplicate or missing runs
    attempts: list[Any] = []
    for run in runs:
        verdict = ours(run)
        if verdict is None:
            return None
        if not verdict:
            continue
        latest = run.get("run_attempt")
        if type(latest) is not int or latest < 1 or len(attempts) + latest > _MAX_CI_ATTEMPTS:
            return None
        for number_ in range(1, latest + 1):
            attempt = run if number_ == latest else _gh_json(
                repo_root, f"repos/{slug}/actions/runs/{run.get('id')}/attempts/{number_}")
            if not _attempt_of(run, attempt, number_):
                return None
            started = emit.github_ts(attempt.get("run_started_at"))
            if started is None:
                return None
            if started <= until:
                attempts.append(attempt)
    if not rows and not any(attempt.get("head_sha") == head_sha for attempt in attempts):
        return None  # no required workflow ran on the final head: nothing shows that these are its checks
    return attempts


def emit_landing(repo_root: Path, pr: PullRequestInfo, *, batch_state: Path | None = None) -> str:
    """Write the merged PR's ``pr.landed`` event once (``emit.LANDING_KEY``); never raises."""
    try:
        from lu_machinery.telemetry import emit, reader  # lazy-ok: telemetry stays off the closeout import path

        slug = pr.repository or rw._pr_repository(repo_root)
        key, visibility = emit.fleet_repo_of(slug)
        if key is None or slug is None or not pr.head_sha:
            return "unregistered"
        state = emit.default_batch_state() if batch_state is None else batch_state
        probe = emit.event_key({"repo": key, "pr": pr.number}, emit.LANDING_KEY)
        if probe in reader.event_keys(state, visibility, emit.LANDING_EVENT, emit.LANDING_KEY):
            return "duplicate"  # before any GitHub read
        pull = _gh_json(repo_root, f"repos/{slug}/pulls/{pr.number}")
        if not isinstance(pull, dict) or not pull.get("merged_at"):
            return "not_merged"
        if pull.get("number") != pr.number or not _github_id(pull.get("number")):
            return "pr_mismatch"  # GitHub answered with another PR: nothing about this one is known
        if pull.get("head", {}).get("sha") != pr.head_sha:
            return "head_moved"
        timeline: Any = None
        attempts: Any = None
        with contextlib.suppress(MergeCloseoutError, ValueError, TypeError, AttributeError):
            timeline = _pages(_gh_json(repo_root, f"repos/{slug}/issues/{pr.number}/timeline?per_page=100",
                                       paginate=True))
        with contextlib.suppress(MergeCloseoutError, ValueError, TypeError, AttributeError):
            attempts = _ci_attempts(repo_root, slug, pr.number, pr.head_sha, pull)
        event = emit.pr_landed_event(repo=key, visibility=visibility, pr=pr.number, head_sha=pr.head_sha,
                                     merged_at=str(pull["merged_at"]), timeline=timeline, attempts=attempts)
        result = emit.emit_v2(event, state, unique_key=emit.LANDING_KEY)
    except Exception as exc:  # telemetry never changes the closeout result
        result = f"error: {type(exc).__name__}"
    if result not in {"written", "duplicate"}:
        print(f"telemetry pr.landed for PR {pr.number} not written: {result}", file=sys.stderr)
    return result


def _result_to_dict(result: CloseoutResult) -> dict[str, Any]:
    return {
        "pr": asdict(result.pr),
        "apply": result.apply,
        "matched_worktrees": result.matched_worktrees,
        "branch_status": asdict(result.branch_status) if result.branch_status else None,
        "ok": result.ok,
        "errors": result.errors,
        "lifecycle_observations": result.lifecycle_observations,
        "criterion_receipts": result.criterion_receipts,
    }


def _format_text(result: CloseoutResult) -> str:
    lines = [
        f"PR #{result.pr.number}: {result.pr.state}",
        f"mode: {'apply' if result.apply else 'dry-run'}",
    ]
    if result.matched_worktrees:
        lines.append("matched worktrees:")
        lines.extend(f"  {path}" for path in result.matched_worktrees)
    else:
        lines.append("matched worktrees: none")
    for entry in result.lifecycle_observations:
        lines.append(f"  lifecycle observation: {json.dumps(entry, sort_keys=True)}")
    for entry in result.criterion_receipts:
        lines.append(f"  criterion receipt: {json.dumps(entry, sort_keys=True)}")
    if result.branch_status is not None:
        status = result.branch_status
        lines.append(
            f"branch {status.branch}: remote_gone={status.remote_gone} local_gone={status.local_gone}"
        )
        if status.remote_error:
            lines.append(f"  remote_error: {status.remote_error}")
        if status.local_error:
            lines.append(f"  local_error: {status.local_error}")
    if result.errors:
        lines.append("errors:")
        lines.extend(f"  {error}" for error in result.errors)
    lines.append("OK" if result.ok else "RESIDUAL / ERROR")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge_closeout",
        description=(
            "Prove a PR is MERGED, that no dispatch worktree still holds it, "
            "and that its remote and local branch are gone. "
            "Dry-run by default."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples:
  .venv/bin/python -m {_MODULE} 123 --repo owner/name --json
  .venv/bin/python -m {_MODULE} 123 --repo-root /path/to/checkout --apply
Outputs: Cleanup report and fresh criterion receipts for bound ledgers.
         Apply persists verified CI and cleanup evidence and receipts, and deletes branches.
         Issue mutations are explicit.
Exit codes: 0 = clean report; 1 = residual; 2 = PR state unavailable, or no checkout selected.
Related: docs/runbooks/worktree-cleanup.md § Immediate cleanup after merge.
""",
    )
    parser.add_argument("pr_number", type=int, help="Pull request number.")
    parser.add_argument(
        "--repo",
        help=(
            "owner/name. Without --repo-root, this selects the checkout from the fleet catalog "
            "(a catalog key is accepted too). Required unless --repo-root is set."
        ),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Checkout to operate in. When omitted, --repo selects it from the fleet catalog.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete the merged PR's residual branches. Default is dry-run.",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    parser.add_argument(
        "--no-lifecycle-observation", metavar="REASON",
        help="Explicitly bypass lifecycle capture with a reason logged in the report (default: capture required).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # An explicit --repo-root is the checkout, unchanged. Otherwise --repo selects
    # it with resolve_fleet_repo(..., primary_root=state_root()). The working
    # directory is not a root.
    try:
        if args.repo_root is not None:
            repo_root = args.repo_root.resolve()
            repo_arg = args.repo
        else:
            selected: FleetRepo | None = None
            try:
                catalog = load_fleet_repos()
                supplied = args.repo.strip() if isinstance(args.repo, str) else ""
                try:
                    selected = resolve_fleet_repo_by_slug(supplied, repos=catalog)
                except FleetRepoError:
                    known = ", ".join(sorted(slug for item in catalog.values() for slug in item.slugs))
                    raise FleetRepoError(
                        f"unknown --repo {supplied!r}; allowlisted: {known}. "
                        "Pass --repo owner/name or --repo-root; "
                        "a checkout is not taken from the working directory."
                    ) from None
                _, repo_root = resolve_fleet_repo(selected.key, primary_root=state_root(), repos=catalog)
                repo_arg = resolve_active_fleet_repo(selected.key, repos=catalog).active_github
            except (FleetRepoError, MachineryConfigError) as exc:
                # A missing private checkout is refused without naming its path.
                key = selected.key if selected is not None else None
                raise MergeCloseoutError(str(repository_target_error(key, exc))) from exc
        result = run_merge_closeout(
            repo_root, args.pr_number, repo=repo_arg, apply=args.apply,
            **({"no_lifecycle_observation": args.no_lifecycle_observation} if args.no_lifecycle_observation is not None else {}),
        )
    except MergeCloseoutError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"merge_closeout: {exc}", file=sys.stderr)
        return 2

    if args.apply:  # the PR is proven MERGED here; the dispatcher's settlement runs this apply for every delivery
        emit_landing(repo_root, result.pr)
    if args.json:
        print(json.dumps(_result_to_dict(result), indent=2))
    else:
        print(_format_text(result))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
