#!/usr/bin/env python3
"""Run fail-closed Git hygiene for an explicit repository set, or every fleet repository checked out here.

The scheduled runner prunes remote refs and stale worktree registrations,
deletes origin and local branches only with
exact merged-PR, a closed PR whose head GitHub still publishes at
``refs/pull/<N>/head``, origin/main-ancestry, or (scratch names only)
another-origin-ref proof re-verified against the live remote with
``git ls-remote``, and writes an immutable
JSON receipt. Pull requests come from one bulk read per repository per run;
whatever its name, a ref whose tip is a MERGED pull request's head is deleted,
and one whose tip is a CLOSED pull request's head only while
``refs/pull/<N>/head`` still holds it and its linked issues are closed or a
later merged pull request supersedes it (never an OPEN head, a protected
branch, or a branch a running task names). Expired agent branches with no pull
request are then archived by ``branch_sweep`` (bundle first, local ref only).
When this run's ``fetch --prune`` fails, every deletion that relies on
remote containment is skipped as ``fetch_failed_no_remote_proof``.
Orphaned ``.worktrees/**`` directories are reported but never deleted. Finished
tasks' worktrees go only through the dispatcher's settlement retry, which this
run invokes with salvage for the control plane whose records the dispatcher
reads; every tree it keeps is listed with its reason (``retained``). Once the
shared GitHub client's admission refuses a read, the run is degraded: no later
GitHub read is sent and pull-request-dependent deletions are deferred.
The separate ``--git-maintenance`` mode runs bounded GC and optional indexing.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from operator import attrgetter
from pathlib import Path
from typing import Any
from uuid import uuid4

_IMPORT_ROOT = str(Path(__file__).resolve().parents[2])
if _IMPORT_ROOT not in sys.path:
    sys.path.insert(0, _IMPORT_ROOT)
from lu_machinery import state_paths
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.repo_root import (
    MachineryConfigError,
    configured_state_root,
    main_checkout_root,
    product_root,
    repos_root,
    state_root,
)
from lu_machinery.common.scratch import resolve_scratch_root
from lu_machinery.common.task_scratch import recover_orphans as recover_task_scratch
from lu_machinery.dispatcher.store import retention_hold_disposition
from lu_machinery.hygiene import branch_sweep, fetch_refspecs, home_session_retention_check
from lu_machinery.maintenance.claude_session_scratch import sweep_sessions
from lu_machinery.orchestration import backup_failure_alert, disk_watermark_alert, worktree_git
from lu_machinery.orchestration.execution_safe_git import GIT
from lu_machinery.orchestration.execution_safe_git import run_git as safe_git
from lu_machinery.orchestration.fleet_repos import (
    FleetRepoError,
    canonical_repository,
    learn_ukrainian_slug,
    load_fleet_repos,
    parse_ascii_positive_int,
    same_repository,
)
from lu_machinery.orchestration.pool_headroom import _read_limit
from lu_machinery.orchestration.task_record_store import (
    TaskIndexRow,
    TaskInventory,
    iter_indexed_task_records,
    task_archive_lock,
)
from lu_machinery.orchestration.tmp_leak_sweep import sweep_tmp_leaks
from lu_machinery.review.isolation import sweep_review_temp_orphans

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"
_PACKAGE_DIR = _PACKAGE.replace(".", "/")

SCHEMA_VERSION = "scheduled-git-hygiene.v3"
DEFAULT_INTERVAL_MINUTES = 240
GC_MEMORY_MAX = 2 * 1024**3
GC_DEADLINE_SECONDS = 600
CGROUP_ROOT = Path("/sys/fs/cgroup")
SELF_CGROUP = Path("/proc/self/cgroup")


def default_public_repo() -> Path:
    """The configured product checkout (``LU_PRODUCT_ROOT``), anchored at its primary checkout.

    Raises :class:`MachineryConfigError` when no product checkout is configured.
    """
    return main_checkout_root(product_root())


def default_private_repo() -> Path:
    """The fleet registry's ``infra-private`` checkout under the configured repositories root.

    Raises :class:`FleetRepoError` for a missing or unsafe registry entry and
    :class:`MachineryConfigError` when no repositories root is configured.
    """
    repo = load_fleet_repos().get("infra-private")
    if repo is None or not re.fullmatch(r"[A-Za-z0-9_-]+", repo.local_name):
        raise FleetRepoError("fleet registry must give infra-private a checkout name")
    return repos_root() / repo.local_name


def fleet_repo_roots() -> tuple[list[Path], list[str]]:
    """Every ``fleet_repos.yaml`` repository checked out on this host, and the keys of those that are not.

    The registry's default (product) entry is the configured product checkout; every other entry is
    ``<repositories root>/<local_name>``. A checkout counts when its ``.git`` exists. Registry order
    is kept, the product first.

    Raises :class:`FleetRepoError` for an unreadable registry or an unsafe ``local_name`` and
    :class:`MachineryConfigError` when the product or repositories root is not configured.
    """
    roots: list[Path] = []
    missing: list[str] = []
    for key, repo in sorted(load_fleet_repos().items(), key=lambda item: not item[1].default):
        if repo.default:
            path = default_public_repo()
        else:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", repo.local_name):
                raise FleetRepoError(f"fleet registry gives {key} an unsafe checkout name")
            path = repos_root() / repo.local_name
        if (path / ".git").exists():
            roots.append(path)
        else:
            missing.append(key)
    return roots, missing


def _unique_roots(roots: list[Path]) -> list[Path]:
    """``roots`` without a second spelling of an already listed checkout, first spelling kept."""
    seen: set[Path] = set()
    unique: list[Path] = []
    for root in roots:
        resolved = root.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(root)
    return unique


def git_backed_state_root(*repo_roots: Path) -> Path | None:
    """The state root when it is a Git checkout apart from ``repo_roots``, else ``None``.

    Such a checkout can have its own branches and worktree registrations to sweep.
    """
    state = state_root()
    if not (state / ".git").exists() or state.resolve() in {root.resolve() for root in repo_roots}:
        return None
    return state


def default_state_dir() -> Path:
    return Path.home() / ".codex" / "worktree-cleanup"


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    if args[:1] == ("push",):
        from lu_machinery.common.git_credentials import SelectorError, verification_credentials
        from lu_machinery.dispatcher import write_boundary

        try:
            urls = write_boundary._git(repo_root, "remote", "get-url", "--push", "--all", "origin").splitlines()
            if len(urls) != 1:
                raise write_boundary.Refused("host deletion requires one origin push URL")
            url = urls[0]
            credentials = [arg for setting in verification_credentials(url) for arg in ("-c", setting)]
            output = write_boundary._git(repo_root, *credentials, "push", "--quiet", "--no-verify", "--porcelain",
                                         args[1], url, args[-1], network=True)
            # CompletedProcess records the shared transport's result; it executes nothing.
            return subprocess.CompletedProcess(args, 0, output, "")  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        except write_boundary.Refused as exc:
            return subprocess.CompletedProcess(args, 1, "", str(exc))  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        except SelectorError as exc:
            # A transferred origin without a trusted host selector gets no credential and no push:
            # a typed refusal (its text names no path), never an exception that ends the sweep.
            return subprocess.CompletedProcess(args, 1, "", f"host deletion refused: {exc}")  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=worktree_git.sanitized_git_env(),
    )


def _fetch_origin(repo_root: Path) -> subprocess.CompletedProcess[str]:
    """``git fetch --prune origin`` with automatic maintenance disabled.

    A fetch whose loose-object count trips ``maintenance.auto`` runs
    ``maintenance run --auto``, which expires every reflog and can run
    ``gc --auto`` before the branch cleanup below has run (#10856). The
    separate bounded GC service stays the only maintenance path.
    """
    args = (*worktree_git.GIT_NO_AUTO_MAINTENANCE, "fetch", "--prune", "origin")
    fetched = _run_git(repo_root, *args)
    old_value = r"error: fetching ref refs/remotes/origin/main failed: incorrect old value provided"
    lock_race = r"error: cannot lock ref 'refs/remotes/origin/main': is at [0-9a-f]+ but expected [0-9a-f]+"
    diagnostics = [
        line.strip()
        for line in (fetched.stderr or "").splitlines()
        if re.search(r"\b(?:error|fatal):", line) or line.lstrip().startswith("!")
    ]
    update_failed = r"!\s+(?:[0-9a-f]+\.{2,3}[0-9a-f]+|\[new branch\])\s+main\s+-> origin/main\s+\(unable to update local ref\)"
    if (
        fetched.returncode
        and any(re.fullmatch(f"(?:{old_value}|{lock_race})", line) for line in diagnostics)
        and all(re.fullmatch(f"(?:{old_value}|{lock_race}|{update_failed})", line) for line in diagnostics)
    ):
        # Fetch again against current refs; never reset a ref or accept the
        # failed attempt as remote-containment proof. The retry may fail too.
        print("Origin/main fetch compare-and-swap race; retrying fetch once", file=sys.stderr)
        return _run_git(repo_root, *args)
    return fetched


def _failure(proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    return detail.splitlines()[-1] if detail else f"exit {proc.returncode}"


class _GitHygieneBusy(RuntimeError):
    pass


class _GitHygieneLock:
    def __init__(self, repo_root: Path) -> None:
        common_git_dir = worktree_git._common_git_dir(repo_root)
        self.path = common_git_dir / "scheduled-git-hygiene.lock"
        self.handle: Any = None

    def __enter__(self) -> None:
        self.handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            raise _GitHygieneBusy(f"another scheduled Git hygiene run holds {self.path}") from exc

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self.handle is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


def _worktree_prune(repo_root: Path, *, apply: bool) -> dict[str, Any]:
    args = ["worktree", "prune", "--expire", "now", "--verbose"]
    if not apply:
        args.insert(2, "--dry-run")
    proc = _run_git(repo_root, *args)
    detail = (proc.stdout or proc.stderr or "").strip()
    return {
        "action": "pruned" if apply else "would_prune",
        "detail": detail or None,
        "ok": proc.returncode == 0,
    }


_PROTECTED_BRANCHES = frozenset({"main", "master"})
# salvage/* holds work settlement pushed instead of discarding it; only the operator deletes it.
_PROTECTED_LOCAL_PREFIXES = ("salvage/",)
_REVIEW_CHECKOUT_RE = re.compile(r"^(?:pr|review)-([0-9]+)(?:-review|-tmp)?$")


def _checked_out_branches(repo_root: Path) -> set[str]:
    return {item.branch for item in worktree_git.list_git_worktrees(repo_root) if item.branch is not None}


def _is_protected_local_branch(branch: str) -> bool:
    if branch in _PROTECTED_BRANCHES:
        return True
    return branch.startswith(_PROTECTED_LOCAL_PREFIXES)


def _review_checkout_pr_number(branch: str) -> int | None:
    """Return the review-checkout PR number, or None when the branch is not one.

    The captured digits are a PR number only when the shared bounded parser
    accepts them. Leading zeros and values longer than 19 digits are refused,
    and the caller then treats the branch as any other non-review name.
    """
    match = _REVIEW_CHECKOUT_RE.fullmatch(branch)
    if match is None:
        return None
    return parse_ascii_positive_int(match.group(1))


def _gone_local_branches(repo_root: Path) -> list[tuple[str, str, str]]:
    proc = _run_git(
        repo_root,
        "for-each-ref",
        "refs/heads",
        "--format=%(refname:short)%09%(objectname)%09%(upstream)",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cannot list local branches: {_failure(proc)}")
    tracking = _run_git(repo_root, "for-each-ref", "refs/remotes/origin", "--format=%(refname)")
    if tracking.returncode or tracking.stderr:
        raise RuntimeError(f"cannot list upstream refs: {_failure(tracking)}")
    present = set(tracking.stdout.splitlines())
    gone: list[tuple[str, str, str]] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        branch, head_sha, upstream = parts
        if _is_protected_local_branch(branch) or not upstream.startswith("refs/remotes/origin/"):
            continue
        if upstream not in present:
            gone.append((branch, head_sha, upstream))
    return gone


def _branch_is_origin_main_ancestor(repo_root: Path, head_sha: str) -> bool:
    proc = _run_git(
        repo_root,
        "merge-base",
        "--is-ancestor",
        head_sha,
        "origin/main",
    )
    return proc.returncode == 0


def _git_proven_origin_reason(repo_root: Path, branch: str, head_sha: str, *, fetch_ok: bool, github: GitHubReads) -> str | None:
    """Skip the screening pull-request read only when Git already proves a delete reason.

    Ancestry is a local merge-base. Scratch containment asks the live remote,
    and only when the tip is not already an ancestor. A scratch tip that is
    not contained is asked again by the screening reason, which has its own
    containment check. That second question is the same live remote lookup,
    not a second GitHub REST read. ``fetch_ok=False`` never takes this path.
    """
    if not fetch_ok:
        return None
    ancestor = github.ancestor(repo_root, head_sha)
    scratch_contained = False
    if not ancestor and _is_agent_scratch_branch(branch):
        scratch_contained = _tip_on_other_origin_ref(repo_root, head_sha, branch)
    return worktree_git.git_proven_ref_outcome(
        kind="origin head",
        fetch_ok=fetch_ok,
        ancestor_of_main=ancestor,
        scratch_contained=scratch_contained,
    )


def _is_agent_scratch_branch(branch: str) -> bool:
    """Names that are a review round, a rescue, or a ``pr-N`` checkout.

    These refs are not the pull request's head branch. ``gh pr list --head``
    never sees them, so without this set the exact-SHA rule kept every one of
    them. The set is the one named in the drive-epic closeout: ``*/review-*``,
    ``rescue/*``, and ``pr-*``. The name only widens which refs are examined.
    It is never proof the tip is safe to delete; a wider prefix list would
    still have to pass the same containment proof.
    """
    if branch.startswith(("rescue/", "pr-")):
        return True
    return branch.split("/")[-1].startswith("review-")


def _live_origin_branch_shas(repo_root: Path, branches: list[str]) -> dict[str, str] | None:
    """Return live ``refs/heads/<name>`` SHAs from one batched ``ls-remote``.

    ``None`` means the lookup itself failed (git error, unreachable origin,
    timeout) and proves nothing. A branch absent from a successful mapping is
    genuinely gone from the remote; its local tracking ref is a stale cache.
    """
    if not branches:
        return {}
    patterns = sorted({f"refs/heads/{branch}" for branch in branches})
    proc = _run_git(repo_root, "ls-remote", "origin", *patterns)
    if proc.returncode != 0:
        return None
    live: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha, ref = parts
        if ref.startswith("refs/heads/"):
            live[ref.removeprefix("refs/heads/")] = sha
    return live


def _tip_on_other_origin_ref(repo_root: Path, head_sha: str, branch: str) -> bool:
    """True when a live origin branch other than ``branch`` contains ``head_sha``.

    A local ``refs/remotes/origin/*`` ref is a cache, not proof: after a
    failed ``fetch --prune`` the remote branch may already be deleted while
    the tracking ref still contains the tip. Every candidate is re-verified
    against the live remote; containment counts only when the live SHA equals
    the cached tracking SHA or has ``head_sha`` as an ancestor. A git error,
    a missing remote ref, or an unreadable live SHA is not containment. The
    candidate's own ``refs/remotes/origin/<branch>`` does not count: a ref is
    always reachable from itself.
    """
    proc = _run_git(
        repo_root,
        "for-each-ref",
        "--contains",
        head_sha,
        "--format=%(refname)%09%(objectname)",
        "refs/remotes/origin",
    )
    if proc.returncode != 0:
        return False
    excluded = f"refs/remotes/origin/{branch}"
    prefix = "refs/remotes/origin/"
    candidates: list[tuple[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        ref, tracking_sha = parts
        if ref.startswith(prefix) and ref != excluded:
            candidates.append((ref[len(prefix) :], tracking_sha))
    if not candidates:
        return False
    live = _live_origin_branch_shas(repo_root, [name for name, _ in candidates])
    if live is None:
        return False
    for name, tracking_sha in candidates:
        live_sha = live.get(name)
        if live_sha is None:
            continue
        if live_sha == tracking_sha:
            return True
        contains = _run_git(repo_root, "merge-base", "--is-ancestor", head_sha, live_sha)
        if contains.returncode == 0:
            return True
    return False


def _merged_pr_contains_head(
    repo_root: Path,
    head_sha: str,
    prs: list[worktree_git.PullRequestState],
) -> worktree_git.PullRequestState | None:
    """A squash merge is not an ancestor of main. The old tip is still on the PR."""
    for pr in prs:
        if pr.state != "MERGED" or not pr.head_sha:
            continue
        if head_sha == pr.head_sha:
            return pr
        proc = _run_git(repo_root, "merge-base", "--is-ancestor", head_sha, pr.head_sha)
        if proc.returncode != 0:
            continue
        # A commit already on main is an ancestor of every PR that branched
        # after it. Return code 1 is "not an ancestor"; anything else is
        # unreadable and must not delete the ref.
        on_main = _run_git(repo_root, "merge-base", "--is-ancestor", head_sha, "origin/main")
        if on_main.returncode == 1:
            return pr
    return None


def _closed_pr_head_is_durable(repo_root: Path, number: int, head_sha: str) -> bool:
    """True only when GitHub still publishes ``head_sha`` at ``refs/pull/<N>/head``.

    A closed, unmerged pull request's recorded head is not containment by
    itself. ``git ls-remote`` must return exactly that SHA. A git or network
    error, an empty answer, or any other SHA is not proof, and the ref stays.
    """
    ref = f"refs/pull/{number}/head"
    proc = _run_git(repo_root, "ls-remote", "origin", ref)
    if proc.returncode != 0:
        return False
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and parts[0] == head_sha:
            return True
    return False


def _stale_ref_delete_reason(
    repo_root: Path,
    *,
    branch: str,
    prs: list[worktree_git.PullRequestState],
    head_sha: str,
    kind: str,
    fetch_ok: bool = True,
    github: GitHubReads,
    index: PullIndex | None,
) -> tuple[str | None, str | None]:
    """Return ``(delete_reason, skip_reason)`` for a candidate stale ref.

    Scratch names never skip containment. A scratch ref is deleted only when
    its tip is an exact merged-PR head, an ancestor of ``origin/main``,
    contained in a merged PR head, or reachable from some other origin ref.
    A closed PR head is proof only while ``refs/pull/<N>/head`` is still that
    commit and ``closed_gate(N)`` gives a delete detail (its linked issues are
    closed, or a later merged pull request supersedes it); otherwise the gate's
    keep detail is the refusal, unless a later proof deletes the ref.

    ``fetch_ok=False`` means this run's ``fetch --prune`` failed, so every
    local ``refs/remotes/origin/*`` ref is a suspect cache: origin/main
    ancestry and remote-ref containment stop being proof and the ref is kept
    with ``fetch_failed_no_remote_proof``. Exact merged-PR heads and live
    ``refs/pull/<N>/head`` checks do not depend on the fetch and still count.
    """
    open_pr = next((pr for pr in prs if pr.state == "OPEN"), None)
    if open_pr is not None:
        return None, f"{kind} but PR #{open_pr.number} is OPEN"
    exact_merged = next(
        (pr for pr in prs if pr.state == "MERGED" and pr.head_sha == head_sha),
        None,
    )
    if exact_merged is not None:
        return f"{kind}; exact head of MERGED PR #{exact_merged.number}", None
    if fetch_ok and github.ancestor(repo_root, head_sha):
        return f"{kind}; branch HEAD is an ancestor of origin/main", None
    contained = _merged_pr_contains_head(repo_root, head_sha, prs) if fetch_ok else None
    if contained is not None:
        return f"{kind}; tip is contained in MERGED PR #{contained.number}", None
    exact_closed = next(
        (pr for pr in prs if pr.state == "CLOSED" and pr.head_sha == head_sha),
        None,
    )
    closed_not_durable = False
    closed_kept: str | None = None
    if exact_closed is not None and exact_closed.number is not None:
        gate = github.closed_gate(repo_root, index, exact_closed.number, head_sha)
        if gate is not None:
            settled, kept = gate
            if settled is not None:
                return f"{kind}; exact head of CLOSED PR #{exact_closed.number}, {settled}", None
            closed_kept = f"{kind} but exact head of CLOSED PR #{exact_closed.number} kept: {kept}"
        else:
            closed_not_durable = True
    if _is_agent_scratch_branch(branch):
        if fetch_ok and _tip_on_other_origin_ref(repo_root, head_sha, branch):
            return f"{kind}; agent scratch ref; tip is contained in a remote ref", None
        if not fetch_ok:
            return None, (
                f"{kind} but fetch_failed_no_remote_proof; agent scratch ref; "
                "origin/main ancestry and remote-ref containment are unverified"
            )
        return None, (
            f"{kind} but no exact merged/closed PR or origin/main ancestry evidence; "
            "agent scratch ref; tip not contained in main, a merged PR, or a remote ref"
        )
    if closed_kept is not None:
        return None, closed_kept
    if closed_not_durable and exact_closed is not None and exact_closed.number is not None:
        return None, (
            f"{kind} but CLOSED PR #{exact_closed.number} head is not durably on refs/pull/{exact_closed.number}/head"
        )
    if not fetch_ok:
        return None, (
            f"{kind} but fetch_failed_no_remote_proof; origin/main ancestry and remote-ref containment are unverified"
        )
    return None, (f"{kind} but no exact merged/closed PR or origin/main ancestry evidence")


def _closed_disposition(index: PullIndex | None, number: int) -> tuple[str | None, str]:
    """``(delete_detail, keep_detail)`` for a CLOSED, unmerged pull request whose head is durable.

    It may go once every closing issue reference is CLOSED or a later MERGED pull request
    supersedes it (same head branch, or a shared closing issue). With no linked issue, an open
    one, or references this run could not read, it is kept and listed.
    """
    closed = index.record(number) if index is not None else None
    if closed is None:
        return None, "its pull request record is not in this run's bulk read"
    superseding = index.superseding_merged(closed) if index is not None else None
    if superseding is not None:
        return f"superseded by MERGED PR #{superseding.number}", ""
    if closed.issues and closed.issues_complete and all(state == "CLOSED" for _r, _n, state in closed.issues):
        return "its linked issues are closed", ""
    if any(state == "OPEN" for _r, _n, state in closed.issues):
        return None, "a linked issue is open and no merged PR supersedes it"
    if not closed.issues_complete:
        return None, "its linked issues are unreadable and no merged PR supersedes it"
    return None, "it has no linked issue and no merged PR supersedes it"


def _head_sha_reason(
    repo_root: Path,
    *,
    branch: str,
    head_sha: str,
    kind: str,
    github: GitHubReads,
) -> tuple[str | None, str | None, int | None]:
    """The head-SHA rule for a ref the name-based rules kept: ``(delete_reason, skip_reason, closed_pr)``.

    It applies whatever the branch is called (review, rescue and renamed branches never match a
    pull request by name), and only when the tip equals the head SHA of a pull request in this
    run's bulk read. ``(None, None, None)`` means no pull request has this head.

    A cross-repository (fork) pull request is never proof: its author chooses its head SHA, name,
    closing references and closure. The tip of an OPEN pull request from any repository, a
    protected branch and a branch a running task names are kept. The exact head of a MERGED pull
    request is deleted. The exact head of a CLOSED pull request is deleted only while
    ``refs/pull/<N>/head`` is still that commit and either every closing issue reference is
    CLOSED or a later MERGED pull request supersedes it (same head branch, or a shared closing
    issue); ``closed_pr`` then names it for the pre-delete re-read.
    A tip with commits beyond every pull request head never matches, so unpushed work stays.
    """
    index, _error = github.pull_index(repo_root)
    pulls = index.head_pulls(head_sha) if index is not None else []
    if not pulls:
        return None, None, None
    open_pull = next((pull for pull in pulls if pull.state == "OPEN"), None)
    if open_pull is not None:
        return None, f"{kind} but tip is the head of OPEN PR #{open_pull.number}", None
    pulls = [pull for pull in pulls if not pull.cross_repository]
    if not pulls:
        return None, None, None
    protected, error = github.protected_branches(repo_root)
    if protected is None:
        return None, f"{kind} but protected-branch state unknown ({error}); head-SHA rule not applied", None
    if branch in protected or _is_protected_local_branch(branch):
        return None, f"{kind} but branch is protected; head-SHA rule not applied", None
    running, error = github.running_task_branches(repo_root)
    if running is None:
        return None, f"{kind} but {error}; head-SHA rule not applied", None
    if branch in running:
        return None, f"{kind} but a running task names this branch; head-SHA rule not applied", None
    merged = next((pull for pull in pulls if pull.state == "MERGED"), None)
    if merged is not None:
        return f"{kind}; head SHA of MERGED PR #{merged.number}", None, None
    kept: list[str] = []
    for closed in (pull for pull in pulls if pull.state == "CLOSED"):
        gate = github.closed_gate(repo_root, index, closed.number, head_sha)
        if gate is None:
            kept.append(f"head SHA of CLOSED PR #{closed.number} is not durably on refs/pull/{closed.number}/head")
            continue
        settled, why = gate
        if settled is not None:
            return f"{kind}; head SHA of CLOSED PR #{closed.number}, {settled}", None, closed.number
        kept.append(f"head SHA of CLOSED PR #{closed.number} kept: {why}")
    return None, f"{kind} but " + "; ".join(kept), None


def _ref_delete_reason(
    repo_root: Path,
    *,
    branch: str,
    prs: list[worktree_git.PullRequestState],
    head_sha: str,
    kind: str,
    fetch_ok: bool,
    github: GitHubReads,
) -> tuple[str | None, str | None, int | None]:
    """The name-based rules (:func:`_stale_ref_delete_reason`), then the head-SHA rule for what they kept.

    An OPEN pull request from this branch name ends the decision there. When a pull request has
    this tip, the head-SHA rule's answer replaces the name-based refusal. A CLOSED, unmerged pull
    request is proof under either rule only through :func:`_closed_disposition`.
    """
    index, _error = github.pull_index(repo_root)
    reason, skip_reason = _stale_ref_delete_reason(
        repo_root, branch=branch, prs=prs, head_sha=head_sha, kind=kind, fetch_ok=fetch_ok,
        github=github, index=index,
    )
    if reason is not None or any(pr.state == "OPEN" for pr in prs):
        return reason, skip_reason, None
    sha_reason, sha_skip, closed_pr = _head_sha_reason(
        repo_root, branch=branch, head_sha=head_sha, kind=kind, github=github,
    )
    if sha_reason is None and sha_skip is None:
        return reason, skip_reason, None
    return sha_reason, sha_skip, closed_pr


def _origin_heads(repo_root: Path) -> list[tuple[str, str]]:
    proc = _run_git(
        repo_root,
        "for-each-ref",
        "refs/remotes/origin",
        "--format=%(refname)%09%(objectname)",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cannot list origin branches: {_failure(proc)}")
    heads: list[tuple[str, str]] = []
    prefix = "refs/remotes/origin/"
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 2 or not parts[0].startswith(prefix):
            continue
        branch = parts[0][len(prefix) :]
        if branch in _PROTECTED_BRANCHES or branch == "HEAD" or _is_protected_local_branch(branch):
            continue
        heads.append((branch, parts[1]))
    return heads


def _live_origin_head(repo_root: Path, branch: str) -> tuple[str | None, str | None]:
    """Return ``(sha, error)``.

    ``(None, None)`` means ``git ls-remote`` succeeded and origin genuinely
    has no such branch. ``(None, error)`` means the lookup itself failed
    (unreachable origin, auth failure, timeout) -- callers must never read
    that as "branch is gone", since it is not proof of absence.
    """
    proc = _run_git(repo_root, "ls-remote", "--heads", "origin", branch)
    if proc.returncode != 0:
        return None, _failure(proc)
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha, ref = parts
        if ref == f"refs/heads/{branch}":
            return sha, None
    return None, None


# Another actor (merge queue cleanup, a merged PR's branch auto-delete, a
# driver) removed the branch between listing and deletion. The goal is
# reached, so it is recorded as already absent, never as an error that fails
# the unit.
ORIGIN_HEAD_GONE = "origin HEAD disappeared during cleanup"


def _delete_origin_branch(
    repo_root: Path,
    *,
    branch: str,
    expected_head: str,
) -> str | None:
    live_head, live_error = _live_origin_head(repo_root, branch)
    if live_error is not None:
        return f"cannot verify origin HEAD: {live_error}"
    if live_head is None:
        return ORIGIN_HEAD_GONE
    if live_head != expected_head:
        return "origin HEAD changed during cleanup"
    if branch in _checked_out_branches(repo_root):
        return "branch became checked out during cleanup"
    proc = _run_git(
        repo_root,
        "push",
        f"--force-with-lease=refs/heads/{branch}:{expected_head}",
        "origin",
        f":refs/heads/{branch}",
    )
    if proc.returncode != 0:
        return _failure(proc)
    return None


def _inspect_terminal_git(worktree: Path, *args: str) -> str:
    return safe_git(
        list(args),
        cwd=worktree,
        integrity=True,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()


def _dispatch_folders(dispatch: Path) -> set[Path] | None:
    """An incomplete listing cannot exclude any tree. Probe paths individually instead."""
    folders: set[Path] = set()
    try:
        for agent in dispatch.iterdir():
            if not stat.S_ISDIR(agent.lstat().st_mode):
                return None  # do not enumerate through an agent symlink
            folders.update(agent.iterdir())
    except OSError:
        return None
    return folders


def _rescue_filter(root: Path) -> Callable[[TaskIndexRow], bool]:
    """Join dispatch folders to indexed paths, including borrowers with a different task ID."""
    dispatch = root / ".worktrees" / "dispatch"
    folders = _dispatch_folders(dispatch)

    def match(row: TaskIndexRow) -> bool:
        if not row.worktree_path:
            return False
        path = root / row.worktree_path
        if folders is not None and path.parent.parent == dispatch and ".." not in path.parts:
            return path in folders
        # Older layouts, explicit paths and symlink aliases need the original containment check.
        try:
            if ".." in path.parts:
                path = path.resolve()  # a missing intermediate name may cancel out
            path.stat()
            return path.resolve().is_relative_to(root)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True  # let inspection report the error

    return match


def report_terminal_worktrees(repo_root: Path) -> dict[str, Any]:
    """Inventory old terminal work without preserving or changing the worktrees."""
    rows: list[dict[str, Any]] = []
    root = repo_root.resolve()
    tasks_dir = state_paths.tasks_dir(worktree_git.control_plane_root(root))
    now = datetime.now(UTC)

    def damaged(path: Path, exc: OSError | ValueError) -> None:
        rows.append({"task_id": path.stem, "action": "error",
                     "error": f"terminal worktree inspection failed ({type(exc).__name__})"})

    for path, record in iter_indexed_task_records(
        tasks_dir, include_archive=True, strict=False, match_index=_rescue_filter(root),
        inventory=TaskInventory(damaged),
    ):
        row = {"task_id": path.stem, "action": "error"}
        try:
            if record.get("status") not in worktree_git._TERMINAL_DISPATCH_STATUSES:
                continue
            raw_path = record.get("worktree_path")
            if raw_path is None:
                continue
            if not isinstance(raw_path, str):
                raise ValueError("invalid worktree path")
            worktree = (root / raw_path).resolve()
            if not worktree.is_relative_to(root):
                continue
            try:
                worktree.stat()
            except FileNotFoundError:
                continue
            finished = datetime.fromisoformat(str(record.get("finished_at")).replace("Z", "+00:00"))
            age_seconds = (now - finished).total_seconds()
            if age_seconds < 6 * 3600:
                continue
            row["task_id"] = record.get("task_id") or path.stem
            row["worktree_path"] = worktree.relative_to(root).as_posix()
            with task_archive_lock(tasks_dir):
                hold = retention_hold_disposition(record, tasks_root=tasks_dir)
            if hold is not None:
                if hold["worktree_disposition_reason"] == "task_record_damaged":
                    raise ValueError(hold["worktree_disposition_detail"])
                continue

            dirty = len(
                _inspect_terminal_git(worktree, "status", "--porcelain=v1", "--untracked-files=all").splitlines()
            )
            # F3 follow-up: a squash-merged branch can count as unpushed until its remote ref is gone.
            unpushed = int(_inspect_terminal_git(worktree, "rev-list", "--count", "HEAD", "--not", "--remotes=origin"))
            if dirty or unpushed:
                row.update(
                    action="report",
                    branch=_inspect_terminal_git(worktree, "rev-parse", "--abbrev-ref", "HEAD"),
                    dirty=dirty,
                    unpushed=unpushed,
                    age_seconds=int(age_seconds),
                )
                rows.append(row)
        except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError) as exc:
            row["error"] = f"terminal worktree inspection failed ({type(exc).__name__})"
            rows.append(row)
    return {"summary": {"candidate": sum(row["action"] == "report" for row in rows)}, "tasks": rows}


GITHUB_DEFERRED = "github admission refused; pull-request-dependent deletion deferred"

# One paginated read of every pull request of a repository. Creation order keeps the pages stable
# while the walk runs: a pull request opened meanwhile is appended after the last page read.
_PULLS_QUERY = """query($owner:String!, $name:String!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    nameWithOwner
    pullRequests(first:100, after:$cursor, orderBy:{field:CREATED_AT, direction:ASC}) {
      totalCount
      nodes {
        number state headRefName headRefOid isCrossRepository
        closingIssuesReferences(first:10) { totalCount nodes { number state repository { nameWithOwner } } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""
_PULL_PAGE_SIZE = 100
_PULL_PAGE_LIMIT = 1000
_PULL_STATES = frozenset({"OPEN", "CLOSED", "MERGED"})
_ISSUE_STATES = frozenset({"OPEN", "CLOSED"})
_HEAD_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


@dataclass(frozen=True)
class PullRecord:
    """One pull request from the bulk read. ``issues`` are its closing references as (repository, number, state).

    ``cross_repository`` marks a pull request whose head lives in another repository (a fork). Its
    author controls its head SHA, head branch name, closing references and closure, so it is never
    deletion proof; an OPEN one still vetoes the head-SHA rule.
    """

    number: int
    state: str
    head_ref: str
    head_sha: str | None
    issues: tuple[tuple[str, int, str], ...]
    issues_complete: bool
    cross_repository: bool

    def view(self, repository: str) -> worktree_git.PullRequestState:
        return worktree_git.PullRequestState(
            number=self.number, state=self.state, head_sha=self.head_sha, repository=repository,
        )


class PullIndex:
    """Every pull request of one repository, from one complete bulk read, by head branch, number or head SHA.

    The head-branch answer, like the per-branch REST read it replaces (``head=<owner>:<branch>``),
    holds only pull requests whose head is in this repository. The head-SHA answer holds every
    pull request; callers take deletion proof only from same-repository ones.
    """

    def __init__(self, repository: str, pulls: list[PullRecord]) -> None:
        self.repository = repository
        self.pulls = sorted(pulls, key=attrgetter("number"))
        self._by_ref: dict[str, list[PullRecord]] = {}
        self._by_sha: dict[str, list[PullRecord]] = {}
        self._by_number = {pull.number: pull for pull in self.pulls}
        for pull in self.pulls:
            if not pull.cross_repository:
                self._by_ref.setdefault(pull.head_ref, []).append(pull)
            if pull.head_sha:
                self._by_sha.setdefault(pull.head_sha, []).append(pull)

    def branch_states(self, branch: str) -> tuple[list[worktree_git.PullRequestState], str | None]:
        return [pull.view(self.repository) for pull in self._by_ref.get(branch, [])], None

    def number_states(self, number: int) -> tuple[list[worktree_git.PullRequestState], str | None]:
        pull = self._by_number.get(number)
        return ([pull.view(self.repository)] if pull is not None else []), None

    def record(self, number: int) -> PullRecord | None:
        return self._by_number.get(number)

    def head_pulls(self, head_sha: str) -> list[PullRecord]:
        return list(self._by_sha.get(head_sha, []))

    def superseding_merged(self, closed: PullRecord) -> PullRecord | None:
        """A later same-repository MERGED pull request from the same head branch, or sharing a closing issue."""
        issues = {(repository, number) for repository, number, _state in closed.issues}
        for pull in self.pulls:
            if pull.state != "MERGED" or pull.cross_repository or pull.number <= closed.number:
                continue
            if pull.head_ref == closed.head_ref or issues & {(repo, number) for repo, number, _s in pull.issues}:
                return pull
        return None


def _pull_record(node: Any) -> PullRecord:
    """One validated node of the bulk read; anything unreadable raises ``ValueError``."""
    number, state, ref, sha = node["number"], node["state"], node["headRefName"], node["headRefOid"]
    cross_repository = node["isCrossRepository"]
    if type(number) is not int or number <= 0 or state not in _PULL_STATES or type(cross_repository) is not bool:
        raise ValueError("unusable pull request number, state or head repository")
    if not isinstance(ref, str) or not ref or (sha is not None and (not isinstance(sha, str) or not _HEAD_SHA_RE.fullmatch(sha))):
        raise ValueError("unusable pull request head")
    references = node["closingIssuesReferences"]
    total, rows = references["totalCount"], references["nodes"]
    if type(total) is not int or total < 0 or not isinstance(rows, list):
        raise ValueError("unusable closing issue references")
    issues: list[tuple[str, int, str]] = []
    complete = total == len(rows)
    for row in rows:
        repository = (row.get("repository") or {}).get("nameWithOwner") if isinstance(row, dict) else None
        issue, issue_state = (row.get("number"), row.get("state")) if isinstance(row, dict) else (None, None)
        if not isinstance(repository, str) or type(issue) is not int or issue <= 0 or issue_state not in _ISSUE_STATES:
            complete = False  # an issue this read cannot see stays unknown, never closed
            continue
        issues.append((repository.casefold(), issue, issue_state))
    return PullRecord(number, state, ref, sha, tuple(issues), complete, cross_repository)


def _read_pull_index(repo_root: Path) -> tuple[PullIndex | None, str | None]:
    """Read every pull request of the origin repository in one paginated GraphQL walk.

    The walk is accepted only whole: every page full except the last, an advancing cursor, no
    repeated number, and at least the first page's ``totalCount`` records. A refusal by the shared
    client's admission raises :class:`github_client.GitHubRateLimited`; every other failure is
    ``(None, error)`` and authorizes nothing, including a transport timeout or spawn failure.
    """
    slug = worktree_git._github_owner_repo(repo_root)
    if slug is None:
        return None, "bulk PR read failed: origin owner/repo could not be determined"
    owner, name = slug
    expected = f"{owner}/{name}"
    client = github_client.GitHubClient(cwd=repo_root, env=worktree_git.sanitized_git_env())
    pulls: dict[int, PullRecord] = {}
    cursor: str | None = None
    total: int | None = None
    repository = expected
    for _page in range(_PULL_PAGE_LIMIT):
        try:
            result = client.request(
                "POST", "graphql",
                payload={"query": _PULLS_QUERY, "variables": {"owner": owner, "name": name, "cursor": cursor}},
                fresh=True,
            )
            response = result.require_fresh()
        except github_client.GitHubRateLimited:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return None, f"bulk PR read failed: {type(exc).__name__}: {exc}"
        try:
            if not isinstance(response, dict) or response.get("errors"):
                return None, "bulk PR read failed: partial GraphQL answer"
            target = response["data"]["repository"]
            observed = target["nameWithOwner"]
            if not isinstance(observed, str) or not (
                observed.casefold() == expected.casefold() or same_repository(observed, expected)
            ):
                return None, "bulk PR read failed: answer names another repository"
            repository = canonical_repository(observed)
            connection = target["pullRequests"]
            count, nodes, info = connection["totalCount"], connection["nodes"], connection["pageInfo"]
            more, following = info["hasNextPage"], info["endCursor"]
            if type(count) is not int or count < 0 or not isinstance(nodes, list) or type(more) is not bool:
                return None, "bulk PR read failed: malformed page"
            if len(nodes) > _PULL_PAGE_SIZE or (
                more and (len(nodes) != _PULL_PAGE_SIZE or not isinstance(following, str) or following == cursor)
            ):
                return None, "bulk PR read failed: incomplete page"
            total = count if total is None else total
            for node in nodes:
                record = _pull_record(node)
                if record.number in pulls:
                    return None, "bulk PR read failed: repeated pull request"
                pulls[record.number] = record
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            return None, f"bulk PR read failed: malformed page ({type(exc).__name__})"
        if not more:
            break
        cursor = following
    else:
        return None, "bulk PR read failed: page limit reached"
    if total is None or len(pulls) < total:
        return None, "bulk PR read failed: fewer pull requests than the repository reports"
    return PullIndex(repository, list(pulls.values())), None


def _query_protected_branches(repo_root: Path) -> tuple[frozenset[str] | None, str | None]:
    """Names GitHub reports as protected, plus the fixed protected names; ``(None, error)`` when unreadable."""
    slug = worktree_git._github_owner_repo(repo_root)
    if slug is None:
        return None, "protected-branch read failed: origin owner/repo could not be determined"
    owner, name = slug
    try:
        proc = worktree_git._run_gh(
            ["gh", "api", "--paginate", "--slurp", "-X", "GET",
             f"repos/{owner}/{name}/branches?protected=true&per_page=100"],
            cwd=repo_root,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        return None, f"protected-branch read failed: {exc}"
    observation = getattr(proc, "github_result", None)
    if observation is not None and observation.error == "github_rate_limited":
        raise github_client.GitHubRateLimited(observation.reset_at)
    if proc.returncode != 0 or not proc.stdout:
        return None, f"protected-branch read failed: {worktree_git._format_failure(proc)}"
    try:
        pages = json_depth.loads(proc.stdout, max_depth=512)
    except json.JSONDecodeError as exc:
        return None, f"protected-branch read failed: invalid JSON ({exc})"
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        return None, "protected-branch read failed: malformed pages"
    names: set[str] = set(branch_sweep.PROTECTED)
    for item in (item for page in pages for item in page):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item.get("protected") is not True:
            return None, "protected-branch read failed: malformed branch row"
        names.add(item["name"])
    return frozenset(names), None


def _running_task_branches(repo_root: Path) -> tuple[frozenset[str] | None, str | None]:
    """Branch names an unreleased dispatch task record names; ``(None, error)`` when a record is unreadable."""
    try:
        return frozenset(branch_sweep._active_tasks(repo_root)), None
    except Exception as exc:  # any unreadable task state refuses the head-SHA rule
        return None, f"running-task check unavailable ({type(exc).__name__})"


def _repository_key(repo_root: Path) -> str:
    """The origin's owner/name, else the resolved checkout path: one key per repository for a run's memos."""
    slug = worktree_git._github_owner_repo(repo_root)
    if slug is not None:
        return f"{slug[0]}/{slug[1]}"
    try:
        return str(repo_root.resolve())
    except (OSError, RuntimeError):
        return str(repo_root)


class GitHubReads:
    """The run's GitHub reads and its one degraded mode, shared by every repository it sweeps.

    Screening reads come from one bulk pull-request read per repository (:meth:`pull_index`),
    reused for the whole run; the check immediately before an origin deletion stays a fresh
    per-branch read (:meth:`pr_states_authoritative`).

    The first read the shared GitHub client refuses (its reserve or hold admission, which
    serializes the refusal as ``github_rate_limited``) degrades the run: no later read is sent,
    and each deletion that needs a pull-request answer is deferred instead of reported as an
    error. Git-proven local work continues. The client records every refusal it originates in
    this context, so a settlement read refused before the first branch read, or a first
    transport refused behind a fallback that answered, degrades the run too; that call's
    answer is deferred like the rest.
    """

    def __init__(self) -> None:
        self.kept_branches: dict[Path, set[str]] = {}
        self.host_sweeps_done: set[bool] = set()
        self.refusal: str | None = None
        self._seen = github_client._LAST_REFUSAL.get()
        self._keys: dict[Path, str] = {}
        self._ancestors: dict[Path, set[str] | None] = {}
        self._kept_heads: dict[Path, dict[str, str] | None] = {}
        self._indexes: dict[str, tuple[PullIndex | None, str | None]] = {}
        self._protected: dict[str, tuple[frozenset[str] | None, str | None]] = {}
        self._running: dict[str, tuple[frozenset[str] | None, str | None]] = {}

    def _key(self, repo: Path) -> str:
        if repo not in self._keys:
            self._keys[repo] = _repository_key(repo)
        return self._keys[repo]

    def check_origin(self, repo: Path) -> None:
        """A screening key must never transfer evidence to a different origin."""
        if repo in self._keys and self._keys[repo] != _repository_key(repo):
            raise RuntimeError("origin changed during cleanup")

    def ancestor(self, repo: Path, sha: str) -> bool:
        """One negative filter per checkout. A positive always needs the current merge-base check."""
        if repo not in self._ancestors:
            self._ancestors[repo] = None
            try:
                result = _run_git(repo, "rev-list", "origin/main")
            except (OSError, subprocess.TimeoutExpired):
                pass
            else:
                history = set(result.stdout.splitlines())
                if not result.returncode and not result.stderr and history and all(map(_HEAD_SHA_RE.fullmatch, history)):
                    self._ancestors[repo] = history
        ancestors = self._ancestors[repo]
        return (ancestors is None or sha in ancestors) and _branch_is_origin_main_ancestor(repo, sha)

    def closed_gate(
        self, repo: Path, index: PullIndex | None, number: int, sha: str,
    ) -> tuple[str | None, str] | None:
        """Batch only the diagnostic reads for heads the issue gate already keeps."""
        disposition = _closed_disposition(index, number)
        if disposition[0] is None:
            if repo not in self._kept_heads:
                self._kept_heads[repo] = None
                try:
                    result = _run_git(repo, "ls-remote", "origin", "refs/pull/*/head")
                except (OSError, subprocess.TimeoutExpired):
                    pass
                else:
                    if result.returncode == 0:
                        self._kept_heads[repo] = {
                            fields[1]: fields[0] for line in result.stdout.splitlines()
                            if len(fields := line.split()) == 2
                        }
            heads = self._kept_heads[repo]
            if heads is not None:
                return disposition if heads.get(f"refs/pull/{number}/head") == sha else None
        # A failed batch proves nothing. Always read any possible deletion proof individually.
        return disposition if _closed_pr_head_is_durable(repo, number, sha) else None

    def degraded(self, error: str | None = None) -> bool:
        """Whether the run is degraded, entering it on a refusal recorded since the start or named in ``error``."""
        last = github_client._LAST_REFUSAL.get()
        if self.refusal is None and last is not self._seen:
            self.refusal = f"{github_client.GitHubRateLimited.code} reset_at={last[0]} reason={last[1]}"
        if self.refusal is None and error is not None and github_client.GitHubRateLimited.code in error:
            self.refusal = error
        return self.refusal is not None

    def _read(self, query) -> tuple[Any, str | None]:
        if not self.degraded():
            try:
                states, error = query()
            except github_client.GitHubRateLimited as exc:  # its message starts with the code
                states, error = [], str(exc)
            if not self.degraded(error):
                return states, error
        return None, GITHUB_DEFERRED

    def pull_index(self, repo_root: Path) -> tuple[PullIndex | None, str | None]:
        """The repository's one bulk pull-request read for this run; ``(None, GITHUB_DEFERRED)`` once degraded.

        A failed read is kept for the run too: it authorizes nothing, and repeating a whole walk
        for every branch would spend the read budget the bulk read exists to save.
        """
        key = self._key(repo_root)
        if key not in self._indexes:
            index, error = self._read(lambda: _read_pull_index(repo_root))
            if error == GITHUB_DEFERRED:
                return None, GITHUB_DEFERRED
            self._indexes[key] = (index, error)
        return self._indexes[key]

    def pr_states(self, repo_root: Path, branch: str) -> tuple[list[worktree_git.PullRequestState] | None, str | None]:
        """Pull requests whose head branch is ``branch``, from :meth:`pull_index`.

        ``(None, GITHUB_DEFERRED)`` once the run is degraded; ``([], error)`` when the bulk read
        failed. The check immediately before deletion uses :meth:`pr_states_authoritative`.
        """
        index, error = self.pull_index(repo_root)
        if error == GITHUB_DEFERRED:
            return None, GITHUB_DEFERRED
        if index is None:
            return [], error
        return index.branch_states(branch)

    def pr_states_authoritative(
        self, repo_root: Path, branch: str,
    ) -> tuple[list[worktree_git.PullRequestState] | None, str | None]:
        """A fresh pull-request read for the check immediately before deletion.

        This does not use the bulk read, so a screening result cannot authorize the delete. A
        later local pass may reuse this run's screening read. It still requires the branch HEAD
        to be unchanged and the branch not to be checked out.
        """
        return self._read(lambda: worktree_git._query_pr_states(repo_root, branch))

    def pr_by_number(self, repo_root: Path, number: int) -> tuple[list[worktree_git.PullRequestState] | None, str | None]:
        """The pull request numbered ``number``, from :meth:`pull_index`; ``(None, GITHUB_DEFERRED)`` once degraded.

        The local delete still checks that the branch HEAD is unchanged and that it is not checked out.
        """
        index, error = self.pull_index(repo_root)
        if error == GITHUB_DEFERRED:
            return None, GITHUB_DEFERRED
        if index is None:
            return [], error
        return index.number_states(number)

    def pr_by_number_authoritative(
        self, repo_root: Path, number: int,
    ) -> tuple[list[worktree_git.PullRequestState] | None, str | None]:
        """A fresh read of one pull request for the check immediately before an origin deletion."""
        return self._read(lambda: _query_pr_by_number(repo_root, number))

    def protected_branches(self, repo_root: Path) -> tuple[frozenset[str] | None, str | None]:
        """Protected branch names for the head-SHA rule, read once per repository per run."""
        key = self._key(repo_root)
        if key not in self._protected:
            names, error = self._read(lambda: _query_protected_branches(repo_root))
            if error == GITHUB_DEFERRED:
                return None, GITHUB_DEFERRED
            self._protected[key] = (names, error)
        return self._protected[key]

    def running_task_branches(self, repo_root: Path) -> tuple[frozenset[str] | None, str | None]:
        """Branches unreleased dispatch tasks name, read once per repository per run (no GitHub read)."""
        key = self._key(repo_root)
        if key not in self._running:
            self._running[key] = _running_task_branches(repo_root)
        return self._running[key]


def _deferred(branch: str, head_sha: str) -> dict[str, Any]:
    return {"action": "deferred", "branch": branch, "head_sha": head_sha, "reason": GITHUB_DEFERRED}


# Retained reasons the alert hook reports at once: salvage or a removal guard stopped on content
# that could be lost, rather than waiting for a cause to clear.
SAFETY_STOP_REASONS = frozenset({"salvage_failed", "salvage_unverified", "large_ignored_output",
                                 "nested_repository_unpushed", "worktree_remove_failed", "settlement_failed",
                                 "opsec_refused"})


def settle_terminal_worktrees(*, apply: bool, github: GitHubReads) -> dict[str, Any]:
    """Run the dispatcher's settlement retry with salvage, then list every finished task's tree still on disk.

    One scan covers the control plane's records for all fleet repositories. A dry run only lists.
    Settlement keeps every tree whose work it cannot prove is on the
    canonical remote, and a GitHub read it was refused degrades ``github``. A borrowed tree
    is its creator's and is not listed twice. ``complete`` is false when the retry failed or
    a task record (or the record directory) could not be read, so a consumer must not read
    the list as exhaustive; ``unreadable`` names those records.
    """
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.dispatcher import git as dispatcher_git
    from lu_machinery.dispatcher import worker

    root = tasks_dir()
    complete, error = True, None
    try:
        if apply:
            # Once the run is degraded, settlement's proof reads are refused before they are sent.
            with dispatcher_git.github_degraded_when(github.degraded, kept_branches=github.kept_branches):
                worker.settle_left_worktrees(salvage=True)
    except Exception as exc:  # one failed record must not hide the others' state
        complete, error = False, f"settlement retry failed ({type(exc).__name__})"
    github.degraded()
    unreadable: list[str] = []
    trees: list[dict[str, Any]] = []

    def damaged(path: Path, _exc: OSError | ValueError) -> None:
        nonlocal complete
        complete = False
        unreadable.append(path.name)

    def listing_error(path: Path, exc: OSError) -> None:
        if path == root or not path.is_dir():  # the previous hot scan ignored directories ending in .json
            damaged(path, exc)

    # Keep the complete hot JSON inventory, including sidecars. As in settlement, a
    # relative path here is relative to the process, not to an individual repository.
    for _, record in iter_indexed_task_records(
        root, include_archive=False, strict=False, inventory=TaskInventory(damaged, include_sidecars=True),
        match_index=lambda row: bool(row.worktree_path) and os.path.isdir(row.worktree_path),
        on_error=listing_error, parse_record=branch_sweep.settlement_record,
    ):
        path = record.get("worktree_path")
        if (record.get("schema_version") != 2 or not worker._finished(record)
                or (record.get("options") or {}).get("cwd")
                or not isinstance(path, str) or not path or not Path(path).is_dir()):
            continue
        preview = {}
        if not apply and worker._tree_needs_retry(record) and dispatcher_git.interrupted_start(record):
            preview = dispatcher_git.settle_worktree(
                record, borrowed=lambda current=record: worker._provider_alive(current) is not False
                or worker._borrowed(current), preview=True, preview_interrupted=True)
        reason = record.get("worktree_disposition_reason") or "unsettled"
        trees.append({
            "identity": record.get("task_id"),
            "task_id": record.get("task_id"),
            "worktree_path": path,
            "disposition": record.get("worktree_disposition"),
            "reason": reason,
            "detail": preview.get("worktree_disposition_detail") or record.get("worktree_disposition_detail"),
            "would_remove": preview.get("worktree_disposition_reason") == "interrupted_checkout",
            "safety_stop": record.get("worktree_disposition") == "error" or reason in SAFETY_STOP_REASONS,
        })
    return {"complete": complete, "error": error, "unreadable": unreadable, "trees": trees}


def settle_unrecorded_worktrees(repo_root: Path, *, apply: bool) -> list[dict[str, Any]]:
    """Remove the nightly data-tier job's abandoned checkouts, which no task record names.

    The job's own pruning decides which are abandoned (idle, and no nightly scope active). The
    guarded remover removes one only after its ignored output has a verified copy, and each row
    carries that copy's locator, size and file count. A checkout the remover refuses stays listed
    with the reason. A dry run lists nothing, because only the pruning knows what is abandoned.
    """
    if not apply or not (repo_root / ".worktrees" / "data-tier").is_dir():
        return []
    from lu_machinery.ci import data_tier

    removals: list[Any] = []
    stopped = None
    try:
        data_tier.prune_stale_worktrees(repo_root, removals)
    except data_tier.DataTierError as exc:
        stopped = str(exc)
    rows: list[dict[str, Any]] = [
        {
            "worktree_path": Path(removal.path).relative_to(repo_root).as_posix(),
            "action": removal.action,
            "preserved": {
                key: (removal.preserved_artifacts or {}).get(key)
                for key in ("count", "bytes", "location", "content_sha256", "retrieval_proof_sha256")
            },
        }
        for removal in removals
    ]
    if stopped is not None:
        # A running nightly scope only defers the pruning; a refused removal is an error.
        refused = stopped.startswith("checkout cleanup")
        rows.append({"worktree_path": None, "action": "error" if refused else "withheld",
                     "error" if refused else "reason": stopped})
    return rows


def cleanup_stale_origin_branches(
    repo_root: Path,
    *,
    apply: bool,
    fetch_ok: bool = True,
    github: GitHubReads | None = None,
    results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Delete origin heads only with merged/closed, ancestry, or remote-ref proof."""
    github = github or GitHubReads()
    checked_out = _checked_out_branches(repo_root) | github.kept_branches.get(repo_root, set())
    if results is None:
        results = []
    for branch, head_sha in _origin_heads(repo_root):
        if branch in checked_out:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": "origin branch is checked out",
                }
            )
            continue
        # Apply only. A failed fetch is not proof, and a dry run still reads
        # pull-request state so an OPEN pull request is not reported as
        # would_delete. The uncached read below remains the veto.
        git_reason = _git_proven_origin_reason(repo_root, branch, head_sha, fetch_ok=fetch_ok, github=github) if apply else None
        if git_reason is None:
            prs, pr_error = github.pr_states(repo_root, branch)
            if prs is None:
                results.append(_deferred(branch, head_sha))
                continue
            if pr_error is not None:
                results.append(
                    {
                        "action": "error",
                        "branch": branch,
                        "head_sha": head_sha,
                        "reason": "origin branch PR state could not be verified",
                        "error": pr_error,
                    }
                )
                continue
            reason, skip_reason, closed_pr = _ref_delete_reason(
                repo_root,
                branch=branch,
                prs=prs,
                head_sha=head_sha,
                kind="origin head",
                fetch_ok=fetch_ok,
                github=github,
            )
        else:
            reason, skip_reason, closed_pr = git_reason, None, None
        if skip_reason is not None:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": skip_reason,
                }
            )
            continue
        assert reason is not None
        if not apply:
            results.append(
                {
                    "action": "would_delete",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": reason,
                }
            )
            continue
        prs_now, pr_error_now = github.pr_states_authoritative(repo_root, branch)
        if prs_now is None:
            results.append(_deferred(branch, head_sha))
            continue
        if pr_error_now is not None:
            results.append(
                {
                    "action": "error",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": "origin branch PR state could not be re-verified",
                    "error": pr_error_now,
                }
            )
            continue
        open_now = next((pr for pr in prs_now if pr.state == "OPEN"), None)
        if open_now is not None:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": f"origin head but PR #{open_now.number} is OPEN",
                }
            )
            continue
        if closed_pr is not None:
            # The bulk read may be minutes old: a reopened pull request must not lose its head.
            closed_now, closed_error = github.pr_by_number_authoritative(repo_root, closed_pr)
            if closed_now is None:
                results.append(_deferred(branch, head_sha))
                continue
            if closed_error is not None or not any(
                pr.state == "CLOSED" and pr.head_sha == head_sha for pr in closed_now
            ):
                results.append(
                    {
                        "action": "skipped",
                        "branch": branch,
                        "head_sha": head_sha,
                        "reason": f"origin head but CLOSED PR #{closed_pr} could not be re-verified as CLOSED at this head",
                    }
                )
                continue
        github.check_origin(repo_root)
        error = _delete_origin_branch(
            repo_root,
            branch=branch,
            expected_head=head_sha,
        )
        # Deleting the origin head without dropping the matching fetch
        # refspec is the #7121 landmine: the next bare fetch hard-fails.
        refspec_dropped = False
        if error is None or error == ORIGIN_HEAD_GONE:
            try:
                refspec_dropped = fetch_refspecs.drop_fetch_refspec_for_branch(
                    repo_root,
                    branch,
                )
            except Exception as exc:
                if error is None:
                    error = f"origin head deleted but fetch refspec drop failed: {exc}"
        already_absent = error == ORIGIN_HEAD_GONE
        results.append(
            {
                "action": "already_absent" if already_absent else ("error" if error else "deleted"),
                "branch": branch,
                "head_sha": head_sha,
                "reason": reason,
                "error": None if already_absent else error,
                "refspec_dropped": refspec_dropped,
            }
        )
    return results


_BUSY_CHECKOUT = "a worktree is not at rest"


def _local_deletion_row(branch: str, head_sha: str, reason: str, error: str | None) -> dict[str, Any]:
    """A paused Git operation is normal: the branch waits for a later run and the run does not fail."""
    if error and error.startswith(_BUSY_CHECKOUT):
        return {"action": "skipped", "branch": branch, "head_sha": head_sha, "reason": error}
    return {"action": "error" if error else "deleted", "branch": branch, "head_sha": head_sha,
            "reason": reason, "error": error}


def _in_use(repo_root: Path, branch: str) -> str | None:
    """Why a worktree may own ``branch``; `update-ref` skips the check `git branch -D` makes for rebases and bisects."""
    try:
        trees = branch_sweep._occupied_worktrees(repo_root)
    except (OSError, RuntimeError) as exc:
        return f"{_BUSY_CHECKOUT}: {exc}"
    return "branch became checked out during cleanup" if any(tree.branch == branch for tree in trees) else None


def _delete_local_branch(
    repo_root: Path,
    *,
    branch: str,
    expected_head: str,
) -> str | None:
    current = _run_git(
        repo_root,
        "rev-parse",
        "--verify",
        f"refs/heads/{branch}",
    )
    if current.returncode != 0 or (current.stdout or "").strip() != expected_head:
        return "branch HEAD changed during cleanup"
    if reason := _in_use(repo_root, branch):
        return reason
    # Git compares and deletes in one step, so a commit made after the checks above keeps its branch.
    deleted = _run_git(repo_root, "update-ref", "--no-deref", "-d", f"refs/heads/{branch}", expected_head)
    if deleted.returncode != 0:
        return (deleted.stderr or deleted.stdout or "").strip() or f"git update-ref exited {deleted.returncode}"
    # No new checkout can start now. Whoever finished one since the check above gets the branch back, unchanged.
    # Known limit: a `git switch` that is still writing files shows in neither check; the runbook has the repair.
    if reason := _in_use(repo_root, branch):
        restored = _run_git(repo_root, "update-ref", f"refs/heads/{branch}", expected_head, "0" * len(expected_head))
        return reason if restored.returncode == 0 else f"branch in use but not restored at {expected_head}: {reason}"
    # `git branch -D` would drop these settings too; a branch without any makes this fail harmlessly.
    _run_git(repo_root, "config", "--local", "--remove-section", f"branch.{branch}")
    return None


def cleanup_gone_local_branches(
    repo_root: Path,
    *,
    apply: bool,
    fetch_ok: bool = True,
    github: GitHubReads | None = None,
    results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Delete gone-upstream branches only with containment proof, never by name."""
    github = github or GitHubReads()
    checked_out = _checked_out_branches(repo_root) | github.kept_branches.get(repo_root, set())
    if results is None:
        results = []
    for branch, head_sha, upstream in _gone_local_branches(repo_root):
        if branch in checked_out:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": "upstream gone but branch is checked out",
                }
            )
            continue

        prs, pr_error = github.pr_states(repo_root, branch)
        if prs is None:
            results.append(_deferred(branch, head_sha))
            continue
        if pr_error is not None:
            results.append(
                {
                    "action": "error",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": "upstream gone but PR state could not be verified",
                    "error": pr_error,
                }
            )
            continue
        reason, skip_reason, _closed_pr = _ref_delete_reason(
            repo_root,
            branch=branch,
            prs=prs,
            head_sha=head_sha,
            kind="upstream gone",
            fetch_ok=fetch_ok,
            github=github,
        )
        if skip_reason is not None:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": skip_reason,
                }
            )
            continue
        assert reason is not None
        if not apply:
            results.append(
                {
                    "action": "would_delete",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": reason,
                }
            )
            continue

        # A missing ref in the discovery list is never proof for a deletion.
        exists = _run_git(repo_root, "show-ref", "--verify", "--quiet", upstream)
        if exists.returncode == 0:
            results.append({"action": "skipped", "branch": branch, "head_sha": head_sha,
                            "reason": "upstream returned during cleanup"})
            continue
        if exists.returncode != 1:
            raise RuntimeError(f"cannot verify upstream for {branch}: {_failure(exists)}")
        github.check_origin(repo_root)
        error = _delete_local_branch(
            repo_root,
            branch=branch,
            expected_head=head_sha,
        )
        results.append(_local_deletion_row(branch, head_sha, reason, error))
    return results


def _untracked_local_branches(repo_root: Path) -> list[tuple[str, str]]:
    """Local branches with no remote branch of their own: no upstream, or ``origin/main`` as upstream.

    ``git checkout -b <name> origin/main`` records main as the upstream. That upstream is never
    gone, so without this such a branch would be in neither local pass and stay for good (#3080).
    """
    proc = _run_git(
        repo_root,
        "for-each-ref",
        "refs/heads",
        "--format=%(refname:short)%09%(objectname)%09%(upstream)",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cannot list local branches: {_failure(proc)}")
    untracked: list[tuple[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        branch, head_sha, upstream = parts
        if _is_protected_local_branch(branch):
            continue
        if upstream not in {"", "refs/remotes/origin/main"}:
            continue
        untracked.append((branch, head_sha))
    return untracked


def _query_pr_by_number(
    repo_root: Path,
    number: int,
) -> tuple[list[worktree_git.PullRequestState], str | None]:
    states, rest_error = worktree_git._query_pr_by_number_rest(repo_root, number)
    if rest_error is None:
        return states, None
    try:
        proc = github_client.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--json",
                "number,state,headRefOid,url",
                *(["--repo", repository] if (repository := worktree_git._pr_repository(repo_root)) else []),
            ],
            capture_output=True,
            text=True,
            cwd=repo_root,
            timeout=30,
            fresh=True,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        return [], f"{rest_error}; gh pr view failed: {exc}"
    observation = getattr(proc, "github_result", None)
    if observation is not None and observation.error == "github_rate_limited":
        raise github_client.GitHubRateLimited(observation.reset_at)
    if proc.returncode != 0:
        return [], f"{rest_error}; gh pr view failed: {worktree_git._format_failure(proc)}"
    try:
        item = json_depth.loads(proc.stdout or "{}", max_depth=512)
    except json.JSONDecodeError as exc:
        return [], f"gh pr view returned invalid JSON: {exc}"
    if not isinstance(item, dict):
        return [], "gh pr view returned invalid JSON"
    rows, error = worktree_git._scope_pr_rows([item], worktree_git._pr_repository(repo_root), number=number)
    if error or not rows:
        return [], error
    parsed, error = worktree_git._parse_pr_item(rows[0])
    return ([parsed] if parsed is not None else []), error


def cleanup_untracked_local_branches(
    repo_root: Path,
    *,
    apply: bool,
    fetch_ok: bool = True,
    github: GitHubReads | None = None,
    results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Delete local branches without a remote branch of their own only with containment proof.

    A branch a running task names is kept, and so is every one when that check is unavailable.
    """
    github = github or GitHubReads()
    checked_out = _checked_out_branches(repo_root) | github.kept_branches.get(repo_root, set())
    if results is None:
        results = []
    for branch, head_sha in _untracked_local_branches(repo_root):
        if branch in checked_out:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": "untracked local branch is checked out",
                }
            )
            continue
        prs, pr_error = github.pr_states(repo_root, branch)
        if prs is None:
            results.append(_deferred(branch, head_sha))
            continue
        if pr_error is not None:
            results.append(
                {
                    "action": "error",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": "untracked local PR state could not be verified",
                    "error": pr_error,
                }
            )
            continue
        review_number = _review_checkout_pr_number(branch)
        if review_number is not None:
            extra, extra_error = github.pr_by_number(repo_root, review_number)
            if extra is None:
                results.append(_deferred(branch, head_sha))
                continue
            if extra_error is not None:
                results.append(
                    {
                        "action": "error",
                        "branch": branch,
                        "head_sha": head_sha,
                        "reason": "untracked local PR state could not be verified",
                        "error": extra_error,
                    }
                )
                continue
            prs = [*prs, *extra]
        reason, skip_reason, _closed_pr = _ref_delete_reason(
            repo_root,
            branch=branch,
            prs=prs,
            head_sha=head_sha,
            kind="untracked local",
            fetch_ok=fetch_ok,
            github=github,
        )
        if skip_reason is not None:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": skip_reason,
                }
            )
            continue
        assert reason is not None
        running, running_error = github.running_task_branches(repo_root)
        if running is None or branch in running:
            results.append(
                {
                    "action": "skipped",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": f"untracked local but {running_error or 'a running task names this branch'}",
                }
            )
            continue
        if not apply:
            results.append(
                {
                    "action": "would_delete",
                    "branch": branch,
                    "head_sha": head_sha,
                    "reason": reason,
                }
            )
            continue
        github.check_origin(repo_root)
        error = _delete_local_branch(
            repo_root,
            branch=branch,
            expected_head=head_sha,
        )
        results.append(_local_deletion_row(branch, head_sha, reason, error))
    return results


def _maintenance_limits() -> dict[str, int | float] | None:
    """Read effective cgroup v2 limits, including stricter ancestors."""
    try:
        relative = next(line[3:] for line in SELF_CGROUP.read_text().splitlines() if line.startswith("0::"))
        group = (CGROUP_ROOT / relative.lstrip("/")).resolve()
        root = CGROUP_ROOT.resolve()
        group.relative_to(root)
        values: dict[str, list[int | float]] = {name: [] for name in ("memory", "swap", "tasks", "cpu")}
        while group != root:
            for name, filename in (("memory", "memory.max"), ("swap", "memory.swap.max"), ("tasks", "pids.max")):
                limit = _read_limit(group / filename, "maintenance")
                if isinstance(limit, str):
                    return None
                if limit is not None:
                    values[name].append(limit)
            quota, period = (group / "cpu.max").read_text().split()
            if quota != "max":
                values["cpu"].append(int(quota) / int(period))
            group = group.parent
        if not all(values.values()):
            return None
        limits = {name: min(items) for name, items in values.items()}
        if 0 < limits["memory"] <= GC_MEMORY_MAX and limits["swap"] == 0 and 0 < limits["tasks"] <= 32 and 0 < limits["cpu"] <= 1:
            return limits
    except (OSError, ValueError, StopIteration, ZeroDivisionError):
        pass
    return None


class _GCDeadlineExceeded(TimeoutError):
    pass


def _run_gc(repo_root: Path, lock_fd: int, deadline: float) -> subprocess.CompletedProcess[str]:
    return _bounded_git(
        repo_root, lock_fd, deadline, "-c", "gc.autoDetach=false", "-c", "gc.auto=6700", "-c", "gc.autoPackLimit=50",
        "-c", "pack.threads=1", "-c", "pack.windowMemory=64m", "-c", "pack.deltaCacheSize=64m", "gc", "--auto",
    )


def _bounded_git(
    repo_root: Path, lock_fd: int, deadline: float, *args: str, data: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if time.monotonic() >= deadline:
        raise _GCDeadlineExceeded("maintenance deadline exceeded before Git command")
    command = [GIT, *args]
    proc = subprocess.Popen(
        command, cwd=repo_root, stdin=subprocess.PIPE if data is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=worktree_git.sanitized_git_env(), start_new_session=True, pass_fds=(lock_fd,),
    )
    try:
        stdout, stderr = proc.communicate(input=data, timeout=deadline - time.monotonic())
    except subprocess.TimeoutExpired:
        # Allow Git's signal handlers to remove its locks. Keep Git unreaped
        # during this grace period so its process-group id cannot be reused.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(5)
        # Closed pipes or an exited Git parent do not prove children exited.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            raise _GCDeadlineExceeded("maintenance deadline exceeded; SIGTERM and SIGKILL requested; output pipes remain open") from None
        raise _GCDeadlineExceeded("maintenance deadline exceeded; SIGTERM grace and process-group SIGKILL requested") from None
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _pack_inputs(packs: Path, width: int, *, selective: bool) -> list[str]:
    names = {path.name for path in packs.iterdir()}
    inputs = set()
    for name in names:
        if not (name.endswith(".promisor") or (not selective and name.endswith(".idx"))):
            continue
        stem = name.split(".", 1)[0]
        if not re.fullmatch(rf"pack-[0-9a-f]{{{width}}}\.(promisor|idx)", name):
            raise ValueError("invalid pack name")
        for part in {name, stem + ".idx", stem + ".pack"}:
            if part not in names or not stat.S_ISREG((packs / part).lstat().st_mode):
                raise ValueError("incomplete or nonregular pack")
        inputs.add(stem + ".idx")
    return sorted(inputs)


def _index_pack_count(index: Path) -> int | None:
    # gitformat-pack: a standalone v1 MIDX has no base layers. Git verify alone
    # cannot tell us whether the writer included every requested pack.
    if not stat.S_ISREG(index.lstat().st_mode):
        return None
    with index.open("rb") as stream:
        header = stream.read(12)
    if len(header) != 12 or not header.startswith(b"MIDX\x01") or header[7]:
        return None
    return int.from_bytes(header[8:])


def _index_cpu() -> float:
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + children.ru_utime + children.ru_stime


def _maintain_index(repo: Path, fd: int, deadline: float) -> dict[str, Any]:
    """Prefer existing promisor copies without changing pack membership or fetch policy."""
    mode = os.environ.get("LU_LESSON_MIDX")
    report: dict[str, Any] = {"packs": 0}
    started, cpu = time.monotonic(), _index_cpu()

    def finish(status: str, detail: str | None = None) -> dict[str, Any]:
        return dict(report, status=status, detail=detail, elapsed_seconds=time.monotonic() - started,
                    cpu_seconds=_index_cpu() - cpu)

    def git(*args: str, data: str | None = None) -> str:
        proc = _bounded_git(repo, fd, deadline, *args, data=data)
        if proc.returncode or (args[0] == "multi-pack-index" and proc.stderr):
            raise RuntimeError(f"{args[0]} {args[1]} failed: {_failure(proc)}")
        return proc.stdout.removesuffix("\n")

    try:
        if mode not in {"promisor", "all"}:
            return finish("skipped", "pilot off")
        if repo != default_public_repo().resolve():
            return finish("skipped", "not the product primary")
        if (
            git("config", "--bool", "--default=false", "--get", "remote.origin.promisor") != "true"
            or git("config", "--default=", "--get", "remote.origin.partialclonefilter") != "blob:none"
        ):
            return finish("skipped", "origin is not a blobless promisor")
        slug = worktree_git._parse_github_origin(git("remote", "get-url", "--all", "origin"))
        if not slug or not same_repository("/".join(slug), learn_ukrainian_slug()):
            return finish("skipped", "not the lesson origin")
        if git("config", "--bool", "--default=true", "--get", "core.multiPackIndex") != "true":
            return finish("skipped", "multi-pack index disabled")
        directory, algorithm = git(
            "rev-parse", "--path-format=absolute", "--git-path", "objects/pack", "--show-object-format",
        ).splitlines()
        packs = Path(directory)
        width = {"sha1": 40, "sha256": 64}.get(algorithm)
        if not width or not packs.is_absolute() or not stat.S_ISDIR(packs.lstat().st_mode):
            return finish("skipped", "unsupported pack layout")
        index = packs / "multi-pack-index"
        lock = packs / "multi-pack-index.lock"
        entries = set(packs.iterdir())
        if lock in entries:
            return finish("deferred", "multi-pack index locked")
        if packs / "multi-pack-index.d" in entries or any(p.match("multi-pack-index-*.bitmap") for p in entries):
            return finish("deferred", "review incremental index or bitmap")
        if index in entries and _index_pack_count(index) is None:
            return finish("skipped", "unsupported index layout")

        selective = mode == "promisor"
        report["mode"] = mode
        inputs = _pack_inputs(packs, width, selective=selective)
        report["packs"] = len(inputs)
        if not inputs:
            return finish("skipped", "no eligible packs")
        try:
            if selective:
                git("multi-pack-index", "write", "--stdin-packs", data="".join(name + "\n" for name in inputs))
            else:
                git("multi-pack-index", "write")
        except RuntimeError:
            if lock.exists():
                return finish("deferred", "multi-pack index locked")
            raise
        git("multi-pack-index", "verify")
        if _index_pack_count(index) != len(inputs) or inputs != _pack_inputs(packs, width, selective=selective):
            return finish("failed", "incomplete index or pack snapshot changed")
        if time.monotonic() >= deadline:
            raise _GCDeadlineExceeded("maintenance deadline exceeded during index validation")
        return finish("verified")
    except _GCDeadlineExceeded as exc:
        return finish("timeout", str(exc))
    except (MachineryConfigError, FleetRepoError):
        return finish("skipped", "lesson primary unknown")
    except (OSError, ValueError, RuntimeError) as exc:
        return finish("failed", str(exc))


def _git_maintenance(repo_root: Path, *, apply: bool) -> dict[str, Any]:
    if not apply:
        return {"action": "would_run", "ok": True, "detail": "bounded foreground git gc --auto"}
    try:
        with _GitHygieneLock(repo_root):
            state = worktree_git._common_git_dir(repo_root) / "lu-pre-push-gate"
            state.mkdir(mode=0o700, exist_ok=True)
            fd = os.open(state / "admission.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                # This excludes both serial EX and parallel SH validation, and
                # keeps new validation out through GC and timeout recovery.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                limits = _maintenance_limits()
                if limits is None:
                    return {"action": "refused_unbounded", "ok": False, "detail": "effective cgroup limits unavailable or too loose"}
                automatic_disabled = (
                    _run_git(repo_root, "config", "--get", "gc.auto").stdout.strip() == "0"
                    and _run_git(repo_root, "config", "--bool", "--get", "maintenance.auto").stdout.strip() == "false"
                )
                if not automatic_disabled:
                    return {"action": "refused_automatic", "ok": False, "detail": "ordinary Git requires gc.auto=0 and maintenance.auto=false"}
                before = _run_git(repo_root, "count-objects", "-v")
                deadline = time.monotonic() + GC_DEADLINE_SECONDS
                proc = _run_gc(repo_root, fd, deadline)
                after = _bounded_git(repo_root, fd, deadline, "count-objects", "-v")
                ok = proc.returncode == before.returncode == after.returncode == 0
                result: dict[str, Any] = {
                    "action": "ran", "ok": ok, "limits": limits,
                    "changed": before.stdout != after.stdout if ok else None,
                    "detail": None if ok else _failure(next(p for p in (proc, before, after) if p.returncode)),
                }
                if ok:
                    index = result["index"] = _maintain_index(repo_root, fd, deadline)
                    if index["status"] in {"failed", "timeout"}:
                        result.update(ok=False, detail=index["detail"], action=index["status"])
                return result
            finally:
                os.close(fd)
    except (_GitHygieneBusy, BlockingIOError):
        return {"action": "deferred", "ok": True, "detail": "Git hygiene or validation holds admission"}
    except _GCDeadlineExceeded as exc:
        return {"action": "timeout", "ok": False, "detail": str(exc)}
    except subprocess.TimeoutExpired:
        return {"action": "timeout", "ok": False, "detail": "Git metadata query exceeded its timeout"}
    except (OSError, RuntimeError) as exc:
        return {"action": "error", "ok": False, "detail": f"bounded GC unavailable: {type(exc).__name__}"}


def _maintenance_repo_result(repo_root: Path, *, apply: bool) -> dict[str, Any]:
    result = _empty_repo_result(repo_root)
    result["maintenance"] = _git_maintenance(repo_root, apply=apply)
    if not result["maintenance"]["ok"]:
        result["errors"].append(f"git maintenance failed: {result['maintenance']['detail']}")
    return result


def _registered_paths(repo_root: Path) -> set[Path]:
    return {item.path.resolve() for item in worktree_git.list_git_worktrees(repo_root)}


def find_orphaned_worktree_directories(repo_root: Path) -> list[dict[str, Any]]:
    """Report unregistered checkout-shaped directories without deleting them."""
    worktrees_root = repo_root / ".worktrees"
    if not worktrees_root.is_dir():
        return []
    registered = _registered_paths(repo_root)
    orphans: list[dict[str, Any]] = []
    for directory, child_dirs, files in os.walk(worktrees_root, followlinks=False):
        path = Path(directory)
        if ".git" not in files:
            if len(path.relative_to(worktrees_root).parts) >= 4:
                child_dirs.clear()
            continue
        child_dirs.clear()
        resolved = path.resolve()
        if resolved in registered:
            continue
        git_file = path / ".git"
        try:
            first_line = git_file.read_text(encoding="utf-8").splitlines()[0]
        except (IndexError, OSError) as exc:
            orphans.append(
                {
                    "path": str(resolved),
                    "reason": f"unreadable .git file: {exc}",
                    "gitdir": None,
                }
            )
            continue
        prefix = "gitdir:"
        if not first_line.startswith(prefix):
            reason = "unrecognized .git file"
            gitdir = None
        else:
            target = Path(first_line.removeprefix(prefix).strip())
            if not target.is_absolute():
                target = path / target
            target = target.resolve()
            gitdir = str(target)
            reason = (
                "unregistered worktree with missing gitdir"
                if not target.exists()
                else "unregistered worktree with existing gitdir"
            )
        orphans.append({"path": str(resolved), "reason": reason, "gitdir": gitdir})
    return sorted(orphans, key=lambda item: item["path"])


def _ref_tips(repo_root: Path) -> dict[str, set[str]]:
    """Local and origin tips by branch name, so the archive's pull-request answer includes head-SHA matches."""
    proc = _run_git(repo_root, "for-each-ref", "--format=%(refname)%09%(objectname)", "refs/heads", "refs/remotes/origin")
    if proc.returncode != 0:
        raise RuntimeError(f"cannot list branch tips: {_failure(proc)}")
    tips: dict[str, set[str]] = {}
    for line in (proc.stdout or "").splitlines():
        ref, _tab, sha = line.partition("\t")
        name = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref.removeprefix("refs/remotes/origin/")
        tips.setdefault(name, set()).add(sha)
    return tips


# Archive outcomes the shared Git state refuses for a while (an operation in progress in some
# worktree). They are reported, never counted as errors.
_ARCHIVE_TRANSIENT = "occupation evidence: in-progress operation"


def archive_expired_branches(repo_root: Path, *, apply: bool, github: GitHubReads) -> dict[str, Any]:
    """Run branch_sweep's expired-branch archive on one repository, from this run's bulk pull-request read.

    Only the archive applies: an agent branch with no pull request, worktree or live task whose
    local ref is at least the archive age old is bundled, receipted and then removed locally.
    Every other branch_sweep verdict, its ``delete-*`` classes included, is listed only. A branch
    whose tip is any pull request's head counts as having that pull request, so it is never
    archived as a no-PR branch. Issue-timeline evidence reads stop once the run is degraded.
    """
    if apply:
        github.check_origin(repo_root)
    index, error = github.pull_index(repo_root)
    try:
        tips = _ref_tips(repo_root) if index is not None else {}
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        index, error = None, f"cannot list branch tips ({type(exc).__name__}: {exc})"
    if index is None:
        return {"ok": error == GITHUB_DEFERRED, "action": "deferred" if error == GITHUB_DEFERRED else "error",
                "error": error, "classes": {}, "archived": [], "would_archive": []}

    def pr_lookup(_repo: Path, name: str) -> tuple[list[worktree_git.PullRequestState], str | None]:
        states, _none = index.branch_states(name)
        known = {state.number for state in states}
        for sha in sorted(tips.get(name, ())):
            for pull in index.head_pulls(sha):
                if pull.number not in known:
                    known.add(pull.number)
                    states.append(pull.view(index.repository))
        return states, None

    def protected_lookup(repo: Path) -> set[str]:
        names, protected_error = github.protected_branches(repo)
        if names is None:
            raise RuntimeError(protected_error or "protected-branch state unknown")
        return set(names) | github.kept_branches.get(repo, set())

    def issue_lookup(repo: Path, issue: int) -> tuple[branch_sweep.IssueClosure | None, str | None]:
        if github.degraded():
            return None, GITHUB_DEFERRED
        return branch_sweep._query_issue_closure(repo, issue)

    try:
        decisions = branch_sweep.sweep(
            repo_root, apply=apply, pr_lookup=pr_lookup, protected_lookup=protected_lookup,
            issue_lookup=issue_lookup, archive_only=True,
        )
        failure = None
    except branch_sweep.SweepError as exc:
        decisions, failure = exc.decisions, str(exc)
    archived = [
        {"branch": item.branch, "local_sha": item.local_sha, "reason": item.reason}
        for item in decisions if item.classification == "archive-expired" and item.local_deleted
    ]
    would_archive = [
        {"branch": item.branch, "local_sha": item.local_sha, "reason": item.reason}
        for item in decisions if item.classification == "archive-expired" and not item.local_deleted
    ]
    transient = failure is not None and failure.startswith(_ARCHIVE_TRANSIENT)
    return {
        "ok": failure is None or transient,
        "action": "error" if failure is not None and not transient else ("deferred" if transient else ("applied" if apply else "dry_run")),
        "error": failure,
        "classes": dict(Counter(item.classification for item in decisions)),
        "archived": archived,
        "would_archive": would_archive,
    }


# Receipt-only labels for branch rows, in match order; deletion never reads them.
_ROW_CLASSES = (
    ("head SHA of MERGED PR", "merged_pr_head_sha"),
    ("is not durably on refs/pull", "closed_pr_not_durable"),
    ("head SHA of CLOSED PR", "closed_pr_head_sha"),
    ("exact head of MERGED PR", "merged_pr_by_name"),
    ("exact head of CLOSED PR", "closed_pr_by_name"),
    ("ancestor of origin/main", "main_ancestor"),
    ("contained in MERGED PR", "merged_pr_contains_tip"),
    ("tip is contained in a remote ref", "scratch_contained"),
    ("head of OPEN PR", "open_pr"),
    ("is OPEN", "open_pr"),
    ("checked out", "checked_out"),
    ("state unknown", "guard_unknown"),
    ("running-task check unavailable", "guard_unknown"),
    ("running task", "running_task"),
    ("protected", "protected"),
    ("fetch_failed_no_remote_proof", "fetch_failed"),
    ("no exact merged/closed PR", "no_proof"),
)


def _row_class(row: dict[str, Any]) -> str:
    """``<action>/<class>`` for a branch row: the proof of a deletion, or the refusal that kept it."""
    action = str(row.get("action", "unknown"))
    if action in {"deferred", "error"}:
        return action
    reason = str(row.get("reason") or "")
    if action == "skipped":
        reason = reason.partition(" but ")[2] or reason
    return f"{action}/" + next((label for phrase, label in _ROW_CLASSES if phrase in reason), "other")


def _empty_repo_result(repo_root: Path) -> dict[str, Any]:
    return {
        "repo_root": str(repo_root),
        "fetch": None,
        "fetch_refspecs": None,
        "worktree_prune": None,
        "origin_branches": [],
        "branches": [],
        "maintenance": None,
        "orphans": [],
        "errors": [],
        "reaper_disabled": False,
        "rescue": None,
        "retained": None,
        "unrecorded": [],
        "github_degraded": None,
        "classes": {},
        "archive": None,
    }


def _repo_result_unlocked(repo_root: Path, *, apply: bool, github: GitHubReads | None = None) -> dict[str, Any]:
    result = _empty_repo_result(repo_root)
    github = github or GitHubReads()
    if not (repo_root / ".git").exists():
        result["errors"].append("repository .git metadata is missing")
        return result

    # Self-heal stale per-branch fetch refspecs before fetch (#7121).
    # A configured refspec whose remote head is gone is a hard error, so
    # this must run before the first `git fetch --prune`.
    try:
        refspec_report = fetch_refspecs.reconcile_fetch_refspecs(repo_root, apply=apply)
        result["fetch_refspecs"] = refspec_report
        if not refspec_report.get("ok"):
            result["errors"].append(f"fetch refspec reconcile failed ({refspec_report.get('error')})")
    except Exception as exc:
        result["fetch_refspecs"] = {"ok": False, "error": str(exc)}
        result["errors"].append(f"fetch refspec reconcile failed: {exc}")

    fetch_ok = True
    if apply:
        fetch = _fetch_origin(repo_root)
        fetch_ok = fetch.returncode == 0
        result["fetch"] = {
            "ok": fetch_ok,
            "detail": None if fetch_ok else _failure(fetch),
        }
        if not fetch_ok:
            result["errors"].append(f"fetch failed ({_failure(fetch)}); degraded to local cleanup")

    worktree_prune = _worktree_prune(repo_root, apply=apply)
    result["worktree_prune"] = worktree_prune
    if not worktree_prune["ok"]:
        result["errors"].append("worktree prune failed; cleanup skipped")
        return result

    reaper = os.environ.get("LU_REAPER_DISABLED") != "1"
    try:
        result["unrecorded"] = settle_unrecorded_worktrees(repo_root, apply=apply and reaper)
    except Exception as exc:  # the data-tier checkouts are independent of the task trees
        result["unrecorded"] = [{"worktree_path": None, "action": "error", "error": type(exc).__name__}]
    result["errors"].extend(f"data-tier checkout: {row['error']}" for row in result["unrecorded"] if row.get("error"))

    if apply and reaper:
        result["rescue"] = report_terminal_worktrees(repo_root)
        result["errors"].extend(row["error"] for row in result["rescue"]["tasks"] if row["action"] == "error")

    # Append directly to the receipt so a late refusal cannot erase earlier actions.
    origin_branches, branches = result["origin_branches"], result["branches"]
    try:
        if apply and not reaper:
            result["reaper_disabled"] = True
        else:
            cleanup_stale_origin_branches(repo_root, apply=apply, fetch_ok=fetch_ok, github=github, results=origin_branches)
            if apply:
                if any(row.get("action") == "deleted" for row in origin_branches):
                    try:
                        fetch_refspecs.reconcile_fetch_refspecs(repo_root, apply=True)
                    except Exception as exc:
                        result["errors"].append(f"post-origin fetch refspec reconcile failed: {exc}")
                prune_after = _fetch_origin(repo_root)
                github._ancestors.pop(repo_root, None)
                if prune_after.returncode != 0:
                    result["errors"].append(f"post-origin prune failed ({_failure(prune_after)})")
            cleanup_gone_local_branches(repo_root, apply=apply, fetch_ok=fetch_ok, github=github, results=branches)
            cleanup_untracked_local_branches(repo_root, apply=apply, fetch_ok=fetch_ok, github=github, results=branches)
            # After the proven deletions, so an archive never bundles a branch they already removed.
            result["archive"] = archive_expired_branches(repo_root, apply=apply, github=github)
            if not result["archive"]["ok"]:
                result["errors"].append(f"branch archive failed: {result['archive']['error']}")
    except github_client.GitHubRateLimited:
        raise
    except RuntimeError as exc:
        result["errors"].append(str(exc))
        return result
    finally:
        result["github_degraded"] = github.refusal
        result["classes"] = dict(
            Counter(f"origin:{_row_class(row)}" for row in origin_branches)
            + Counter(f"local:{_row_class(row)}" for row in branches)
        )
        result["errors"].extend(
            f"origin/{row['branch']}: {row.get('error') or row['reason']}"
            for row in origin_branches
            if row["action"] == "error"
        )
        result["errors"].extend(
            f"{row['branch']}: {row.get('error') or row['reason']}" for row in branches if row["action"] == "error"
        )
    try:
        result["orphans"] = find_orphaned_worktree_directories(repo_root)
        result["maintenance"] = {"action": "scheduled_separately", "ok": True, "detail": None}
        # These three scans have host roots, independent of the checkout. Record
        # one successful pass per run and mode. On error the next repo retries.
        if apply in github.host_sweeps_done:
            return result
        prior_errors = len(result["errors"])
        if apply:
            try:
                sweep_res = sweep_review_temp_orphans()
                result["review_temp_sweep"] = sweep_res
                if sweep_res.get("errors"):
                    result["errors"].append(f"review temp sweep encountered {sweep_res['errors']} error(s)")
            except Exception as exc:
                result["errors"].append(f"review temp sweep failed: {exc}")
        try:
            leak_res = sweep_tmp_leaks(apply=apply)
            result["tmp_leak_sweep"] = {
                "roots_reaped": leak_res.get("roots_reaped", 0),
                "bytes_freed": leak_res.get("bytes_freed", 0),
                "candidates": leak_res.get("candidates", 0),
                "skipped_live": leak_res.get("skipped_live", 0),
                "inventory_only": leak_res.get("inventory_only", 0),
                "inventory_bytes": leak_res.get("inventory_bytes", 0),
                "errors": leak_res.get("errors", 0),
                "disk_pressure": leak_res.get("disk_pressure"),
            }
            if leak_res.get("errors"):
                result["errors"].append(f"tmp leak sweep encountered {leak_res['errors']} error(s)")
        except Exception as exc:
            result["errors"].append(f"tmp leak sweep failed: {exc}")
        # #8738: recover scratch leases whose owners and child groups are provably dead.
        # Release cuts (#2165) use the same lease under the configured state root.
        try:
            fleet_scratch = resolve_scratch_root().resolve()
            durable_state = configured_state_root()
            roots = [fleet_scratch]
            if durable_state is not None and durable_state.resolve() != fleet_scratch:
                roots.append(durable_state)
            recoveries = [recover_task_scratch(apply=apply, root=root) for root in roots]
            totals = {
                field: sum(recovery.get(field, 0) for recovery in recoveries)
                for field in ("candidates", "reaped", "bytes_freed", "preserved", "errors")
            }
            reasons: Counter[str] = Counter()
            for recovery in recoveries:
                reasons.update(recovery.get("preserved_by_reason", {}))
            result["task_scratch_recovery"] = {
                **totals,
                "preserved_by_reason": dict(reasons),
                "disk_pressure": any(recovery.get("disk_pressure") for recovery in recoveries),
            }
            if totals["errors"]:
                result["errors"].append(f"task scratch recovery encountered {totals['errors']} error(s)")
        except Exception as exc:
            result["errors"].append(f"task scratch recovery failed: {exc}")
        if len(result["errors"]) == prior_errors:
            github.host_sweeps_done.add(apply)
    except github_client.GitHubRateLimited:
        raise
    except RuntimeError as exc:
        result["errors"].append(str(exc))
    return result


def _repo_result(repo_root: Path, *, apply: bool, github: GitHubReads | None = None) -> dict[str, Any]:
    if not (repo_root / ".git").exists():
        return _repo_result_unlocked(repo_root, apply=apply, github=github)
    try:
        with _GitHygieneLock(repo_root):
            return _repo_result_unlocked(repo_root, apply=apply, github=github)
    except github_client.GitHubRateLimited:
        raise
    except RuntimeError as exc:
        result = _empty_repo_result(repo_root)
        result["errors"].append(str(exc))
        return result


@branch_sweep.shared_task_reads()
def build_receipt(
    repo_roots: list[Path],
    *,
    apply: bool,
    observed_at: str | None = None,
    git_maintenance: bool = False,
) -> dict[str, Any]:
    timestamp = observed_at or utc_now()
    retained: dict[str, Any] | None = None
    github: GitHubReads | None = None
    if git_maintenance:
        repositories = [_maintenance_repo_result(path.resolve(), apply=apply) for path in repo_roots]
    else:
        github = GitHubReads()  # one degraded mode for the whole run
        # A Git operation on one checkout must not gate settlement for the whole fleet.
        try:
            retained = settle_terminal_worktrees(apply=apply and os.environ.get("LU_REAPER_DISABLED") != "1",
                                                 github=github)
        except Exception as exc:
            retained = {"complete": False, "error": f"retained worktree scan failed ({type(exc).__name__})",
                        "unreadable": [], "trees": []}
        repositories = [_repo_result(path.resolve(), apply=apply, github=github) for path in repo_roots]
        # Keep the existing private receipt shape. The retained rows span the fleet.
        if repositories:
            repositories[0]["retained"] = retained
            if retained["error"]:
                repositories[0]["errors"].append(retained["error"])
    errors = sum(len(repository["errors"]) for repository in repositories)
    if not repositories and retained and retained["error"]:
        errors += 1
    orphans = sum(len(repository["orphans"]) for repository in repositories)
    origin_branches_deleted = sum(
        1 for repository in repositories for row in repository.get("origin_branches", []) if row["action"] == "deleted"
    )
    branches_deleted = (
        sum(1 for repository in repositories for row in repository["branches"] if row["action"] == "deleted")
        + origin_branches_deleted
    )
    review_temp_reaped = sum(
        repository.get("review_temp_sweep", {}).get("roots_reaped", 0)
        for repository in repositories
        if repository.get("review_temp_sweep")
    )
    review_temp_bytes_freed = sum(
        repository.get("review_temp_sweep", {}).get("bytes_freed", 0)
        for repository in repositories
        if repository.get("review_temp_sweep")
    )
    task_scratch_reaped = sum(
        (repository.get("task_scratch_recovery") or {}).get("reaped", 0) for repository in repositories
    )
    task_scratch_bytes_freed = sum(
        (repository.get("task_scratch_recovery") or {}).get("bytes_freed", 0) for repository in repositories
    )
    task_scratch_preserved = sum(
        (repository.get("task_scratch_recovery") or {}).get("preserved", 0) for repository in repositories
    )
    # Per-tree reasons stay in this private receipt; the summary carries counts only.
    retained_trees = retained["trees"] if retained else []
    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": timestamp,
        "mode": "apply" if apply else "dry_run",
        "summary": {
            "repositories": len(repositories),
            "branches_deleted": branches_deleted,
            "origin_branches_deleted": origin_branches_deleted,
            "orphans_reported": orphans,
            "errors": errors,
            "review_temp_reaped": review_temp_reaped,
            "review_temp_bytes_freed": review_temp_bytes_freed,
            "task_scratch_reaped": task_scratch_reaped,
            "task_scratch_bytes_freed": task_scratch_bytes_freed,
            "task_scratch_preserved": task_scratch_preserved,
            "retained_count": len(retained_trees),
            "interrupted_would_remove": sum(bool(tree.get("would_remove")) for tree in retained_trees),
            "retained_safety_stops": sum(tree["safety_stop"] for tree in retained_trees),
            # False when no scan ran or one was incomplete: retention history must not be cleared from it.
            "retained_complete": bool(retained and retained["complete"]),
            "github_degraded": bool(github and github.degraded()),
            "branches_deferred": sum(
                row["action"] == "deferred"
                for repository in repositories
                for row in (*repository.get("branches", []), *repository.get("origin_branches", []))
            ),
            "branches_archived": sum(
                len((repository.get("archive") or {}).get("archived") or []) for repository in repositories
            ),
        },
        "repositories": repositories,
    }


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException as exc:
        try:
            temporary.unlink(missing_ok=True)
        except BaseException as cleanup_exc:
            text = f"{type(cleanup_exc).__name__}: {cleanup_exc}"[:300]
            logging.getLogger(__name__).warning("atomic write cleanup failed: %s", text)
            try:
                exc.add_note(f"atomic write cleanup failed: {text}")
            except BaseException as again:
                logging.getLogger(__name__).warning(
                    "atomic write cleanup failed: %s",
                    f"{type(again).__name__}: {again}"[:300],
                )
        raise


def ensure_private_directory(path: Path) -> None:
    """Create every missing directory component with owner-only permissions."""
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        os.chmod(directory, 0o700)
    os.chmod(path, 0o700)


def write_receipt(receipt: dict[str, Any], receipt_dir: Path) -> Path:
    content = json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(content).hexdigest()[:12]
    timestamp = str(receipt["observed_at"]).replace(":", "").replace("-", "")
    destination = receipt_dir / f"{timestamp}-{digest}.json"
    ensure_private_directory(receipt_dir)
    atomic_write(destination, content)
    return destination


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples:
  .venv/bin/python {_PACKAGE_DIR}/scheduled_worktree_cleanup.py
  .venv/bin/python {_PACKAGE_DIR}/scheduled_worktree_cleanup.py --repo-root . --apply
  .venv/bin/python {_PACKAGE_DIR}/scheduled_worktree_cleanup.py --fleet-repos --receipt-dir <receipts-dir>
  .venv/bin/python {_PACKAGE_DIR}/scheduled_worktree_cleanup.py --git-maintenance --apply
Outputs:
  Private JSON receipt and aggregate JSON on stdout. Dry-run is the default.
  --apply deletes proven-merged branches and refs, snapshots and proven-ended Claude scratch.
  A branch whose tip is a merged pull request's head is deleted whatever its name; a closed one's
  only while refs/pull/<N>/head holds it and its issues are closed or a merged PR supersedes it.
  Expired no-PR agent branches are archived as bundles (branch_sweep), never plainly deleted.
  Large batch_state files are reported for their owners; they are never auto-deleted.
  --git-maintenance runs GC and optional indexing under verified cgroup limits and validation admission.
Exit codes:
  0 report written without errors; 1 cleanup errors; 2 invalid arguments.
Related:
  docs/runbooks/worktree-cleanup.md; #8783; thread_handoff.py
""",
    )
    parser.add_argument(
        "--repo-root",
        action="append",
        type=Path,
        default=None,
        help=(
            "Repository root to sweep. Repeatable; default: the product checkout (LU_PRODUCT_ROOT) and the "
            "fleet registry's infra-private checkout under the repositories root (LU_REPOS_ROOT), with the "
            "batch_state and rollover sweeps on the state root in place of the product checkout. Example: ."
        ),
    )
    parser.add_argument(
        "--fleet-repos",
        action="store_true",
        help=(
            "Also sweep every fleet_repos.yaml repository with a checkout on this host (the product checkout, "
            "then <repositories root>/<local_name>), plus a Git-backed state root. Default: only --repo-root, "
            "or the built-in default set. Example: --repo-root <product checkout> --fleet-repos --apply"
        ),
    )
    parser.add_argument(
        "--git-maintenance", action="store_true",
        help="Run bounded GC and optional indexing, without other hygiene. Default: hourly hygiene without GC.",
    )
    parser.add_argument("--apply", action="store_true", help="Apply safe cleanup candidates. Default: dry-run.")
    parser.add_argument("--task-storage-only", action="store_true", help="Preview task inbox notices without cleanup or publication.")
    parser.add_argument(
        "--receipt-dir",
        type=Path,
        default=default_state_dir() / "receipts" / "v2",
        help="Private receipt directory. Default: configured hygiene state receipts/v2. Example: <receipts-dir>",
    )
    parser.add_argument(
        "--alert-state-dir",
        type=Path,
        default=default_state_dir() / "disk-watermark",
        help="Change-only disk watermark alert state. Default: configured hygiene state disk-watermark. "
        "Example: <alert-state-dir>",
    )
    return parser


def _apply_error_counts(row: dict[str, Any]) -> dict[str, int]:
    """Count apply-time ``error`` rows by errno name. Dry-run rows are not errors."""
    apply = row.get("apply")
    if not isinstance(apply, dict):
        return {}
    counts: dict[str, int] = {}
    for selected in apply.get("selected") or []:
        if not isinstance(selected, dict) or selected.get("action") != "error":
            continue
        key = selected.get("error")
        if not isinstance(key, str) or not key:
            key = "OSError"
        counts[key] = counts.get(key, 0) + 1
    return counts


def build_public_summary(
    receipt: dict[str, Any],
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    summary = receipt.get("summary", {})
    repos_summary: dict[str, Any] = {}
    for repo_dict in receipt.get("repositories", []):
        raw_root = repo_dict.get("repo_root", "")
        repo_name = Path(raw_root).name if raw_root else "unknown"
        repos_summary[repo_name] = {
            "orphans_reported": len(repo_dict.get("orphans", [])),
            "maintenance": {
                key: value for key, value in (repo_dict.get("maintenance") or {}).items()
                if key in {"action", "ok", "changed", "limits"}
            },
            "errors": len(repo_dict.get("errors", [])),
            "rescue_candidates": ((repo_dict.get("rescue") or {}).get("summary") or {}).get("candidate", 0),
            "branches_deleted": (
                sum(1 for row in repo_dict.get("branches", []) if row.get("action") == "deleted")
                + sum(1 for row in repo_dict.get("origin_branches", []) if row.get("action") == "deleted")
            ),
            "branches_archived": len((repo_dict.get("archive") or {}).get("archived") or []),
        }

    public_payload: dict[str, Any] = {
        "schema_version": receipt.get("schema_version", SCHEMA_VERSION),
        "observed_at": receipt.get("observed_at"),
        "mode": receipt.get("mode"),
        "summary": {
            "repositories": summary.get("repositories", len(repos_summary)),
            "branches_deleted": summary.get("branches_deleted", 0),
            "origin_branches_deleted": summary.get("origin_branches_deleted", 0),
            "orphans_reported": summary.get("orphans_reported", 0),
            "errors": summary.get("errors", 0),
            "review_temp_reaped": summary.get("review_temp_reaped", 0),
            "review_temp_bytes_freed": summary.get("review_temp_bytes_freed", 0),
            "task_scratch_reaped": summary.get("task_scratch_reaped", 0),
            "task_scratch_bytes_freed": summary.get("task_scratch_bytes_freed", 0),
            "task_scratch_preserved": summary.get("task_scratch_preserved", 0),
            "retained_count": summary.get("retained_count", 0),
            "interrupted_would_remove": summary.get("interrupted_would_remove"),
            "retained_safety_stops": summary.get("retained_safety_stops", 0),
            "retained_complete": summary.get("retained_complete", False),
            "github_degraded": summary.get("github_degraded", False),
            "branches_deferred": summary.get("branches_deferred", 0),
            "branches_archived": summary.get("branches_archived", 0),
        },
        "repositories": repos_summary,
    }
    if "home_session_retention" in receipt:
        public_payload["home_session_retention"] = receipt["home_session_retention"]
    if "session_transcripts" in receipt:
        public_payload["session_transcripts"] = receipt["session_transcripts"]
    if "claude_session_scratch" in receipt:
        public_payload["claude_session_scratch"] = receipt["claude_session_scratch"]["summary"]
    if "kept_runs" in receipt:
        public_payload["kept_runs"] = receipt["kept_runs"]
    if "task_storage" in receipt:
        ts = receipt["task_storage"]
        public_payload["task_storage"] = {
            "limit_bytes": ts.get("limit_bytes"), "running_tasks": len(ts.get("tasks", [])), "overruns": len(ts.get("overruns", [])),
            "incomplete": len(ts.get("incomplete_tasks", [])), "complete": bool(ts.get("complete", False)), "alert_errors": (receipt.get("task_storage_alert") or {}).get("errors", 0),
        }
    if "batch_state_retention" in receipt:
        public_payload["batch_state_retention"] = [
            {
                "mode": (row.get("apply") or row.get("dry_run") or {}).get("mode"),
                "reclaimable_bytes": (row.get("dry_run") or {}).get("totals", {}).get("reclaimable_bytes", 0),
                "selected": len((row.get("dry_run") or {}).get("selected", [])),
                "allowlist": (row.get("dry_run") or {}).get("allowlist"),
                "errors": _apply_error_counts(row),
                **(
                    {
                        "one_off_artifacts": len(row["dry_run"]["one_off_artifacts"]),
                        "one_off_bytes": sum(item["bytes"] for item in row["dry_run"]["one_off_artifacts"]),
                    }
                    if "one_off_artifacts" in (row.get("dry_run") or {})
                    else {}
                ),
            }
            for row in receipt["batch_state_retention"]
        ]
    if receipt_path is not None:
        public_payload["receipt_id"] = Path(receipt_path).name
    return public_payload


def batch_state_retention_reports(repo_roots: list[Path], *, apply: bool) -> list[dict[str, Any]]:
    """Report snapshots and sweep expired JUnit attempts when applying.

    The nightly task-family pass owns scheduled snapshot writes.
    """
    from lu_machinery.maintenance import task_log_retention
    from lu_machinery.maintenance.batch_state_retention import plan_retention

    reports: list[dict[str, Any]] = []
    # Only the private inventory needs whole-tree sizes. Selection and all
    # reclaimable-byte figures stay hourly, including the actual JUnit pass.
    measure_sizes = datetime.fromisoformat(utc_now()).hour == task_log_retention.DEFAULT_NIGHTLY_HOUR_UTC
    for repo_root in repo_roots:
        batch_state = state_paths.batch_state_dir(Path(repo_root))
        try:
            info = batch_state.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            continue
        dry = plan_retention(batch_state, apply=False, measure_sizes=measure_sizes)
        entry: dict[str, Any] = {"dry_run": dry}
        if apply:
            entry["apply"] = plan_retention(batch_state, apply=True, apply_snapshots=False, measure_sizes=measure_sizes)
        reports.append(entry)
    return reports


TASK_STORAGE_ALERT_STATE_NAME = "task-storage-overrun-alert.json"
TASK_INBOX_STATE_NAME = "task-storage-inbox.json"


def kept_runs_report(tasks: Path, *, apply: bool, now: float) -> dict[str, Any]:
    """Only totals leave the private retry journal. Fleet deduplicates a crash after publish."""
    from lu_machinery.dispatcher import placement

    index = placement.ChargeIndex(placement.state_directory(tasks))
    count = size = unknown = errors = 0
    for path in index.root.glob("*/*.kept"):
        try:
            with placement.task_state_lock(path):
                row = placement._read_json(path)
                count += 1
                size += row.get("bytes", 0)
                unknown += int("bytes" not in row)
                if apply and now - row["since"] > 86400 and not row.get("sent"):
                    root = state_root()
                    owner = disk_watermark_alert.resolve_hygiene_owner(root)
                    if not owner.active_hygiene_owner:
                        errors += 1
                        continue
                    body = (f"Placed run {row['task']} retained over 24 hours, "
                            f"{row.get('bytes', 'unknown')} bytes, reason {row['reason']}.")
                    disk_watermark_alert.fleet_comms_publisher(root)(
                        body, f"lu-kept-run-{row['h']}", (owner.recipient,))
                    placement._write_json(path, dict(row, sent=True), root=index.durable_root)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, KeyError, backup_failure_alert.AlertError, MachineryConfigError):
            errors += 1
    return {"count": count, "gb": size / 1e9, "unknown_sizes": unknown, "errors": errors}


def task_storage_report(*, tasks_root: Path | None = None, hands_root: Path | None = None, limit_bytes: int | None = None) -> dict[str, Any]:
    """Measure running tasks' scratch, artifacts and logs on this host without mutating live files."""
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.dispatcher import scratch
    try:
        return scratch.measure_running_tasks(tasks_root=tasks_root or tasks_dir(), hands_root=hands_root or (state_root() / "hands"), limit_bytes=limit_bytes)
    except (ValueError, OSError) as exc:
        return {"limit_bytes": None, "host": None, "complete": False, "errors": [f"task_storage_unavailable:{type(exc).__name__}"], "tasks": [], "overruns": [], "incomplete_tasks": []}


def _task_storage_alert_message(report: dict[str, Any], overruns: list[dict[str, Any]], now: str, owner: disk_watermark_alert.OwnerRoute, recipients: tuple[str, ...]) -> str:
    mib = lambda v: f"{v / 1048576.0:.1f} MiB"  # noqa: E731
    host, limit = report.get("host") or "local", int(report.get("limit_bytes") or 0)
    who = owner.recipient if owner.active_hygiene_owner else f"{owner.recipient} (fallback: {owner.reason})"
    lines = [f"[{backup_failure_alert.SENDER}] Running task storage overrun on host {host} at {now} (limit {mib(limit)} / {limit} B).", f"Owner: {who} | Routed to: {', '.join(recipients)}"]
    for r in overruns:
        sh = f"; shared excluded: {mib(r['shared_bytes'])}" if r.get("shared_bytes") else ""
        inc = f"; INCOMPLETE: {', '.join(r['incomplete'])} (lower bound)" if r.get("incomplete") else ""
        lines.append(f"- {r['task_id']} ({r['source']}, {r['status']}): {mib(r['total_bytes'])} ({r['total_bytes']} B) > {mib(limit)}; scratch={mib(r['scratch_bytes'])} artifacts={mib(r['artifacts_bytes'])} logs={mib(r['logs_bytes'])} (largest: {r['largest_category']}{sh}){inc}")
    if other := [r["task_id"] for r in report.get("incomplete_tasks", []) if not r.get("over_limit") and isinstance(r.get("task_id"), str)]:
        lines.append(f"Note: {len(other)} other running task(s) had incomplete measurements: {', '.join(other)}.")
    lines.append(f"Act: `python -m lu_machinery.dispatch status {overruns[0]['task_id']}` or `cancel {overruns[0]['task_id']}`. Live output and recovery are untouched. Change-only until usage drops below the limit.")
    return "\n".join(lines) + "\n"


def _storage_key(row: dict[str, Any]) -> str:
    return f"{row['task_id']}:{row.get('run_nonce') or ''}"


def _read_notices(path: Path) -> dict[str, Any]:
    try:
        state = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=8)  # not-a-parameter: bounds the fixed inbox record format
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or any(
        not isinstance(v, dict) or not isinstance(n := v.get("total_bytes"), int) or isinstance(n, bool) or n <= 0
        or disk_watermark_alert._parse_utc(v.get("since_utc")) is None
        or ("pending" in v and not (isinstance(v["pending"], list) and len(v["pending"]) == 2
                                    and all(isinstance(s, str) and s for s in v["pending"])))
        for v in state.values()
    ):
        raise ValueError("invalid task inbox state")
    return state


def _due_notices(report: dict[str, Any], notices: dict[str, Any], stamp: str) -> list[dict[str, Any]]:
    due = []
    for row in report["overruns"]:
        last = notices.get(_storage_key(row), {})
        since = disk_watermark_alert._parse_utc(last.get("since_utc"))
        if ("pending" in last or since is None or row["total_bytes"] >= 2 * last["total_bytes"]
                or (datetime.fromisoformat(stamp) - since).total_seconds() >= 3 * 3600):  # not-a-parameter: fixed reminder contract in #3198 AC-2
            due.append(row)
    return due


def _notify_tasks(path: Path, report: dict[str, Any], stamp: str, send: disk_watermark_alert.RecipientPublisher) -> list[str]:
    # Freeze each retry independently so one unavailable inbox cannot block the others.
    with backup_failure_alert.state_lock(path):
        state = _read_notices(path)
        keep = {_storage_key(r) for r in report["overruns"] + report.get("incomplete_tasks", [])}
        notices = {k: dict(v) for k, v in state.items() if report.get("errors") or k in keep}
        failed = []
        for row in _due_notices(report, notices, stamp):
            key, tid = _storage_key(row), row["task_id"]
            if "pending" not in notices.get(key, {}):
                size, limit = row["total_bytes"], report["limit_bytes"]
                folders = json.dumps(row.get("folders", []), ensure_ascii=False)
                bound = "at least " if row.get("incomplete") else ""
                message = (f"Task {tid} uses {bound}{size} bytes (limit {limit} bytes). Largest subfolders: {folders}. "
                           "Delete finished copies. For variants, copy with hard links and write changed files as new files.")
                notices[key] = {"total_bytes": size, "since_utc": stamp, "pending": [message, f"lu-task-storage:{uuid4().hex}"]}
                backup_failure_alert.write_state(path, notices)
            message, token = notices[key]["pending"]
            try:
                send(message, token, (tid,))
            except (backup_failure_alert.AlertError, OSError):
                failed.append(tid)
            else:
                del notices[key]["pending"]
                notices[key]["since_utc"] = stamp
        if notices != state:
            backup_failure_alert.write_state(path, notices) if notices else backup_failure_alert.clear_state(path)
        return failed


def task_storage_alert_report(state_dir: Path, report: dict[str, Any], *, project_root: Path | None = None, owner_resolver: Callable[[], disk_watermark_alert.OwnerRoute] | None = None, publish_to: disk_watermark_alert.RecipientPublisher | None = None, now: str | None = None) -> dict[str, Any]:
    root = project_root or state_root()
    send = publish_to or disk_watermark_alert.fleet_comms_publisher(root)
    stamp = now or backup_failure_alert.utc_now()
    result = _owner_storage_alert(state_dir, report, root, owner_resolver, send, stamp)
    try:
        failed = _notify_tasks(state_dir / TASK_INBOX_STATE_NAME, report, stamp, send)
    except (OSError, ValueError, RecursionError):
        failed = [r["task_id"] for r in report["overruns"]]
        result["detail"] += "; task inbox state unavailable"
        result["errors"] += 1
    if failed:
        result["errors"] += 1
        result["detail"] += f"; task inbox delivery unverified for {', '.join(failed)}"
    return result


def _owner_storage_alert(state_dir: Path, report: dict[str, Any], root: Path, owner_resolver: Callable[[], disk_watermark_alert.OwnerRoute] | None, send: disk_watermark_alert.RecipientPublisher, stamp: str) -> dict[str, Any]:
    """Send a change-only actionable Fleet Comms overrun report to the active hygiene owner (#3198 AC-03)."""
    state_path = state_dir / TASK_STORAGE_ALERT_STATE_NAME
    try:
        with backup_failure_alert.state_lock(state_path):
            disk_watermark_alert._finish_pending(state_path, send)
            raw = backup_failure_alert.read_state(state_path).get("reported")
            reported: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
            overruns = [r for r in report.get("overruns", []) if isinstance(r, dict) and isinstance(r.get("task_id"), str)]
            key_for = _storage_key
            keep_keys = {key_for(r) for r in overruns} | {key_for(r) for r in report.get("incomplete_tasks", []) if isinstance(r, dict) and isinstance(r.get("task_id"), str)}
            kept = dict(reported) if report.get("errors") else {k: v for k, v in reported.items() if k in keep_keys}
            if not (new_overruns := [r for r in overruns if key_for(r) not in kept]):
                if kept != reported:
                    backup_failure_alert.write_state(state_path, {"reported": kept}) if kept else backup_failure_alert.clear_state(state_path)
                return {"detail": "no new running task storage overruns", "errors": 0, "reported": 0, "active_overruns": len(overruns), "recipients": []}
            owner = owner_resolver() if owner_resolver is not None else disk_watermark_alert.resolve_hygiene_owner(root)
            recips = (owner.recipient,)
            next_rep = {**kept, **{key_for(r): {"since_utc": stamp, "total_bytes": r["total_bytes"]} for r in new_overruns}}
            delivered = disk_watermark_alert._publish_transition(state_path, send, _task_storage_alert_message(report, new_overruns, stamp, owner, recips), f"lu-task-storage-overrun:{uuid4().hex}", {"reported": next_rep, "recipients": list(recips)}, recips)
            return {"detail": f"reported {len(new_overruns)} running task storage overrun(s) to {', '.join(delivered)}", "errors": 0, "reported": len(new_overruns), "active_overruns": len(overruns), "recipients": list(delivered)}
    except (ValueError, backup_failure_alert.AlertError, OSError) as exc:
        detail = "state I/O failed; retry retains the publication identity" if isinstance(exc, OSError) else str(exc)
        return {"detail": f"task storage alert failed: {detail}", "errors": 1, "reported": 0, "active_overruns": len(report.get("overruns", [])), "recipients": []}


def disk_watermark_alert_report(state_dir: Path) -> dict[str, Any]:
    """Run the once-per-crossing cto alert; a failure is reported as an error, never raised (#10871)."""
    try:
        return {"detail": disk_watermark_alert.check_and_alert(state_dir, state_root()), "errors": 0}
    except (ValueError, backup_failure_alert.AlertError, OSError) as exc:
        detail = "state I/O failed; retry retains the publication identity" if isinstance(exc, OSError) else str(exc)
        return {"detail": f"disk watermark alert failed: {detail}", "errors": 1}


@github_client.timer
def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.task_storage_only:
        if args.apply or args.git_maintenance:
            parser.error("--task-storage-only is a read-only preview")
        report = task_storage_report()
        try:
            notices = _read_notices(args.alert_state_dir.expanduser() / TASK_INBOX_STATE_NAME)
        except (OSError, ValueError, RecursionError):
            parser.error("task inbox state unavailable")
        due = _due_notices(report, notices, backup_failure_alert.utc_now())
        print(json.dumps({"would_notify": [r["task_id"] for r in due], "complete": report["complete"]}))
        return 0 if report["complete"] else 1
    fleet_missing: list[str] | None = None
    try:
        if args.fleet_repos:
            fleet, fleet_missing = fleet_repo_roots()
            listed = _unique_roots([*(args.repo_root or []), *fleet])
            state = git_backed_state_root(*listed)
            repo_roots = [*listed[:1], *([state] if state is not None else []), *listed[1:]]
        elif args.repo_root:
            repo_roots = args.repo_root
        else:
            public = default_public_repo()
            private = default_private_repo()
            state = git_backed_state_root(public, private)
            repo_roots = [public, *([state] if state is not None else []), private]
            # batch_state/ and .agent/ live under the state root, which a detached plane keeps apart
            # from the product checkout.
        state_roots = [state_root()]
    except (MachineryConfigError, FleetRepoError, OSError) as exc:
        parser.error(str(exc))
    receipt = build_receipt(repo_roots, apply=bool(args.apply), **({"git_maintenance": True} if args.git_maintenance else {}))
    if fleet_missing is not None:
        receipt["fleet_repos_without_checkout"] = fleet_missing
    if args.git_maintenance:
        receipt_path = write_receipt(receipt, args.receipt_dir.expanduser().resolve())
        print(json.dumps(build_public_summary(receipt, receipt_path), ensure_ascii=False, sort_keys=True))
        return 1 if receipt["summary"]["errors"] else 0
    home_session_retention = home_session_retention_check.build_report()
    receipt["home_session_retention"] = home_session_retention
    receipt["batch_state_retention"] = batch_state_retention_reports(state_roots, apply=bool(args.apply))
    receipt["claude_session_scratch"] = sweep_sessions(
        rollover_roots=[Path(root) / ".agent/thread-rollovers/claude" for root in state_roots],
        apply=bool(args.apply),
    )
    receipt["summary"]["errors"] += receipt["claude_session_scratch"]["summary"]["errors"]
    if os.environ.get("LU_SESSION_TRANSCRIPT_COMPRESS") == "1":
        from lu_machinery.maintenance import session_transcripts

        try:
            receipt["session_transcripts"] = session_transcripts.sweep(apply=bool(args.apply))
        except (OSError, MachineryConfigError):
            receipt["session_transcripts"] = {"errors": 1}
        receipt["summary"]["errors"] += receipt["session_transcripts"]["errors"]
    from lu_machinery.common.task_store_paths import tasks_dir

    receipt["kept_runs"] = kept_runs_report(tasks_dir(), apply=bool(args.apply), now=time.time())
    receipt["summary"]["errors"] += receipt["kept_runs"]["errors"]
    receipt["task_storage"] = task_storage_report()
    receipt["summary"]["errors"] += len(receipt["task_storage"].get("errors", []))
    if args.apply:
        receipt["task_storage_alert"] = task_storage_alert_report(args.alert_state_dir.expanduser(), receipt["task_storage"])
        receipt["summary"]["errors"] += receipt["task_storage_alert"]["errors"]
        if receipt["task_storage_alert"]["errors"]:
            sys.stderr.write(f"{receipt['task_storage_alert']['detail']}\n")
        receipt["disk_watermark_alert"] = disk_watermark_alert_report(args.alert_state_dir.expanduser())
        receipt["summary"]["errors"] += receipt["disk_watermark_alert"]["errors"]
        if receipt["disk_watermark_alert"]["errors"]:
            sys.stderr.write(f"{receipt['disk_watermark_alert']['detail']}\n")
    for line in home_session_retention_check.warning_lines(home_session_retention):
        sys.stderr.write(f"{line}\n")
    receipt_path = write_receipt(receipt, args.receipt_dir.expanduser().resolve())
    public_summary = build_public_summary(receipt, receipt_path)
    print(json.dumps(public_summary, ensure_ascii=False, sort_keys=True))
    return 1 if receipt["summary"]["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
