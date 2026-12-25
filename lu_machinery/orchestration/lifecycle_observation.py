"""Local lifecycle capture before cleanup, and verified preserved-output recovery.

Closeout-record recovery reads its merged PR through the existing forge adapter.
The lifecycle API owns receipt appends; worktree removal stays with its callers.
"""

from __future__ import annotations

import hashlib
import re
import shlex
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.dispatcher.store import read_file_rows
from lu_machinery.fleet import ignored_task_output
from lu_machinery.github_check_rollup import group_collapsed_by_name
from lu_machinery.orchestration import task_lifecycle as tl
from lu_machinery.orchestration.fleet_repos import FleetRepoError, repository_slugs
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME, task_record_path
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES
from lu_machinery.review.repair_round import WORKFLOW_PATH, RepairRefused, _registry_entry, required_workflows


class ObservationRefusal(tl.LifecycleError):
    """A stable refusal code suitable for cleanup and recovery receipts."""


_REPOSITORY_ROOT: ContextVar[Path | None] = ContextVar("lifecycle_observation_root", default=None)


@contextmanager
def repository_context(repo_root: Path):
    """Supply runtime locator context without persisting a host path."""
    token = _REPOSITORY_ROOT.set(repo_root)
    try:
        yield
    finally:
        _REPOSITORY_ROOT.reset(token)


def _resolve_locator(root: Path, locator: str) -> Path:
    relative = Path(locator)
    if not locator or relative.is_absolute() or ".." in relative.parts:
        raise ObservationRefusal("RECOVERY_LOCATOR_INVALID")
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ObservationRefusal("RECOVERY_LOCATOR_INVALID")
    return path


def _locator(root: Path, path: Path) -> str:
    try:
        relative = path.absolute().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise ObservationRefusal("RECOVERY_LOCATOR_INVALID") from exc
    _resolve_locator(root, relative)
    return relative


def _source(path: Path, root: Path) -> tuple[dict[str, Any], dict[str, str]]:
    try:
        locator = _locator(root, path)
        if path.resolve(strict=True) != path.absolute() or not path.is_file():
            raise ObservationRefusal("RECOVERY_INPUT_NOT_REGULAR")
        raw = path.read_bytes()
        value = json_depth.loads(raw, max_depth=512)
        if not isinstance(value, dict):
            raise ObservationRefusal("RECOVERY_INPUT_INVALID")
        return value, {"path": locator, "sha256": hashlib.sha256(raw).hexdigest()}
    except ObservationRefusal:
        raise
    except (OSError, ValueError) as exc:
        raise ObservationRefusal("RECOVERY_INPUT_UNAVAILABLE") from exc


def _local_paths(local: Mapping[str, Any]) -> dict[str, Any]:
    # Worktrees live under the Git checkout, which need not be the state root.
    primary = Path(local["primary_checkout"])
    result = dict(local)
    result["primary_checkout"] = "."
    if result.get("worktree"):
        result["worktree"] = _locator(primary, Path(result["worktree"]))
    return result


def _append(path: Path, ledger: Mapping[str, Any], local: Mapping[str, Any], now: str):
    github: dict[str, Any] = {
        "error": "local capture only; reconcile with current GitHub authority before closure",
    }
    observation = {
        "schema_version": tl.OBSERVATION_SCHEMA_VERSION,
        "observed_at": now,
        "github": github,
        "local": dict(local),
    }
    updated, receipt, replayed = tl.reconcile(ledger, observation, now=now)
    tl.write_lifecycle(path, updated)
    return receipt, replayed


def before_reap(
    repo_root: Path,
    worktree: Path,
    *,
    tasks_dir: Path | None = None,
    no_lifecycle_observation: str | None = None,
) -> list[dict[str, Any]]:
    """Append local observations for every bound lifecycle, or refuse removal.

    An explicit bypass reason is returned in the caller's cleanup report.
    Missing ledgers leave existing cleanup behavior unchanged.
    """
    if no_lifecycle_observation is not None:
        if not no_lifecycle_observation.strip():
            raise ObservationRefusal("LIFECYCLE_OBSERVATION_BYPASS_REASON_REQUIRED")
        return [{"status": "bypassed", "reason": no_lifecycle_observation}]
    primary = tl.canonical_state_root(repo_root)
    records = ignored_task_output.matching_worktree_records(
        worktree,
        tasks_dir or state_paths.tasks_dir(primary),
        repo_root=repo_root,
        publish_cache=False,
    )
    receipts = []
    for _, task in records:
        carrier = task.get("task_lifecycle")
        if not carrier:
            continue
        locator = carrier.get("state_file")
        path = primary / Path(locator) if locator else tl.lifecycle_path(repo_root, carrier["identity"])
        if not path.exists():
            # A carried lifecycle is a claim that must not silently disappear.
            raise ObservationRefusal("LIFECYCLE_LEDGER_MISSING")
        with repository_context(repo_root), tl.lifecycle_lock(path):
            ledger = tl.load_lifecycle(path)
            if ledger["lifecycle_id"] != carrier["lifecycle_id"]:
                raise ObservationRefusal("LIFECYCLE_IDENTITY_MISMATCH")
            if tl._latest_premerge_local(ledger) is not None:
                continue
            if not worktree.is_dir():
                raise ObservationRefusal("LIFECYCLE_WORKTREE_ABSENT")
            head = tl._run_git(worktree, ["rev-parse", "HEAD"])
            local = tl.observe_local_git(
                repo_root,
                head_sha=head,
                branch=task.get("worktree_branch"),
                worktree=str(worktree),
                base_sha=task.get("worktree_base_sha"),
            )
            if not all(
                local.get(k)
                for k in (
                    "dispatch_worktree_used",
                    "worktree_present",
                    "worktree_branch_matches",
                )
            ):
                raise ObservationRefusal("LIFECYCLE_LOCAL_OBSERVATION_INCOMPLETE")
            if not local.get("commits"):
                # Empty observations can also conceal Git errors. Only an exact
                # bound base and a clean terminal attempt prove no authored work.
                base = task.get("worktree_base_sha")
                if (
                    task.get("status") not in RELEASED_TASK_STATUSES
                    or not task.get("worktree_branch")
                    or not isinstance(base, str)
                    or not re.fullmatch(r"[0-9a-f]{40}", base)
                    or base != head
                    or local.get("changed_paths")
                    or local.get("forbidden_paths")
                    or tl._run_git(worktree, ["rev-parse", "--verify", f"{base}^{{commit}}"]) != head
                    or tl._run_git(worktree, ["status", "--porcelain", "--untracked-files=all"])
                ):
                    raise ObservationRefusal("LIFECYCLE_LOCAL_OBSERVATION_INCOMPLETE")
                # Capture facts only. Readiness still requires authored commits,
                # and the caller still owns every removal safety gate.
            now = datetime.now(UTC).isoformat()
            receipt, _ = _append(path, ledger, _local_paths(local), now)
            receipts.append({"status": "recorded", "receipt_id": receipt["id"]})
    return receipts


def _child_association(
    task: Mapping[str, Any], ledger: Mapping[str, Any], child_pr: Mapping[str, Any],
) -> dict[str, Any]:
    """Bind a preserved attempt to a child, without changing its earlier carrier."""
    carrier = task.get("task_lifecycle") or {}
    source = carrier.get("identity") or {}
    target = ledger["identity"]
    try:
        valid_source = carrier.get("lifecycle_id") == tl.lifecycle_id(source)
    except (tl.LifecycleError, ValueError, KeyError, TypeError):
        valid_source = False
    if (
        not valid_source
        or not _same_repository_slug(source.get("repository"), target["repository"])
        or source.get("stream_epic") != target["stream_epic"]
        or source.get("github_issue_number") == target["github_issue_number"]
    ):
        raise ObservationRefusal("RECOVERY_LIFECYCLE_MISMATCH")
    if not isinstance(task.get("run_nonce"), str) or not task["run_nonce"]:
        raise ObservationRefusal("RECOVERY_ASSOCIATION_INVALID")
    proof = task.get("worktree_reap_proof") or {}
    if proof.get("pr_state") != "MERGED" or proof.get("pr_number") != ledger["pr"]["number"]:
        raise ObservationRefusal("RECOVERY_MERGED_PR_UNPROVEN")
    pr_path = f"pull/{ledger['pr']['number']}"
    # Exact preserved PR membership is required in addition to Git ancestry.
    if (
        child_pr.get("number") != ledger["pr"]["number"]
        or not _matches_repository_url(ledger["pr"]["url"], target["repository"], pr_path)
        or not _matches_repository_url(child_pr.get("url"), target["repository"], pr_path)
        or child_pr.get("state") != "MERGED"
        or not child_pr.get("head_sha")
        or child_pr.get("head_sha") != proof.get("pr_head_sha")
        or child_pr.get("head_branch") != task.get("worktree_branch")
    ):
        raise ObservationRefusal("RECOVERY_CHILD_PR_MISMATCH")
    return {
        "schema_version": "local-recovery-association.v1",
        "task_id": task["task_id"],
        "run_nonce": task["run_nonce"],
        "source": {"lifecycle_id": carrier["lifecycle_id"], "identity": source},
        "target": {"lifecycle_id": ledger["lifecycle_id"], "identity": target},
        "child_pr": {key: child_pr[key] for key in _CHILD_PR_KEYS},
    }


def _recovered_local(
    repo_root: Path, ledger: Mapping[str, Any], recovery: Mapping[str, Any], *, git_root: Path,
) -> dict[str, Any]:
    """Re-read every input and reconstruct facts; stored booleans are not proof.

    Evidence locators resolve under ``repo_root`` (the state root); Git facts
    come from ``git_root``, the caller's checkout, which may be another directory.
    """
    inputs = recovery["inputs"]
    if set(inputs) not in ({"manifest", "task", "push"}, {"manifest", "task", "push", "closeout"}):
        raise ObservationRefusal("RECOVERY_INPUTS_MISSING")
    values = {}
    for name, reference in inputs.items():
        path = _resolve_locator(repo_root, reference["path"])
        value, actual = _source(path, repo_root)
        if actual != reference:
            raise ObservationRefusal("RECOVERY_DIGEST_MISMATCH")
        values[name] = value
    task, manifest, push = (values[k] for k in ("task", "manifest", "push"))
    task_id = recovery["task_id"]
    if (
        not task_id
        or task.get("task_id") != task_id
        or manifest.get("task_id") != task_id
        or manifest.get("owner") != task_id
    ):
        raise ObservationRefusal("RECOVERY_TASK_MISMATCH")
    carrier = task.get("task_lifecycle") or {}
    association = recovery.get("association")
    if association is not None:
        expected = _child_association(task, ledger, association["child_pr"])
        if association != expected:
            raise ObservationRefusal("RECOVERY_ASSOCIATION_INVALID")
    elif carrier.get("lifecycle_id") != ledger["lifecycle_id"] or carrier.get("identity") != ledger["identity"]:
        raise ObservationRefusal("RECOVERY_LIFECYCLE_MISMATCH")
    if manifest.get("mode") == "record_only":
        raise ObservationRefusal("RECOVERY_BUNDLE_MISMATCH")
    preserved = task.get("preserved_artifacts") or {}
    if any(
        preserved.get(k) != manifest.get(k)
        for k in (
            "location",
            "content_sha256",
            "worktree_sha256",
            "task_id",
            "run_nonce",
        )
    ) or manifest.get("run_nonce") != task.get("run_nonce"):
        raise ObservationRefusal("RECOVERY_BUNDLE_MISMATCH")
    task_dir = _resolve_locator(repo_root, inputs["task"]["path"]).parent
    if task_dir.name == ARCHIVE_DIR_NAME:
        task_dir = task_dir.parent
    try:
        preserved_paths = read_file_rows(task_record_path(task_dir, task_id), "paths", preserved.get("paths"))
    except (OSError, ValueError) as exc:
        raise ObservationRefusal("RECOVERY_BUNDLE_MISMATCH") from exc
    if preserved_paths != manifest.get("paths"):
        raise ObservationRefusal("RECOVERY_BUNDLE_MISMATCH")
    manifest_path = _resolve_locator(repo_root, inputs["manifest"]["path"])
    location = Path(manifest["location"])
    _resolve_locator(repo_root, manifest["location"])
    if location.parts[:3] != ("batch_state", "preserved", task_id):
        raise ObservationRefusal("RECOVERY_BUNDLE_MISMATCH")
    # Copies may relocate the entire evidence root; its internal layout stays canonical.
    evidence_root = manifest_path
    for _ in location.parts:
        evidence_root = evidence_root.parent
    if manifest_path != (evidence_root / location).with_suffix(".manifest.json"):
        raise ObservationRefusal("RECOVERY_BUNDLE_MISMATCH")
    try:
        ignored_task_output.verify_retrieval(evidence_root, manifest)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ObservationRefusal("RECOVERY_BUNDLE_DIGEST_MISMATCH") from exc
    worktree = task.get("worktree_path")
    branch, head, base = (task.get(k) for k in ("worktree_branch", "final_branch_head_commit", "worktree_base_sha"))
    if not isinstance(worktree, str) or "/.worktrees/dispatch/" not in worktree:
        raise ObservationRefusal("RECOVERY_WORKTREE_MISMATCH")
    if hashlib.sha256(worktree.encode()).hexdigest() != manifest.get("worktree_sha256"):
        raise ObservationRefusal("RECOVERY_WORKTREE_MISMATCH")
    if not branch or push.get("cwd") != worktree:
        raise ObservationRefusal("RECOVERY_BRANCH_MISMATCH")
    _verify_push(push, task, manifest, inputs["push"], inputs["manifest"])
    if "closeout" in values:
        _verify_preserved_member(manifest, inputs["manifest"], inputs["closeout"], "RECOVERY_CLEANUP_UNPROVEN")
    pr_head = _recovery_pr_head(task, ledger, recovery, values.get("closeout"))
    if not all(
        isinstance(sha, str) and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
        for sha in (base, head, pr_head)
    ):
        raise ObservationRefusal("RECOVERY_COMMITS_MISSING")
    try:
        tl._run_git(git_root, ["merge-base", "--is-ancestor", base, "origin/main"])
        tl._run_git(git_root, ["merge-base", "--is-ancestor", base, head])
        tl._run_git(git_root, ["merge-base", "--is-ancestor", head, pr_head])
        if "closeout" in values:
            tl._run_git(git_root, ["merge-base", "--is-ancestor", recovery["merged_pr"]["merge_sha"], "origin/main"])
        local = tl.observe_local_git(git_root, head_sha=head, branch=branch, worktree=None, base_sha=base)
    except tl.LifecycleError as exc:
        raise ObservationRefusal("RECOVERY_COMMIT_ANCESTRY_MISMATCH") from exc
    if not local["commits"]:
        raise ObservationRefusal("RECOVERY_COMMITS_MISSING")
    local = _local_paths(local)
    # The hashed source still binds the original host path. Persist only its
    # dispatch suffix so moving the evidence tree does not invalidate the proof.
    relative_worktree = ".worktrees/dispatch/" + worktree.split("/.worktrees/dispatch/", 1)[1]
    _resolve_locator(repo_root, relative_worktree)
    local.update(
        dispatch_worktree_used=True,
        worktree=relative_worktree,
        worktree_present=True,
        actual_worktree_branch=branch,
        worktree_branch_matches=True,
        recovered_from_preserved=dict(recovery),
    )
    return local


def _verify_preserved_member(
    manifest: Mapping[str, Any],
    manifest_reference: Mapping[str, str],
    reference: Mapping[str, str],
    reason: str,
) -> None:
    """Bind a source to the verified bundle, including a relocated evidence root."""
    bundle = Path(manifest_reference["path"]).parent / Path(manifest["location"]).name
    path = Path(reference["path"])
    if not path.is_relative_to(bundle):
        raise ObservationRefusal(reason)
    relative = path.relative_to(bundle).as_posix()
    if not any(row.get("path") == relative and row.get("sha256") == reference["sha256"] for row in manifest["paths"]):
        raise ObservationRefusal(reason)


def _verify_push(
    push: Mapping[str, Any],
    task: Mapping[str, Any],
    manifest: Mapping[str, Any],
    reference: Mapping[str, str],
    manifest_reference: Mapping[str, str],
) -> None:
    """Read historical producer fields without upgrading their evidential content."""
    head = task.get("final_branch_head_commit")
    if "local_head" in push:
        # Historical delivery receipts did not carry a nonce. Their membership
        # in the task/run's byte-verified inventory supplies that binding.
        _verify_preserved_member(manifest, manifest_reference, reference, "RECOVERY_PUSH_UNPROVEN")
        valid = (
            push.get("local_head") == head
            and push.get("remote_head") == head
            and push.get("branch") == task.get("worktree_branch")
            and isinstance(task.get("run_nonce"), str)
            and bool(task["run_nonce"])
            and type(push.get("push_exit_code")) is int
            and push["push_exit_code"] == 0
            and not ({"head", "status", "steps"} & push.keys())
            and ("task_id" not in push or push["task_id"] == task["task_id"])
            and ("run_nonce" not in push or push["run_nonce"] == task["run_nonce"])
        )
    else:
        valid = (
            push.get("head") == head
            and push.get("remote_head") == head
            and push.get("status") == "pushed_exact_head"
            and any(
                step.get("name") == "push" and type(step.get("exit_code")) is int and step["exit_code"] == 0
                for step in push.get("steps", [])
            )
            and not ({"local_head", "push_exit_code"} & push.keys())
        )
    if not valid:
        raise ObservationRefusal("RECOVERY_PUSH_UNPROVEN")


def _repository_slugs(repository: Any) -> tuple[str, ...]:
    """Both baked slugs of the ledger's repository, so a pre-transfer ledger binds post-transfer reads.

    An unreadable fleet catalog proves no repository, so every check that needs one refuses.
    """
    try:
        return repository_slugs(repository)
    except FleetRepoError:
        return ()


def _same_repository_slug(left: Any, right: Any) -> bool:
    """Whether *left* is one of the baked slugs of *right*'s fleet row (exact owner/name, ASCII case-insensitive)."""
    if not isinstance(left, str) or not left.isascii():
        return False
    return any(left.casefold() == slug.casefold() for slug in _repository_slugs(right))


def _matches_repository_url(url: Any, repository: Any, path: str) -> bool:
    """Whether *url* is ``https://github.com/<slug>/<path>`` for a baked slug of *repository*.

    The scheme, host and *path* suffix match verbatim; only the validated ASCII
    ``owner/name`` slug segment is compared case-insensitively.
    """
    prefix = "https://github.com/"
    suffix = f"/{path}"
    if (
        not isinstance(url, str)
        or len(url) <= len(prefix) + len(suffix)
        or not url.startswith(prefix)
        or not url.endswith(suffix)
    ):
        return False
    slug = url[len(prefix) : len(url) - len(suffix)]
    return _same_repository_slug(slug, repository)


_MERGED_PR_KEYS = ("number", "url", "state", "head_sha", "head_branch", "merge_sha")
_CHILD_PR_KEYS = ("number", "url", "state", "head_sha", "head_branch")


def _same_pr_fields(left: Any, right: Any, repository: Any, keys: tuple[str, ...]) -> bool:
    """Whether two PR records match on *keys*, allowing either baked slug (ASCII case-insensitive) in ``url``."""
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return False
    path = f"pull/{left.get('number')}"
    return all(
        (
            _matches_repository_url(left.get(key), repository, path)
            and _matches_repository_url(right.get(key), repository, path)
        )
        if key == "url"
        else left.get(key) == right.get(key)
        for key in keys
    )


def _same_merged_pr(left: Any, right: Any, repository: Any) -> bool:
    """Whether two merged-PR records name one PR: equal fields, the URL under either baked slug.

    A record saved before a transfer and a fresh read after it spell the URL with different slugs.
    """
    return _same_pr_fields(left, right, repository, _MERGED_PR_KEYS)


def _same_child_association(left: Any, right: Any, repository: Any) -> bool:
    """Whether two child-recovery associations match, allowing either baked slug in ``child_pr.url``."""
    if not isinstance(left, Mapping) or not isinstance(right, Mapping) or set(left) != set(right):
        return False
    if any(left[key] != right[key] for key in left if key != "child_pr"):
        return False
    left_pr, right_pr = left.get("child_pr"), right.get("child_pr")
    return (
        isinstance(left_pr, Mapping)
        and isinstance(right_pr, Mapping)
        and set(left_pr) == set(_CHILD_PR_KEYS)
        and set(right_pr) == set(_CHILD_PR_KEYS)
        and _same_pr_fields(left_pr, right_pr, repository, _CHILD_PR_KEYS)
    )


def _closeout_worktree_gone(closeout: Mapping[str, Any], task: Mapping[str, Any]) -> bool:
    """Prove the task's worktree was gone when its closeout ran.

    A current closeout removes nothing, so it matched no live worktree. A
    closeout written before FR-01b carries ``reap_results``, which must show
    it removed this task's worktree.
    """
    matched = closeout.get("matched_worktrees")
    if not isinstance(matched, list):
        return False
    if "reap_results" not in closeout:
        return matched == []
    rows = closeout["reap_results"]
    return (
        isinstance(rows, list)
        and task["worktree_path"] in matched
        and any(row.get("path") == task["worktree_path"] and row.get("branch") == task["worktree_branch"] for row in rows)
        and not any(row.get("action") not in {"removed", "preserved_then_removed"} or row.get("error") for row in rows)
    )


def _recovery_pr_head(
    task: Mapping[str, Any],
    ledger: Mapping[str, Any],
    recovery: Mapping[str, Any],
    closeout: Mapping[str, Any] | None,
) -> str | None:
    """Join an older common-closeout result to the repository-qualified forge read."""
    proof = task.get("worktree_reap_proof") or {}
    if closeout is None:
        if proof.get("pr_state") != "MERGED" or proof.get("pr_number") != ledger["pr"]["number"]:
            raise ObservationRefusal("RECOVERY_MERGED_PR_UNPROVEN")
        if not any(
            m.get("task_id") == task["task_id"]
            and m.get("branch") == task["worktree_branch"]
            and m.get("head_sha") == task["final_branch_head_commit"]
            for m in proof.get("members", [])
        ):
            raise ObservationRefusal("RECOVERY_BRANCH_MISMATCH")
        return proof.get("pr_head_sha")
    pr = recovery.get("merged_pr") or {}
    pr_path = f"pull/{pr.get('number')}"
    if (
        pr.get("number") != ledger["pr"]["number"]
        or not _matches_repository_url(ledger["pr"]["url"], ledger["identity"]["repository"], pr_path)
        or not _matches_repository_url(pr.get("url"), ledger["identity"]["repository"], pr_path)
        or pr.get("state") != "MERGED"
        or pr.get("head_branch") != task["worktree_branch"]
        or not isinstance(pr.get("merge_sha"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", pr["merge_sha"])
    ):
        raise ObservationRefusal("RECOVERY_MERGED_PR_UNPROVEN")
    cleanup_pr = closeout.get("pr") or {}
    branch = closeout.get("branch_status") or {}
    if (
        not _closeout_worktree_gone(closeout, task)
        or closeout.get("apply") is not True
        or closeout.get("ok") is not True
        or closeout.get("errors") != []
        or not isinstance(cleanup_pr, Mapping)
        or {key: value for key, value in cleanup_pr.items() if key != "repository"}
        != {
            "number": pr["number"],
            "state": "MERGED",
            "head_ref_name": pr["head_branch"],
            "head_sha": pr.get("head_sha"),
        }
        # merge_closeout records the canonical (folded) spelling of the row, which may be the
        # other baked slug of the ledger's repository.
        or ("repository" in cleanup_pr and not _same_repository_slug(
            cleanup_pr["repository"], ledger["identity"]["repository"]
        ))
        or branch.get("branch") != task["worktree_branch"]
        or branch.get("remote_gone") is not True
        or branch.get("local_gone") is not True
        or branch.get("remote_error") is not None
        or branch.get("local_error") is not None
    ):
        raise ObservationRefusal("RECOVERY_CLEANUP_UNPROVEN")
    if proof and _recovery_pr_head(task, ledger, recovery, None) != pr.get("head_sha"):
        raise ObservationRefusal("RECOVERY_MERGED_PR_UNPROVEN")
    return pr.get("head_sha")


def recovery_refusal(
    ledger: Mapping[str, Any],
    local: Mapping[str, Any],
    *,
    head_sha: str | None = None,
    branch: str | None = None,
) -> str | None:
    """Return a typed refusal for changed inputs, facts or merged-head ancestry."""
    try:
        recovery = local["recovered_from_preserved"]
        git_root = _REPOSITORY_ROOT.get() or Path.cwd()
        primary = tl.canonical_state_root(git_root)
        repo_root = _resolve_locator(primary, recovery["repo_root"])
        rebuilt = _recovered_local(repo_root, ledger, recovery, git_root=git_root)
        for key in (
            "commits",
            "changed_paths",
            "forbidden_paths",
            "branch",
            "worktree",
            "dispatch_worktree_used",
            "worktree_present",
            "worktree_branch_matches",
            "actual_worktree_branch",
        ):
            if local.get(key) != rebuilt.get(key):
                raise ObservationRefusal("RECOVERY_FACTS_MISMATCH")
        if branch is not None and branch != rebuilt["branch"]:
            raise ObservationRefusal("RECOVERY_BRANCH_MISMATCH")
        if head_sha:
            association = recovery.get("association")
            if association is not None and head_sha != association["child_pr"]["head_sha"]:
                raise ObservationRefusal("RECOVERY_CHILD_PR_MISMATCH")
            try:
                tl._run_git(git_root, ["merge-base", "--is-ancestor", rebuilt["commits"][0]["sha"], head_sha])
            except tl.LifecycleError as exc:
                raise ObservationRefusal("RECOVERY_PR_HEAD_ANCESTRY_MISMATCH") from exc
    except ObservationRefusal as exc:
        return str(exc)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "RECOVERY_INPUT_INVALID"
    return None


def recover(
    repo_root: Path,
    *,
    state_file: Path,
    task_file: Path,
    manifest_file: Path,
    push_file: Path,
    now: str,
    child_pr: Mapping[str, Any] | None = None,
    closeout_file: Path | None = None,
    merged_pr: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Append one recovery receipt, returning the verified existing receipt on retry."""
    with repository_context(repo_root), tl.lifecycle_lock(state_file):
        git_root = repo_root
        repo_root = tl.canonical_state_root(repo_root)
        ledger = tl.load_lifecycle(state_file)
        if closeout_file is not None:
            # The append boundary acquires authority itself; a caller's PR
            # mapping cannot turn an arbitrary closeout object into proof.
            from lu_machinery.orchestration.task_closeout import GhGitHubAdapter

            try:
                current_pr = GhGitHubAdapter(repo_root)._read_pr(ledger["identity"]["repository"], ledger["pr"]["number"])
            except tl.LifecycleError as exc:
                raise ObservationRefusal("RECOVERY_MERGED_PR_UNAVAILABLE") from exc
            if merged_pr is not None and not _same_merged_pr(
                merged_pr, current_pr, ledger["identity"]["repository"]
            ):
                raise ObservationRefusal("RECOVERY_MERGED_PR_UNPROVEN")
            merged_pr = current_pr
        task = _source(task_file, repo_root)[0]
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ObservationRefusal("RECOVERY_TASK_MISMATCH")
        for receipt in ledger["observation_receipts"]:
            local = receipt.get("observation", {}).get("local", {})
            if local.get("recovered_from_preserved", {}).get("task_id") == task_id:
                refusal = recovery_refusal(ledger, local)
                if refusal:
                    raise ObservationRefusal(refusal)
                recovery = local["recovered_from_preserved"]
                sources = {"task": task_file, "manifest": manifest_file, "push": push_file}
                if closeout_file is not None:
                    sources["closeout"] = closeout_file
                if set(sources) != set(recovery["inputs"]):
                    raise ObservationRefusal("RECOVERY_INPUTS_MISSING")
                for name, source in sources.items():
                    if _source(source, repo_root)[1] != recovery["inputs"][name]:
                        raise ObservationRefusal("RECOVERY_DIGEST_MISMATCH")
                recorded = recovery.get("merged_pr")
                if closeout_file is not None and not (
                    isinstance(recorded, Mapping) and set(recorded) == set(_MERGED_PR_KEYS)
                    and _same_merged_pr(recorded, merged_pr or {}, ledger["identity"]["repository"])
                ):
                    raise ObservationRefusal("RECOVERY_MERGED_PR_UNPROVEN")
                if (
                    "association" in recovery and child_pr is not None
                    and not _same_child_association(
                        _child_association(task, ledger, child_pr),
                        recovery["association"],
                        ledger["identity"]["repository"],
                    )
                ):
                    raise ObservationRefusal("RECOVERY_ASSOCIATION_INVALID")
                return receipt, True
        if not isinstance(task.get("worktree_path"), str):
            raise ObservationRefusal("RECOVERY_WORKTREE_MISMATCH")
        if Path(task["worktree_path"]).exists():
            raise ObservationRefusal("RECOVERY_WORKTREE_STILL_PRESENT")
        recovery = {
            "task_id": task_id,
            "repo_root": ".",
            "inputs": {
                k: _source(p, repo_root)[1]
                for k, p in (("manifest", manifest_file), ("task", task_file), ("push", push_file))
            },
        }
        if closeout_file is not None:
            recovery["inputs"]["closeout"] = _source(closeout_file, repo_root)[1]
            recovery["merged_pr"] = {
                key: (merged_pr or {}).get(key)
                for key in (
                    "number",
                    "url",
                    "state",
                    "head_sha",
                    "head_branch",
                    "merge_sha",
                )
            }
        try:
            if child_pr is not None:
                recovery["association"] = _child_association(task, ledger, child_pr)
            local = _recovered_local(repo_root, ledger, recovery, git_root=git_root)
        except ObservationRefusal:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ObservationRefusal("RECOVERY_INPUT_INVALID") from exc
        for existing in reversed(ledger["observation_receipts"]):
            pr = existing.get("observation", {}).get("github", {}).get("pr") or {}
            if pr.get("state") == "MERGED":
                refusal = recovery_refusal(ledger, local, head_sha=pr.get("head_sha"), branch=pr.get("head_branch"))
                if refusal:
                    raise ObservationRefusal(refusal)
                break
        return _append(state_file, ledger, local, now)


def _execution_succeeded(
    row: Mapping[str, Any], *, merged_at: str, not_before: str, not_after: str | None = None,
) -> bool:
    """Success includes actual execution before merge, not a skipped check."""
    if not all(isinstance(value, str) for value in (row.get("started_at"), row.get("completed_at"), merged_at, not_before)):
        return False
    try:
        start = tl._utc_timestamp(row["started_at"])
        end = tl._utc_timestamp(row["completed_at"])
        merged = tl._utc_timestamp(merged_at)
        return (
            row.get("status") == "completed" and row.get("conclusion") == "success"
            and tl._utc_timestamp(not_before) <= start <= end <= merged
            and (not_after is None or end <= tl._utc_timestamp(not_after))
        )
    except (KeyError, TypeError, ValueError, tl.LifecycleError):
        return False


def _conditional_applies(pull: Mapping[str, Any], pr: Mapping[str, Any], workflow: str) -> bool:
    """Prove the PR paths and the unchanged trigger from immutable Git objects, including on replay."""
    import yaml

    from lu_machinery.orchestration.preparation_evidence import UniqueKeyLoader

    root = _REPOSITORY_ROOT.get() or Path.cwd()
    head, base, merged = pull["head"]["sha"], pull["base"].get("sha"), pull["merge_commit_sha"]
    files = pr.get("files")
    # A rename contributes both old and new paths to the observation.
    changed = pull.get("changed_files")
    if (not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base)
            or not isinstance(files, list) or not all(isinstance(p, str) and p for p in files)
            or type(changed) is not int or not 0 < changed <= len(files)):
        raise ObservationRefusal("CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN")
    # The PR base can advance. Also compare the fork point and the actual landing parent.
    parent = merged + "^1"
    missing = []
    for revision in (base, head, merged, parent):
        try:
            tl._run_git(root, ["rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"])
        except tl.LifecycleError:
            missing.append(revision)
        except OSError:
            raise ObservationRefusal("CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN") from None
    # A shallow boundary can hide the common ancestor even when both tips
    # and the landing parent are present. Only probe depth on a failed proof.
    try:
        fork = "" if missing else tl._run_git(root, ["merge-base", "--all", parent, head])
    except (OSError, tl.LifecycleError):
        fork = ""
    if not fork:
        try:
            shallow = tl._run_git(root, ["rev-parse", "--is-shallow-repository"]) == "true"
        except (OSError, tl.LifecycleError):
            raise ObservationRefusal("CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN") from None
        if not missing and not shallow:
            raise ObservationRefusal("CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN")
        revisions_missing = " ".join(missing) or "merge-base"
        deepen = "--unshallow " if shallow else ""
        raise ObservationRefusal(
            f"CLOSEOUT_CONDITIONAL_REVISION_MISSING: {revisions_missing}; run git fetch --no-tags {deepen}origin "
            f"{shlex.quote(pull['base']['ref'])} refs/pull/{pull['number']}/head in the closeout checkout, then rerun closeout"
        )
    try:
        if not re.fullmatch(r"[0-9a-f]{40}", fork):
            raise ValueError
        revisions = (fork, base, head, parent, merged)
        blobs = tl._run_git(root, ["rev-parse", *(f"{rev}:{workflow}" for rev in revisions)]).splitlines()
        if len(blobs) != len(revisions) or len(set(blobs)) != 1 or not re.fullmatch(r"[0-9a-f]{40}", blobs[0]):
            raise ValueError
        paths = tl._run_git(root, ["diff", "--no-renames", "--name-only", "-z", fork, head, "--"])
        if not paths.endswith("\0") or set(paths[:-1].split("\0")) != set(files):
            raise ValueError
        text = tl._run_git(root, ["cat-file", "blob", blobs[0]])
        data = yaml.load(text, Loader=UniqueKeyLoader)
        # SafeLoader resolves an unquoted YAML 1.1 'on' as True.
        if ("on" in data) == (True in data):
            raise ValueError
        trigger = data["on" if "on" in data else True]["pull_request"]
        if set(trigger) - {"paths", "branches"} or ("branches" in trigger and trigger["branches"] != [pull["base"]["ref"]]):
            raise ValueError
        patterns = trigger["paths"]
        if not isinstance(patterns, list) or not patterns:
            raise ValueError
        for pattern in patterns:
            if (not isinstance(pattern, str) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*(?:/\*\*)?", pattern)
                    or any(part in {".", ".."} for part in pattern.split("/"))):
                raise ValueError
    except (OSError, KeyError, TypeError, ValueError, RecursionError, yaml.YAMLError, tl.LifecycleError):
        raise ObservationRefusal("CLOSEOUT_CONDITIONAL_PATHS_UNKNOWN") from None
    return any(path.startswith(pattern[:-2]) if pattern.endswith("/**") else path == pattern
               for pattern in patterns for path in files)


def closeout_workflows(repository: str, queued: bool) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Return workflow events, required status producers and any path-filtered PR workflow."""
    if type(queued) is not bool:
        raise ObservationRefusal("CLOSEOUT_QUEUE_MODE_UNKNOWN")
    try:
        workflows = required_workflows(repository)
        entry = None if queued else _registry_entry(repository)
    except RepairRefused as exc:
        raise ObservationRefusal("CLOSEOUT_REQUIRED_WORKFLOW_UNKNOWN") from exc
    if queued and len(workflows) != 1:
        raise ObservationRefusal("CLOSEOUT_REQUIRED_WORKFLOWS_UNSUPPORTED")
    events = dict.fromkeys(workflows, "merge_group" if queued else "pull_request")
    if not entry or "direct_checks" not in entry[1]:
        return events, {}, None
    rules = entry[1]["direct_checks"]
    try:
        code, target, conditional = rules["pull_request"], rules["pull_request_target"], rules["conditional"]
        if (set(rules) != {"pull_request", "pull_request_target", "conditional"}
                or not isinstance(code, dict) or not code or not isinstance(target, dict) or not target
                or code.keys() & target.keys() or conditional not in events or conditional in code.values()
                or set(code.values()) | {conditional} != set(events)
                or any(not isinstance(name, str) or not name.strip() for name in (*code, *target))
                or any(not isinstance(path, str) or not WORKFLOW_PATH.fullmatch(path) or path in events
                       for path in target.values())):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise ObservationRefusal("CLOSEOUT_REQUIRED_WORKFLOW_UNKNOWN") from None
    events.update(dict.fromkeys(target.values(), "pull_request_target"))
    return events, code | target, conditional


def _verify_run(run: Mapping[str, Any], pull: Mapping[str, Any], *, repository: str, workflow: str,
                event: str, sha: str) -> None:
    queued = event == "merge_group"
    base_ref, pr_number, merged_at = pull["base"]["ref"], pull["number"], pull["merged_at"]
    run_id, attempt = run.get("id"), run.get("run_attempt")
    if (
        type(run_id) is not int or type(attempt) is not int or min(run_id, attempt) < 1
        or not isinstance(run.get("repository"), Mapping)
        or not _same_repository_slug(run["repository"].get("full_name"), repository)
        or run.get("event") != event or run.get("head_sha") != sha
        or not _matches_repository_url(run.get("html_url"), repository, f"actions/runs/{run_id}")
        or run.get("path") != workflow
        or (queued and not re.fullmatch(
            rf"gh-readonly-queue/{re.escape(base_ref)}/pr-{pr_number}-[0-9a-f]+", str(run.get("head_branch", "")),
        ))
        or run.get("status") != "completed" or run.get("conclusion") != "success"
    ):
        raise ObservationRefusal("CLOSEOUT_MERGE_RUN_MISMATCH")
    try:
        if (not all(isinstance(run.get(key), str) for key in ("created_at", "run_started_at"))
                or not isinstance(pull.get("created_at"), str)
                or not tl._utc_timestamp(pull["created_at"]) <= tl._utc_timestamp(run["created_at"]) <= tl._utc_timestamp(run["run_started_at"]) <= tl._utc_timestamp(merged_at)):
            raise ObservationRefusal("CLOSEOUT_MERGE_RUN_STALE")
    except (KeyError, TypeError, ValueError, tl.LifecycleError) as exc:
        raise ObservationRefusal("CLOSEOUT_MERGE_RUN_STALE") from exc
    if not queued:
        source, refs = run.get("head_repository"), run.get("pull_requests")
        if (type(run.get("workflow_id")) is not int or run["workflow_id"] < 1
                or not isinstance(source, Mapping) or not isinstance(source.get("full_name"), str)
                or not source["full_name"] or source["full_name"] != pull["head"]["repo"]["full_name"]
                or not run.get("head_branch") or run["head_branch"] != pull["head"]["ref"]
                or not isinstance(refs, list)
                or any(not isinstance(ref, Mapping) or ref.get("number") != pr_number for ref in refs)):
            raise ObservationRefusal("CLOSEOUT_PR_RUN_MISMATCH")


def _verify_pr_checks(pr: Mapping[str, Any], required: list[dict[str, Any]], runs: dict[int, Mapping[str, Any]],
                      check_runs: list[dict[str, Any]] | None) -> None:
    """Match both ways so neither a stale green job nor a namesake from another workflow can count."""
    named, _ = group_collapsed_by_name([dict(item) for item in pr["checks"]])
    if check_runs is not None:
        # The PR projection can lack IDs. Require an independent exact job and
        # suite binding before filling those gaps, and reject any contradiction.
        if (len(check_runs) != len(required)
                or {row.get("id") for row in check_runs} != {job["id"] for job in required}):
            raise ObservationRefusal("CLOSEOUT_PR_CHECK_MISMATCH")
        for job in required:
            run = runs[job["run_id"]]
            row = next(item for item in check_runs if item["id"] == job["id"])
            matches = [c for c in named.get(job["name"], []) if c.get("url") == job["html_url"]]
            if (len(matches) != 1 or row.get("head_sha") != pr["head_sha"] or row.get("name") != job["name"]
                    or row.get("details_url") != job["html_url"] or row.get("status") != "completed"
                    or row.get("conclusion") != "success" or type(row.get("id")) is not int
                    or type(row.get("app_id")) is not int or row["app_id"] != 15368 or row.get("app_slug") != "github-actions"
                    or type(run.get("check_suite_id")) is not int or run["check_suite_id"] < 1
                    or type(row.get("suite_id")) is not int or row["suite_id"] != run["check_suite_id"]):
                raise ObservationRefusal(f"CLOSEOUT_PR_CHECK_MISMATCH: {job['name']}")
            match = matches[0]
            identity = {"workflowId": run["workflow_id"], "appSlug": "github-actions", "appId": 15368}
            if (any(key in match and match[key] != value for key, value in identity.items())
                    or ("workflowName" in match and match["workflowName"] != run.get("name"))):
                raise ObservationRefusal(f"CLOSEOUT_PR_CHECK_MISMATCH: {job['name']}")
            match.update(identity)
    for name in {job["name"] for job in required}:
        checks = named.get(name, [])
        expected = {(runs[job["run_id"]]["workflow_id"], job["html_url"]) for job in required if job["name"] == name}
        actual = {
            (row["workflowId"], row["url"]) for row in checks
            if row.get("status") == "COMPLETED" and row.get("conclusion") == "SUCCESS"
            and row.get("appSlug") == "github-actions" and row.get("appId") == 15368
            and type(row.get("workflowId")) is int
            and isinstance(row.get("url"), str)
        }
        if actual != expected or len(checks) != len(expected):
            raise ObservationRefusal("CLOSEOUT_PR_CHECK_MISMATCH")


def merged_run_evidence(
    ledger: Mapping[str, Any],
    observation: dict[str, Any],
    *,
    pull: Mapping[str, Any],
    run: Mapping[str, Any] | None = None,
    pr_runs: list[Mapping[str, Any]] | None = None,
    check_runs: list[dict[str, Any]] | None = None,
    queue_enabled: bool | None = None,
    jobs: list[dict[str, Any]],
    now: str,
    record_delivery_evidence: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify criterion execution against the merge candidate or the directly landed PR head.

    The collector enables delivery evidence with fresh run and cleanup facts.
    Receipt replay validates the evidence already collected. Criterion tests
    still map by their exact job URL and details.step_names.
    """
    updated = tl.validate_lifecycle(ledger)
    repository = updated["identity"]["repository"]
    pr_number = updated["pr"]["number"]
    if (not isinstance(pull.get("head"), Mapping) or not isinstance(pull.get("base"), Mapping)
            or not isinstance(pull["base"].get("repo"), Mapping)):
        raise ObservationRefusal("CLOSEOUT_MERGED_PR_MISMATCH")
    head = pull["head"].get("sha")
    merge = pull.get("merge_commit_sha")
    merged_at = pull.get("merged_at")
    base_ref = pull.get("base", {}).get("ref")
    pr_path = f"pull/{pr_number}"
    observed_pr = observation.get("github", {}).get("pr", {})
    if (
        pull.get("number") != pr_number or not _matches_repository_url(pull.get("html_url"), repository, pr_path)
        or not _same_repository_slug(pull.get("base", {}).get("repo", {}).get("full_name"), repository)
        or pull.get("state") != "closed" or pull.get("merged") is not True
        or not isinstance(merged_at, str) or not isinstance(base_ref, str) or not base_ref
        or not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, merge))
        or observed_pr.get("number") != pr_number
        or not _matches_repository_url(observed_pr.get("url"), repository, pr_path)
        or observed_pr.get("state") != "MERGED" or observed_pr.get("head_sha") != head
        or observed_pr.get("merge_sha") != merge
    ):
        raise ObservationRefusal("CLOSEOUT_MERGED_PR_MISMATCH")
    queued = run is not None
    if not queued and queue_enabled is not False:
        raise ObservationRefusal("CLOSEOUT_QUEUE_MODE_UNKNOWN")
    if queued and (pr_runs is not None or queue_enabled is not None):
        raise ObservationRefusal("CLOSEOUT_MERGE_RUN_MISMATCH")
    runs = [run] if run is not None else pr_runs
    workflows, producers, conditional = closeout_workflows(repository, queued)
    if bool(producers) != (check_runs is not None):
        raise ObservationRefusal("CLOSEOUT_PR_CHECK_MISMATCH")
    # A recorded conditional run is verified below like every other run, so its
    # filter needs no Git proof. Only a missing run must prove non-applicability.
    if conditional and not any(row.get("path") == conditional for row in runs or []):
        if _conditional_applies(pull, observed_pr, conditional):
            raise ObservationRefusal(f"CLOSEOUT_MERGE_RUN_MISSING: pull_request {conditional}")
        del workflows[conditional]
    sha = merge if queued else head
    if not runs or len(runs) != len(workflows):
        raise ObservationRefusal("CLOSEOUT_MERGE_RUN_MISMATCH")
    if not queued and (not isinstance(pull["head"].get("repo"), Mapping)
                       or pull["head"].get("ref") != observed_pr.get("head_branch")):
        raise ObservationRefusal("CLOSEOUT_MERGED_PR_MISMATCH")
    for run, workflow in zip(runs, workflows, strict=True):
        _verify_run(run, pull, repository=repository, workflow=workflow, event=workflows[workflow], sha=sha)
    by_id = {run["id"]: run for run in runs}
    if len(by_id) != len(runs) or (not queued and len({run["workflow_id"] for run in runs}) != len(runs)):
        raise ObservationRefusal("CLOSEOUT_MERGE_RUN_MISMATCH")
    if not jobs or len({job.get("id") for job in jobs}) != len(jobs):
        raise ObservationRefusal("CLOSEOUT_JOBS_INCOMPLETE")
    for job in jobs:
        job_id, run_id = job.get("id"), job.get("run_id")
        if (
            type(job_id) is not int or job_id < 1 or type(run_id) is not int or run_id not in by_id
            or type(job.get("run_attempt")) is not int or job["run_attempt"] != by_id[run_id]["run_attempt"]
            or job.get("head_sha") != sha
            or not _matches_repository_url(job.get("html_url"), repository, f"actions/runs/{run_id}/job/{job_id}")
        ):
            raise ObservationRefusal("CLOSEOUT_JOB_RUN_MISMATCH")
    job_runs = {job["id"]: by_id[job["run_id"]] for job in jobs}
    if {row["id"] for row in job_runs.values()} != by_id.keys():
        raise ObservationRefusal("CLOSEOUT_JOBS_INCOMPLETE")
    required_jobs = []
    for name in dict.fromkeys([*updated["required_checks"], *producers]):
        required = [job for job in jobs if job.get("name") == name]
        if name in producers and (len(required) != 1 or job_runs[required[0]["id"]]["path"] != producers[name]):
            raise ObservationRefusal(f"CLOSEOUT_REQUIRED_CHECK_NOT_EXECUTED: {name}")
        if not required or not all(
            _execution_succeeded(job, merged_at=merged_at, not_before=job_runs[job["id"]]["run_started_at"])
            for job in required
        ):
            detail = f": {name}" if producers else ""
            raise ObservationRefusal(f"CLOSEOUT_REQUIRED_CHECK_NOT_EXECUTED{detail}")
        required_jobs.extend(required)
    if not queued:
        _verify_pr_checks(observed_pr, required_jobs, by_id, check_runs)
    run_refs = [{"run_id": row["id"], "run_attempt": row["run_attempt"], "run_url": row["html_url"]} for row in runs]
    run_details = run_refs[0] if queued else {"runs": run_refs}
    ci_url = runs[0]["html_url"] if queued else pull["html_url"]
    ci_details = {
        **{key: value for key, value in run_details.items() if key != "run_url"},
        "merge_sha": merge, "required_job_ids": sorted(job["id"] for job in required_jobs),
    }
    cleanup = {key: observation["local"].get(key) for key in (
        "worktree_present", "local_branch_present", "remote_branch_present",
    )}
    cleanup_residual = any(present is not False for present in cleanup.values())

    run_fields = (
        "id", "run_attempt", "event", "head_sha", "head_branch", "path", "html_url",
        "created_at", "run_started_at", "status", "conclusion",
    )
    snapshots = [{**{key: row.get(key) for key in run_fields}, "repository": {"full_name": repository}}
                 for row in runs]
    head_snapshot = {"sha": head}
    if not queued:
        head_snapshot.update(ref=pull["head"]["ref"], repo={"full_name": pull["head"]["repo"]["full_name"]})
        for snapshot, row in zip(snapshots, runs, strict=True):
            snapshot.update(workflow_id=row["workflow_id"], head_repository={"full_name": row["head_repository"]["full_name"]},
                            pull_requests=[{"number": ref["number"]} for ref in row["pull_requests"]])
            if producers:
                snapshot.update(check_suite_id=row.get("check_suite_id"), name=row.get("name"))
    execution: dict[str, Any] = {
        "pull": {
            **{key: pull.get(key) for key in (
                "number", "html_url", "state", "merged", "merge_commit_sha", "merged_at", "created_at",
            )},
            "head": head_snapshot, "base": {"ref": base_ref, "repo": {"full_name": repository}},
        },
        **({"run": snapshots[0]} if queued else {"runs": snapshots, "queue_enabled": False}),
        "jobs": [{key: job.get(key) for key in (
            "id", "run_id", "run_attempt", "head_sha", "html_url", "name", "status", "conclusion",
            "started_at", "completed_at", "steps",
        )} for job in jobs],
    }
    if producers:
        execution["pull"]["base"]["sha"] = pull["base"]["sha"]
        execution["pull"]["changed_files"] = pull["changed_files"]
        execution["check_runs"] = check_runs
    execution_sha256 = tl.digest(execution)
    github = observation["github"]
    if queued:
        # Preserve the branch-head rollup while evaluating the verified merged run.
        github["pr"]["branch_checks"] = github["pr"].get("checks", [])
        github["pr"]["checks"] = [{
            "name": job.get("name"), "status": str(job.get("status", "")).upper(),
            "conclusion": str(job.get("conclusion", "")).upper(), "url": job["html_url"],
        } for job in jobs]
    status = tl._evidence_status(
        updated, head_sha=head,
        comment_urls={comment["url"] for comment in github.get("comments", []) if comment.get("url")},
    )
    valid_ids = status["valid_evidence_ids"]
    mapped: dict[str, list[dict[str, Any]]] = {}
    valid: dict[str, set[str]] = {}
    for record in updated["evidence"]:
        if record["id"] not in valid_ids:
            continue
        kind = record["type"]
        if (kind == "ci" and required_jobs and record["details"] == ci_details
                and _matches_repository_url(record["url"], repository, f"actions/runs/{runs[0]['id']}" if queued else pr_path)):
            valid.setdefault(record["ac_id"], set()).add(kind)
            continue
        if kind in {"test", "ci"}:
            names = record["details"].get("step_names")
            # Evidence recorded before a transfer names the other baked slug of the same job URL.
            matching = [
                job for job in jobs if job_runs[job["id"]]["event"] != "pull_request_target"
                if _matches_repository_url(record["url"], repository, f"actions/runs/{job['run_id']}/job/{job['id']}")
            ]
            if (not isinstance(names, list) or not names or not all(isinstance(name, str) and name for name in names)
                    or len(matching) != 1):
                continue
            job = matching[0]
            if not _execution_succeeded(job, merged_at=merged_at, not_before=job_runs[job["id"]]["run_started_at"]):
                continue
            steps = job.get("steps")
            if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
                continue
            if not all(
                len(found := [step for step in steps if step.get("name") == name]) == 1
                and _execution_succeeded(found[0], merged_at=merged_at, not_before=job["started_at"], not_after=job["completed_at"])
                for name in names
            ):
                continue
            mapped.setdefault(record["ac_id"], []).append({
                "evidence_id": record["id"], "type": kind, "job_id": job["id"], "check": job["name"],
                "step_names": names, "url": job["html_url"],
            })
        valid.setdefault(record["ac_id"], set()).add(kind)

    criteria = []
    for criterion in updated["ac_snapshot"]["criteria"]:
        if not criterion["applicable"] or tl.STATE_RANK[criterion["due_state"]] > tl.STATE_RANK["CLEANED_UP"]:
            continue
        ac_id = criterion["id"]
        required_types = set(criterion["required_evidence"])
        valid_types = valid.setdefault(ac_id, set())
        executed = mapped.get(ac_id, [])
        if "ci" in required_types - valid_types:
            if executed:
                source = executed[0]
                source_run = job_runs[source["job_id"]]
                updated, evidence = tl.add_evidence(
                    updated, ac_id=ac_id, evidence_type="ci", summary="Verified execution of mapped criterion steps",
                    url=source["url"], commit=head, recorded_at=now,
                    details={"step_names": source["step_names"], "source_evidence_id": source["evidence_id"],
                             "run_id": source_run["id"], "run_attempt": source_run["run_attempt"],
                             "merge_sha": merge,
                             "execution_sha256": execution_sha256},
                )
                valid_types.add("ci")
                executed.append({**source, "type": "ci", "evidence_id": evidence["id"]})
            elif record_delivery_evidence and required_jobs:
                updated, _ = tl.add_evidence(
                    updated, ac_id=ac_id, evidence_type="ci",
                    summary="Verified required merge-group CI checks" if queued else "Verified required PR CI checks",
                    url=ci_url, commit=head, recorded_at=now, details=ci_details,
                )
                valid_types.add("ci")
        if record_delivery_evidence and not cleanup_residual and "cleanup" in required_types - valid_types:
            updated, _ = tl.add_evidence(
                updated, ac_id=ac_id, evidence_type="cleanup", summary="Verified merged PR worktree and branches are gone",
                url=pull["html_url"], commit=head, recorded_at=now, details={"merge_sha": merge, **cleanup},
            )
            valid_types.add("cleanup")
        missing = sorted(required_types - valid_types)
        criteria.append({"ac_id": ac_id, "passed": not missing, "missing": missing, "executed": executed})
    evaluation = tl.evaluate(updated, observation)
    report = {
        "observed_at": observation["observed_at"],
        "repository": repository, "issue": updated["identity"]["github_issue_number"], "pr": pr_number,
        "head_sha": head, "merge_sha": merge, **run_details,
        "execution_sha256": execution_sha256, "execution": execution, "criteria": criteria,
        "criteria_passed": bool(criteria) and all(item["passed"] for item in criteria),
        "cleanup_residual": cleanup_residual, "blockers": evaluation["hard_blockers"],
    }
    checked = {item["id"] for item in tl.parse_issue_acceptance_criteria(github.get("issue", {}).get("body", ""))
               if item["checked"]}
    report["unchecked_criteria"] = [item["ac_id"] for item in criteria if item["ac_id"] not in checked]
    report["closure_ready"] = (
        report["criteria_passed"] and not cleanup_residual and evaluation["goal_reached"]
        and not evaluation["hard_blockers"] and not report["unchecked_criteria"]
    )
    if report["criteria_passed"] and not cleanup_residual and evaluation["goal_reached"] and not report["blockers"]:
        if report["unchecked_criteria"]:
            report["next_mutation"] = "sync-acs"
        elif github["issue"].get("state") == "OPEN":
            report["next_mutation"] = "close-issue"
    if any("test" in item["missing"] for item in criteria):
        report["execution_required"] = (
            "For each missing test proof, use task_closeout add-evidence with the current PR head, "
            "the exact successful job URL from execution.jobs, and details.step_names naming the successful criterion steps."
        )
    github["closeout_run"] = report
    if not report["criteria_passed"]:
        github["error"] = "CLOSEOUT_CRITERION_EXECUTION_OR_PROOF_MISSING"
    return updated, report


def validated_merged_criteria(ledger: Mapping[str, Any], observation: Mapping[str, Any]) -> dict[str, Any]:
    """Recompute closure proof instead of trusting copied receipt status flags."""
    from copy import deepcopy

    try:
        report = observation["github"]["closeout_run"]
        execution = report["execution"]
        if (report["observed_at"] != observation["observed_at"]
                or report["execution_sha256"] != tl.digest(execution)):
            raise ObservationRefusal("CLOSEOUT_RECEIPT_STALE_OR_MISMATCHED")
        # Legacy single-run receipts still require a real merge-group event.
        queued = "run" in execution
        if (queued and ("runs" in execution or "queue_enabled" in execution)) or (
            not queued and execution.get("queue_enabled") is not False
        ):
            raise ObservationRefusal("CLOSEOUT_RECEIPT_STALE_OR_MISMATCHED")
        _, verified = merged_run_evidence(
            ledger, deepcopy(observation), pull=execution["pull"],
            run=execution.get("run"), pr_runs=execution.get("runs"), queue_enabled=execution.get("queue_enabled"),
            jobs=execution["jobs"], check_runs=execution.get("check_runs"), now=observation["observed_at"],
        )
        fields = ("run_id", "run_attempt", "run_url") if queued else ("runs",)
        for key in ("repository", "issue", "pr", "head_sha", "merge_sha", *fields):
            if type(report[key]) is not type(verified[key]) or report[key] != verified[key]:
                raise ObservationRefusal("CLOSEOUT_RECEIPT_STALE_OR_MISMATCHED")
        return verified
    except ObservationRefusal:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ObservationRefusal("CLOSEOUT_RECEIPT_MISSING_OR_INVALID") from exc
