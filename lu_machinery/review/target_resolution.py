"""Deterministic review-target selection.

Four explicit modes — ``local`` / ``commit`` / ``branch`` / ``pr`` — chosen
by the caller, never inferred from working-tree state. This matters because
a clean working tree under ``local`` mode must never be read as proof that a
commit or PR was reviewed: each mode records its own base/head SHAs so a
report can't conflate "nothing uncommitted right now" with "the committed
change was reviewed."

Resolution never mutates repository or remote state. PR-mode resolution may
``git fetch`` the two SHAs it needs (read-only), but never pushes — a target
that only exists on the remote is a reason to fetch, not to push a local
branch just so a diff exists.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from lu_machinery.common import github_client, json_depth
from lu_machinery.common.commit_id import COMMIT_ID
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import main_checkout_root
from lu_machinery.orchestration.fleet_repos import (
    FleetRepoError,
    MissingFleetCheckout,
    canonical_repo_key,
    load_fleet_repos,
    require_active_slug,
    resolve_active_fleet_repo,
    resolve_fleet_repo,
    resolve_fleet_repo_by_slug,
)

TEST_DIR_MARKERS = ("tests/", "__tests__/", "test/")
TEST_FILE_PREFIXES = ("test_",)
TEST_FILE_SUFFIXES = (
    "_test.py",
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.jsx",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.jsx",
)


class TargetResolutionError(RuntimeError):
    """A review target could not be resolved deterministically."""


class MissingReviewCommit(TargetResolutionError):
    """The review target's commit object is not in the checkout.

    Raised only for that object. A wrong ``--base`` ref stays a plain
    ``TargetResolutionError``, so rewording the missing-commit text cannot
    drop or widen the neutral private refusal.
    """


# Fail closed on lookalike hosts. Same shapes as delegate's remote parser.
_GITHUB_ORIGIN_PATTERNS = (
    re.compile(r"^(?ai:https?://)(?:[^/@\s]+@)?(?ai:github\.com)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?ai:\.git)?/?$"),
    re.compile(r"^(?ai:ssh://git@github\.com)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?ai:\.git)?/?$"),
    re.compile(r"^(?ai:git@github\.com):([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?ai:\.git)?/?$"),
    re.compile(r"^(?ai:git://github\.com)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?ai:\.git)?/?$"),
)
_FULL_SHA = COMMIT_ID

PRIVATE_REVIEW_TARGET_UNRESOLVED = (
    "PRIVATE_REVIEW_TARGET_UNRESOLVED: --repo infra-private checkout or target unavailable; "
    "use the private review trigger in the infra-private repository"
)
REVIEW_ROOT_MISMATCH = (
    "REVIEW_ROOT_MISMATCH: --repo-root origin does not match the catalog repository; "
    "symbolic refs and local mode are refused"
)
REVIEW_ROOT_UNAVAILABLE = "REVIEW_ROOT_UNAVAILABLE: --repo-root is not a checkout"


def spells_private_repo(repo_key: str | None) -> bool:
    """True when *repo_key* is the private catalog key, ignoring ASCII pad and case."""
    return isinstance(repo_key, str) and repo_key.isascii() and repo_key.strip().casefold() == "infra-private"


def repository_target_error(repo_key: str | None, error: Exception) -> TargetResolutionError:
    """Hide a missing private checkout or commit; keep every other refusal specific."""
    if spells_private_repo(repo_key) and isinstance(error, (MissingFleetCheckout, MissingReviewCommit, OSError)):
        return TargetResolutionError(PRIVATE_REVIEW_TARGET_UNRESOLVED)
    if isinstance(error, TargetResolutionError):
        return error
    if isinstance(error, OSError):
        return TargetResolutionError(REVIEW_ROOT_UNAVAILABLE)
    return TargetResolutionError(str(error))


def _directory_root(repo_root: Path) -> bool:
    try:
        return repo_root.is_dir()
    except OSError:
        return False


def _origin_github_repo(checkout: Path) -> str | None:
    if not _directory_root(checkout):
        raise OSError(REVIEW_ROOT_UNAVAILABLE)
    try:
        proc = _run_git(["config", "--get", "remote.origin.url"], checkout)
    except OSError:
        raise OSError(REVIEW_ROOT_UNAVAILABLE) from None
    except UnicodeDecodeError as exc:
        raise TargetResolutionError("checkout origin is not valid ASCII") from exc
    if proc.returncode != 0:
        return None
    if not proc.stdout.isascii():
        raise TargetResolutionError("checkout origin is not an exact owner/name")
    text = proc.stdout.strip()
    for pattern in _GITHUB_ORIGIN_PATTERNS:
        match = pattern.match(text)
        if match:
            return f"{match.group(1)}/{match.group(2)}"
    return None


def _is_symbolic_review_ref(ref: str | None) -> bool:
    """True for ``HEAD`` and branch-relative ``~`` / ``^`` forms.

    A full SHA and a branch name are not symbolic: those still resolve in the
    catalog checkout when ``--repo-root`` is a different repository.
    """
    if ref is None or _FULL_SHA.fullmatch(ref):
        return False
    if ref in {"HEAD", "@"} or ref.endswith("/HEAD"):
        return True
    return "~" in ref or "^" in ref or "@{" in ref


def _review_refs(mode: str | None, *, commit: str | None, branch: str | None, base: str | None) -> tuple[str, ...]:
    if mode == "commit":
        return (commit,) if commit else ()
    if mode == "branch":
        return tuple(ref for ref in (branch, base) if ref)
    return ()


def resolve_review_repository(
    repo_root: Path,
    repo_key: str | None = None,
    *,
    mode: str | None = None,
    commit: str | None = None,
    branch: str | None = None,
    base: str | None = None,
) -> Path:
    """Select the catalog checkout, keeping a root whose origin already matches.

    An origin matches only at the row's active slug (ASCII, owner/name in any case): a transferred
    repository's inactive slug is another origin, and a dual-slug row without a trusted selector
    refuses. Without *repo_key*, a PR target whose checkout origin is a registered row's baked slug
    must be that row's active slug before anything reads GitHub at it.
    A linked worktree of the catalog repository is that repository: ``HEAD``
    and ``--mode local`` stay there. A missing, unparsable, or different
    origin is not that checkout. Symbolic refs and local mode are refused;
    a full SHA, a branch name, or a PR number still resolves in the catalog
    checkout found from ``repo_root``.
    """
    if repo_key is None:
        if mode == "pr" and _directory_root(repo_root):
            try:
                inferred = _origin_github_repo(repo_root)
                registry = load_fleet_repos()
            except (OSError, FleetRepoError) as exc:
                raise repository_target_error(None, exc) from None
            if inferred is not None and not (inferred.isascii() and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", inferred)):
                raise TargetResolutionError("checkout origin is not an exact owner/name")
            try:
                registered = inferred is not None and bool(resolve_fleet_repo_by_slug(inferred, repos=registry))
            except FleetRepoError:
                registered = False  # an unregistered origin keeps its existing handling
            if registered:
                try:
                    require_active_slug(inferred, repos=registry)
                except FleetRepoError as exc:
                    raise TargetResolutionError(f"checkout origin is not its repository's active slug: {exc}") from None
        return repo_root
    try:
        catalog = load_fleet_repos()
        canonical = canonical_repo_key(repo_key, catalog)
    except FleetRepoError as exc:
        raise repository_target_error(repo_key, exc) from exc
    if not _directory_root(repo_root):
        raise repository_target_error(canonical, OSError(REVIEW_ROOT_UNAVAILABLE)) from None
    try:
        active = resolve_active_fleet_repo(canonical, repos=catalog).active_github
    except FleetRepoError as exc:
        raise repository_target_error(canonical, exc) from exc
    try:
        origin = _origin_github_repo(repo_root)
    except OSError as exc:
        raise repository_target_error(canonical, exc) from None
    if origin is not None and origin.isascii() and origin.casefold() == active.casefold():
        return repo_root
    refs = _review_refs(mode, commit=commit, branch=branch, base=base)
    if mode == "local" or any(_is_symbolic_review_ref(ref) for ref in refs):
        raise TargetResolutionError(REVIEW_ROOT_MISMATCH)
    try:
        resolved, checkout = resolve_fleet_repo(canonical, primary_root=main_checkout_root(repo_root))
    except FleetRepoError as exc:
        raise repository_target_error(canonical, exc) from exc
    try:
        catalog_origin = _origin_github_repo(checkout)
    except OSError as exc:
        raise repository_target_error(canonical, exc) from None
    if catalog_origin is None or not catalog_origin.isascii() or catalog_origin.casefold() != active.casefold():
        message = f"--repo {resolved.key} checkout origin does not match catalog repository {active}"
        if resolved.key == "public":
            message += f" (actual: {catalog_origin or 'no GitHub owner/name'})"
        raise TargetResolutionError(message)
    return checkout


@dataclass(frozen=True)
class ReviewTarget:
    """One resolved review target. Immutable — the scope baseline freezes on it."""

    mode: str
    base_sha: str | None
    head_sha: str | None
    changed_paths: tuple[str, ...]
    non_test_loc: int
    clean_tree: bool
    description: str
    # The PR base ref name. Closeout stores it so a later resolve-reviewer can
    # exclude the default branch. Absent for local, commit, and branch targets.
    base_ref_name: str | None = None
    # The PR head branch name. Closeout stores it so PR-mode safety-refusal
    # lookups still match branch-only review records.
    head_ref_name: str | None = None


def is_test_path(path: str) -> bool:
    """True if ``path`` looks like a test file, for non-test LOC accounting."""
    normalized = path.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1]
    if any(marker in f"{normalized}/" for marker in TEST_DIR_MARKERS):
        return True
    if name.startswith(TEST_FILE_PREFIXES):
        return True
    return any(name.endswith(suffix) for suffix in TEST_FILE_SUFFIXES)


def _run_git(args: list[str], cwd: Path, *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(cwd),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=sanitized_git_env(),
    )


def _run_gh(args: list[str], cwd: Path, *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return github_client.run(
        ["gh", *args],
        cwd=str(cwd),
        check=False,
        fresh=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _rev_parse(repo_root: Path, ref: str, *, missing_commit: bool = False) -> str:
    # A full SHA is echoed by ``rev-parse`` even when the object is absent.
    # ``--verify`` with the commit peel refuses that missing object here.
    proc = _run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo_root)
    if proc.returncode != 0:
        message = f"cannot resolve ref {ref!r}: {proc.stderr.strip()}"
        if missing_commit:
            raise MissingReviewCommit(message)
        raise TargetResolutionError(message)
    return proc.stdout.strip()


def rev_parse(repo_root: Path, ref: str) -> str:
    """Public wrapper: resolve ``ref`` to a full SHA. Read-only."""
    return _rev_parse(repo_root, ref)


def _numstat_loc(repo_root: Path, diff_range: list[str]) -> tuple[tuple[str, ...], int]:
    """Return (changed_paths, non_test_loc) for a ``git diff --numstat`` range."""
    proc = _run_git(["diff", "--numstat", *diff_range], repo_root)
    if proc.returncode != 0:
        raise TargetResolutionError(f"git diff --numstat failed: {proc.stderr.strip()}")
    changed: list[str] = []
    loc = 0
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, removed_raw, path = parts
        changed.append(path)
        if is_test_path(path):
            continue
        # Binary files report "-" for both counts; they contribute 0 LOC
        # but still count as a changed path.
        added = int(added_raw) if added_raw.isdigit() else 0
        removed = int(removed_raw) if removed_raw.isdigit() else 0
        loc += added + removed
    return tuple(changed), loc


def diff_against_base(repo_root: Path, base_sha: str, head_sha: str) -> tuple[tuple[str, ...], int]:
    """Public wrapper: (changed_paths, non_test_loc) for an explicit
    ``base_sha..head_sha`` range. Used to re-measure a commit target from its
    frozen parent after committed fixes. Branch and PR expansion checks use
    ``resolve_branch_target`` to exclude integrated base-branch changes."""
    return _numstat_loc(repo_root, [base_sha, head_sha])


def _untracked_paths(repo_root: Path) -> tuple[str, ...]:
    proc = _run_git(["status", "--porcelain", "--untracked-files=all"], repo_root)
    if proc.returncode != 0:
        raise TargetResolutionError(f"git status failed: {proc.stderr.strip()}")
    untracked = []
    for line in proc.stdout.splitlines():
        if line.startswith("??"):
            untracked.append(line[3:].strip())
    return tuple(untracked)


def _untracked_loc(repo_root: Path, paths: tuple[str, ...]) -> int:
    total = 0
    for rel_path in paths:
        if is_test_path(rel_path):
            continue
        full = repo_root / rel_path
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        total += len(text.splitlines())
    return total


def resolve_local_target(repo_root: Path) -> ReviewTarget:
    """Staged + unstaged + untracked working-tree changes, diffed against HEAD.

    ``base_sha``/``head_sha`` are ``None`` — this mode has no committed
    endpoints by definition. A caller must not treat a ``clean_tree=True``
    result here as evidence that a *commit* or *PR* was reviewed; that
    requires a separate ``commit``/``branch``/``pr`` resolution.
    """
    tracked_changed, tracked_loc = _numstat_loc(repo_root, ["HEAD"])
    untracked = _untracked_paths(repo_root)
    untracked_loc = _untracked_loc(repo_root, untracked)
    changed_paths = tuple(dict.fromkeys([*tracked_changed, *untracked]))
    clean_tree = len(changed_paths) == 0
    description = (
        "local working tree: no staged/unstaged/untracked changes (nothing to review)"
        if clean_tree
        else f"local working tree: {len(changed_paths)} changed path(s) vs HEAD"
    )
    return ReviewTarget(
        mode="local",
        base_sha=None,
        head_sha=None,
        changed_paths=changed_paths,
        non_test_loc=tracked_loc + untracked_loc,
        clean_tree=clean_tree,
        description=description,
    )


def resolve_commit_target(repo_root: Path, commit: str) -> ReviewTarget:
    """A single already-made commit, diffed against its first parent."""
    head_sha = _rev_parse(repo_root, commit, missing_commit=True)
    base_proc = _run_git(["rev-parse", f"{commit}^"], repo_root)
    if base_proc.returncode != 0:
        raise TargetResolutionError(
            f"cannot resolve parent of {commit!r} (root commit is not supported): {base_proc.stderr.strip()}"
        )
    base_sha = base_proc.stdout.strip()
    changed_paths, non_test_loc = _numstat_loc(repo_root, [base_sha, head_sha])
    return ReviewTarget(
        mode="commit",
        base_sha=base_sha,
        head_sha=head_sha,
        changed_paths=changed_paths,
        non_test_loc=non_test_loc,
        clean_tree=False,
        description=f"commit {head_sha[:12]} vs parent {base_sha[:12]}",
    )


def resolve_branch_target(repo_root: Path, branch: str, base: str) -> ReviewTarget:
    """A branch diffed against an explicit base ref (merge-base semantics)."""
    head_sha = _rev_parse(repo_root, branch, missing_commit=True)
    base_ref_sha = _rev_parse(repo_root, base)
    merge_base_proc = _run_git(["merge-base", base_ref_sha, head_sha], repo_root)
    if merge_base_proc.returncode != 0:
        raise TargetResolutionError(f"no merge-base between {base!r} and {branch!r}: {merge_base_proc.stderr.strip()}")
    merge_base_sha = merge_base_proc.stdout.strip()
    changed_paths, non_test_loc = _numstat_loc(repo_root, [merge_base_sha, head_sha])
    return ReviewTarget(
        mode="branch",
        base_sha=merge_base_sha,
        head_sha=head_sha,
        changed_paths=changed_paths,
        non_test_loc=non_test_loc,
        clean_tree=False,
        description=f"branch {branch} vs base {base} (merge-base {merge_base_sha[:12]})",
    )


def _ensure_commit_available(repo_root: Path, sha: str) -> None:
    check = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], repo_root)
    if check.returncode == 0:
        return
    # Read-only fetch of the missing object — never a push, never a new local branch.
    fetch = _run_git(["fetch", "origin", sha], repo_root, timeout=60.0)
    if fetch.returncode != 0:
        raise MissingReviewCommit(f"commit {sha!r} unreachable locally and fetch failed: {fetch.stderr.strip()}")
    recheck = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], repo_root)
    if recheck.returncode != 0:
        raise MissingReviewCommit(f"commit {sha!r} still unreachable after fetch")


def live_canonical_branch_head(repo_root: Path, branch: str, *, repository: str) -> str:
    """Observe exactly one canonical branch ref, refusing unknown or ambiguous output.

    The returned SHA is a pin, never a suggestion to replace an existing pin.
    Remote diagnostics are deliberately omitted because they may contain secrets.
    """
    from lu_machinery.common.git_context import UnsafeBranchNameError, validate_plain_branch_name

    try:
        from lu_machinery.orchestration.fleet_repos import ascii_repo_slug

        branch = validate_plain_branch_name(branch, repo_root=repo_root)
        origin = ascii_repo_slug(_origin_github_repo(repo_root), strip=False)
        target_repo = ascii_repo_slug(repository, strip=False)
        if origin is None or target_repo is None or origin != target_repo:
            raise TargetResolutionError("canonical review repository mismatch")
        ref = f"refs/heads/{branch}"
        proc = _run_git(
            ["ls-remote", "--exit-code", "--refs", f"https://github.com/{repository}.git", ref],
            repo_root,
            timeout=60.0,
        )
    except (OSError, subprocess.TimeoutExpired, UnsafeBranchNameError) as exc:
        raise TargetResolutionError("canonical live branch lookup unavailable") from exc
    if proc.returncode != 0:
        if proc.returncode == 2:
            raise TargetResolutionError("PR_HEAD_BRANCH_MISSING: canonical live branch is absent")
        raise TargetResolutionError(f"canonical live branch lookup failed (exit {proc.returncode})")
    match = re.fullmatch(rf"({COMMIT_ID.pattern})\t" + re.escape(ref) + r"\n", proc.stdout)
    if match is None or not match[1].strip("0"):
        raise TargetResolutionError("canonical live branch lookup returned an invalid ref")
    return match[1]


def resolve_pr_target(repo_root: Path, pr_number: int, *, expected_head_sha: str | None = None) -> ReviewTarget:
    """A PR's diff using the merge-base with its actual base branch (not an
    assumed default branch, and not the base branch's possibly-moved tip).

    ``baseRefOid`` is the base branch's *current tip* at query time, not
    necessarily the commit the PR actually forked from — the base branch can
    advance after the feature diverged. Diffing straight against that tip
    would pull in every commit the base gained since divergence as if the PR
    introduced them. The merge-base is the fork point and is what a diff
    must be computed against. The base ref name is kept on the target so a
    later review can exclude the default branch; the base tip stays in
    ``description`` for provenance.

    Merged PRs use GitHub's final head and refuse a conflicting recorded pin.
    Open PRs still pin and recheck the live canonical branch.
    """
    slug = _origin_github_repo(repo_root)
    if slug is None:
        raise TargetResolutionError("checkout origin is not a GitHub owner/name; refusing an unpinned gh pr view")
    proc = _run_gh(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            slug,
            "--json",
            "number,state,baseRefName,baseRefOid,headRefName,headRefOid,isCrossRepository",
        ],
        repo_root,
    )
    if proc.returncode != 0:
        raise TargetResolutionError(f"gh pr view failed for #{pr_number}: {proc.stderr.strip() or proc.stdout.strip()}")
    try:
        payload = json_depth.loads(proc.stdout or "{}", max_depth=512)
    except json.JSONDecodeError as exc:
        raise TargetResolutionError(f"invalid JSON from gh pr view #{pr_number}") from exc
    if not isinstance(payload, dict):
        raise TargetResolutionError(f"PR #{pr_number} payload is not an object")
    if payload.get("isCrossRepository") is not False:
        raise TargetResolutionError(f"PR #{pr_number} cross-repository or unknown repository target")

    base_tip_sha = str(payload.get("baseRefOid") or "").strip()
    head_sha = str(payload.get("headRefOid") or "").strip()
    raw_base_name = payload.get("baseRefName")
    head_ref_name = payload.get("headRefName")
    if not isinstance(raw_base_name, str) or not raw_base_name.strip():
        raise TargetResolutionError(f"PR #{pr_number} payload missing base ref name")
    base_ref_name = raw_base_name.strip()
    if not _FULL_SHA.fullmatch(base_tip_sha) or not _FULL_SHA.fullmatch(head_sha):
        raise TargetResolutionError(f"PR #{pr_number} payload missing base/head SHA")
    if not isinstance(head_ref_name, str) or not head_ref_name.strip():
        raise TargetResolutionError(f"PR #{pr_number} payload missing head branch")
    head_ref_name = head_ref_name.strip()
    pr_state = payload.get("state")
    if pr_state == "CLOSED":
        raise TargetResolutionError("PR_CLOSED_UNMERGED: closed PR has no merged review target")
    if pr_state not in ("OPEN", "MERGED"):
        raise TargetResolutionError("PR_STATE_UNKNOWN: PR state must be OPEN or MERGED")
    if pr_state == "MERGED":
        # GitHub retains the final head even after post-merge branch deletion.
        if expected_head_sha is not None and expected_head_sha.lower() != head_sha.lower():
            raise TargetResolutionError("PR_HEAD_MISMATCH: recorded head differs from merged PR head")
    else:
        head_sha = live_canonical_branch_head(repo_root, head_ref_name, repository=slug)

    _ensure_commit_available(repo_root, base_tip_sha)
    _ensure_commit_available(repo_root, head_sha)
    if pr_state == "OPEN" and live_canonical_branch_head(repo_root, head_ref_name, repository=slug) != head_sha:
        raise TargetResolutionError("PR_HEAD_MISMATCH: PR head moved after pinning")
    merge_base_proc = _run_git(["merge-base", base_tip_sha, head_sha], repo_root)
    if merge_base_proc.returncode != 0:
        raise TargetResolutionError(
            f"no merge-base between PR #{pr_number} base {base_tip_sha!r} and head {head_sha!r}: "
            f"{merge_base_proc.stderr.strip()}"
        )
    merge_base_sha = merge_base_proc.stdout.strip()
    changed_paths, non_test_loc = _numstat_loc(repo_root, [merge_base_sha, head_sha])
    return ReviewTarget(
        mode="pr",
        base_sha=merge_base_sha,
        head_sha=head_sha,
        changed_paths=changed_paths,
        non_test_loc=non_test_loc,
        clean_tree=False,
        description=(
            f"PR #{pr_number}: {head_ref_name}@{head_sha[:12]} vs merge-base {merge_base_sha[:12]} "
            f"(base tip {base_ref_name}@{base_tip_sha[:12]})"
            + (" [MERGED PR]" if pr_state == "MERGED" else "")
        ),
        base_ref_name=base_ref_name,
        head_ref_name=head_ref_name,
    )


def resolve_review_target(
    mode: str,
    repo_root: Path,
    *,
    commit: str | None = None,
    branch: str | None = None,
    base: str | None = None,
    pr_number: int | None = None,
    expected_head_sha: str | None = None,
) -> ReviewTarget:
    """Dispatch to the mode-specific resolver. ``mode`` must be explicit."""
    if mode == "local":
        return resolve_local_target(repo_root)
    if mode == "commit":
        if not commit:
            raise TargetResolutionError("mode=commit requires --commit")
        return resolve_commit_target(repo_root, commit)
    if mode == "branch":
        if not branch or not base:
            raise TargetResolutionError("mode=branch requires --branch and --base")
        return resolve_branch_target(repo_root, branch, base)
    if mode == "pr":
        if pr_number is None:
            raise TargetResolutionError("mode=pr requires --pr")
        return resolve_pr_target(repo_root, pr_number, expected_head_sha=expected_head_sha)
    raise TargetResolutionError(f"unknown mode {mode!r} (expected local/commit/branch/pr)")


def _main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=["local", "commit", "branch", "pr"])
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--commit")
    parser.add_argument("--branch")
    parser.add_argument("--base")
    parser.add_argument("--pr", type=int, dest="pr_number")
    args = parser.parse_args(argv)

    try:
        target = resolve_review_target(
            args.mode,
            Path(args.repo_root).resolve(),
            commit=args.commit,
            branch=args.branch,
            base=args.base,
            pr_number=args.pr_number,
        )
    except TargetResolutionError as exc:
        print(json.dumps({"error": str(exc)}), file=__import__("sys").stderr)
        return 1

    print(json.dumps(target.__dict__, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
