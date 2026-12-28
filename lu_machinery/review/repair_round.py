"""One repair-verification review round per lineage, ever, outside the review budget.

A PR approved at head A in its last reviewed round can still need a new head N:
CI failed after the approval, or a base-branch change conflicts with it. The
budget may be spent by then, and a recorded rejection or the end of the budget
is never approval. This round lets the recorder admit one more round at N
without a request PR. Approved design: CTO proposal, Sol 6.1 APPROVE WITH
CHANGES (advisory task cto-7923-adv-clog-sol, item 3a and 3c). It replaces the
budget extension's request on the default branch.

Admission, at the recorder and in the pre-dispatch ``budget-check``:

1. Approved. The PR's review lineage before N passes ``review_lineage``: every
   run terminal and published, and A's APPROVE the latest verdict of every
   seat, with as many seats as the profile needs. A is the PR's latest
   reviewed head. An unpublished run that a later verdict of its own seat,
   at another head before N, supersedes is listed in the receipt, never
   dropped; an approval at N supersedes nothing.
2. Classified. Every commit on the first-parent path from N back to A is one
   of: a Git-proven clean merge of the default branch; a conflicted merge of
   it whose tree differs from Git's own merge of its two parents only in the
   paths Git reports conflicted (``git merge-tree --name-only``); or an
   ordinary commit. A path of clean and conflicted merges with at least one
   conflict is a ``conflict-resolution``. A path of clean merges and ordinary
   commits is a ``ci-fix`` only when a failed CI run is tied to A: a failed
   PR run at head A, or a failed merge-queue run of this PR whose candidate
   tree equals Git's merge of its queue base with A. Anything else is
   unclassifiable and refuses: escalate to the CTO.
3. Unused. The lineage has no receipt for another round. Its keys are the
   repository and PR, the head branch, and every issue the PR closes; one
   receipt per key. A receipt for this same PR, approved head and candidate
   is the same round (a second seat, or a retried publication).

The recorder writes the admission receipt for every key before it posts the
verdict and marks it consumed after posting. Receipts are never removed: no
approval, replacement PR or session replenishes the round. The receipt binds
A, N and the complete repair delta (its commits, classification, evidence and
the SHA-256 of ``git diff --binary --full-index A N``), which the round's
reviewer covers with the callers, invariants and weakened tests it affects.
Cooperative threat model, as in ``bounded_advisory``: a process that can
rewrite the receipts, task records or GitHub's records is outside it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.opsec import prepublish
from lu_machinery.orchestration.fleet_repos import (
    FleetRepoError,
    ascii_repo_slug,
    repository_identity,
    repository_slugs,
    same_repository,
)
from lu_machinery.orchestration.integration_sweep import SHA
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.review_lineage import (
    LineageRefused,
    check_lineage,
    is_approved_comment_marker,
    lineage_runs,
    superseded_runs,
)
from lu_machinery.review.security_paths import is_security_sensitive_change
from lu_machinery.review.target_resolution import is_test_path
from lu_machinery.review.verdict_parser import (
    _structured_explanation,
    _top_level_json_values,
    declares_incomplete_review,
    declares_missing_capabilities,
    load_findings_json,
)

RECEIPT_DIR = "review-repair-rounds"
RECEIPT_SCHEMA = "review-repair-round.v1"
CI_FIX = "ci-fix"
CONFLICT_RESOLUTION = "conflict-resolution"
MAX_REPAIR_COMMITS = 20
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out"})
# Only the required CI workflow's PR and merge-queue runs are CI evidence; a manual or other run is not.
# The workflows are the repository's own ``required_workflow`` (a path or a list) in lu_machinery/config/fleet_repos.yaml.
DEFAULT_REQUIRED_WORKFLOW = ".github/workflows/ci.yml"
WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml\Z")
CI_EVENTS = frozenset({"pull_request", "merge_group"})
# The round's reviewer verifies the complete delta is only the repair, bound to its digest.
REPAIR_VERIFIED = re.compile(r"(?m)^\s*REPAIR_VERIFIED:\s*([0-9a-f]{64})\s*$")
GIT_TIMEOUT_S = 60.0

# Typed refusal reasons.
LINEAGE = "lineage"
UNCLASSIFIABLE = "unclassifiable"
EVIDENCE = "evidence"
SPENT = "spent"
VERIFICATION = "verification"


class RepairRefused(recorder.RecordError):
    """A repair-verification round condition failed; ``reason`` names which one."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"REPAIR_ROUND_REFUSED[{reason}]: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class GitHubReads:
    """The GitHub facts a CI-fix classification reads; injectable for tests."""

    failed_runs: Callable[[str], list[dict[str, Any]]]
    queue_runs: Callable[[], list[dict[str, Any]]]
    commit_tree: Callable[[str], str | None]
    closing_issues: Callable[[], list[int]]


def github_reads(repository: str, number: int) -> GitHubReads:
    """Live reads through the recorder's GitHub client."""

    def runs(query: str) -> list[dict[str, Any]]:
        data = recorder._run_json(["gh", "api", f"repos/{repository}/actions/runs?{query}&per_page=100"])
        found = data.get("workflow_runs") if isinstance(data, dict) else None
        return [run for run in found if isinstance(run, dict)] if isinstance(found, list) else []

    def commit_tree(sha: str) -> str | None:
        data = recorder._run_json(["gh", "api", f"repos/{repository}/git/commits/{sha}"])
        tree = data.get("tree") if isinstance(data, dict) else None
        value = tree.get("sha") if isinstance(tree, dict) else None
        return value if isinstance(value, str) and SHA.fullmatch(value) else None

    def closing_issues() -> list[int]:
        data = recorder._run_json(
            ["gh", "pr", "view", str(number), "--repo", repository, "--json", "closingIssuesReferences"]
        )
        refs = data.get("closingIssuesReferences") if isinstance(data, dict) else None
        if not isinstance(refs, list):
            raise RepairRefused(LINEAGE, f"PR #{number} closing issues unavailable")
        return sorted({ref["number"] for ref in refs if isinstance(ref, dict) and isinstance(ref.get("number"), int)})

    return GitHubReads(
        failed_runs=lambda sha: runs(f"head_sha={sha}"),
        queue_runs=lambda: runs("event=merge_group"),
        commit_tree=commit_tree,
        closing_issues=closing_issues,
    )


def _run_git(command: list[str], env: Mapping[str, str], ok: tuple[int, ...]) -> tuple[int, bytes]:
    try:
        proc = subprocess.run(command, capture_output=True, env=dict(env), check=False, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RepairRefused(UNCLASSIFIABLE, f"git {command[-1]} unavailable: {type(exc).__name__}") from None
    if proc.returncode not in ok:
        raise RepairRefused(UNCLASSIFIABLE, "a git step failed for the repair delta")
    return proc.returncode, proc.stdout


def _git(repo_root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> tuple[int, str]:
    """One bounded Git read with the recorder's isolation; another exit code proves nothing."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1"})
    command = ["git", "-C", str(repo_root), "-c", "core.commitGraph=false", "--no-replace-objects", *args]
    code, out = _run_git(command, env, ok)
    return code, out.decode("utf-8", "replace")


def _merge_tree(repo_root: Path, *args: str, compare: str | None = None) -> tuple[int, list[str], set[str] | None]:
    """``git merge-tree --write-tree`` in a throwaway object store (it writes the merged tree).

    Returns its exit code, its output lines and, when ``compare`` names a tree,
    the paths where Git's merge differs from it.
    """
    try:
        with recorder.isolated_object_store(repo_root) as env:
            code, out = _run_git(["git", "merge-tree", "--write-tree", "--no-messages", *args], env, (0, 1))
            lines = out.decode("utf-8", "replace").splitlines()
            changed = None
            if compare is not None and lines and SHA.fullmatch(lines[0]):
                _, diff = _run_git(["git", "diff", "--name-only", "--no-renames", lines[0], compare], env, (0,))
                changed = {line for line in diff.decode("utf-8", "replace").splitlines() if line}
    except OSError:
        raise RepairRefused(UNCLASSIFIABLE, "the object store is unavailable for the repair delta") from None
    return code, lines, changed


@dataclass
class RepairDelta:
    approved: str
    candidate: str
    commits: list[dict[str, Any]] = field(default_factory=list)

    @property
    def kinds(self) -> set[str]:
        return {commit["kind"] for commit in self.commits}


def _conflict_resolution(repo_root: Path, entry: Mapping[str, Any]) -> list[str] | None:
    """The conflicted paths a merge resolves, when its tree differs from Git's merge only there."""
    parents = [parent["sha"] for parent in entry["parents"]]
    tree = entry["commit"]["tree"]["sha"]
    code, lines, edited = _merge_tree(repo_root, "--name-only", *parents, compare=tree)
    if code != 1 or not lines or not SHA.fullmatch(lines[0]) or edited is None:
        return None
    conflicted = sorted({line for line in lines[1:] if line})
    if not conflicted or not edited <= set(conflicted):
        return None
    return conflicted


def classify_delta(repo_root: Path, *, approved: str, candidate: str, base_tip: str) -> RepairDelta:
    """Each commit on the first-parent path from ``candidate`` back to ``approved``, typed."""
    delta = RepairDelta(approved, candidate)
    current = candidate
    deadline = time.monotonic() + recorder.BRANCH_FACTS_TIMEOUT_S
    while current != approved:
        if len(delta.commits) >= MAX_REPAIR_COMMITS:
            raise RepairRefused(
                UNCLASSIFIABLE, f"{candidate} is not within {MAX_REPAIR_COMMITS} first-parent commits of {approved}"
            )
        try:
            entry = recorder._read_commit_entries(repo_root, [current], deadline=deadline)[0]
        except recorder.RecordError:
            raise RepairRefused(UNCLASSIFIABLE, f"commit {current} is not available locally; fetch and retry") from None
        parents = [parent["sha"] for parent in entry["parents"]]
        if not parents:
            raise RepairRefused(UNCLASSIFIABLE, f"{candidate} does not descend from the approved head {approved}")
        item: dict[str, Any] = {"sha": current}
        if len(parents) == 1:
            item["kind"] = "commit"
        elif len(parents) == 2:
            on_base = _git(repo_root, "merge-base", "--is-ancestor", parents[1], base_tip, ok=(0, 1))[0] == 0
            if not on_base:
                raise RepairRefused(UNCLASSIFIABLE, f"merge {current} brings in {parents[1]}, which is not on the base")
            if recorder._clean_merge_source(entry, base_tip, checkout=repo_root) == recorder.CLEAN_BASE_MERGE:
                item["kind"] = "clean-merge"
            else:
                conflicted = _conflict_resolution(repo_root, entry)
                if conflicted is None:
                    raise RepairRefused(
                        UNCLASSIFIABLE,
                        f"merge {current} changes more than the paths its conflict left unresolved, or has no conflict",
                    )
                item.update(kind="conflict-merge", conflicted_paths=conflicted)
        else:
            raise RepairRefused(UNCLASSIFIABLE, f"commit {current} has {len(parents)} parents")
        delta.commits.append(item)
        current = parents[0]
    if not delta.commits:
        raise RepairRefused(UNCLASSIFIABLE, f"head {candidate} is the approved head; nothing to verify")
    return delta


def _registry_entry(repository: str) -> tuple[Any, Mapping[str, Any]] | None:
    """The fleet_repos.yaml row either baked slug of *repository* names, bound to its active slug; None if unregistered."""
    # Imported here to keep the publisher out of this module's import closure.
    from lu_machinery.publish.github import _fleet_catalog_entry

    try:
        entry: tuple[Any, Mapping[str, Any]] | None = _fleet_catalog_entry(repository, os.environ, bind_inactive=True)
    except prepublish.PublishBlocked as exc:
        raise RepairRefused(EVIDENCE, f"the repository allowlist cannot resolve {repository} ({exc})") from None
    return entry


def required_workflows(repository: str) -> tuple[str, ...]:
    """The repository's required CI workflows: its row's ``required_workflow`` (a path or a list), else ci.yml."""
    entry = _registry_entry(repository)
    value = entry[1].get("required_workflow", DEFAULT_REQUIRED_WORKFLOW) if entry else DEFAULT_REQUIRED_WORKFLOW
    items = value if isinstance(value, list) and value else [value] if isinstance(value, str) else None
    if (
        items is None
        or not all(isinstance(item, str) and WORKFLOW_PATH.match(item) for item in items)
        or len(set(items)) != len(items)
    ):
        raise RepairRefused(
            EVIDENCE,
            f"{repository}'s required_workflow is not a .github/workflows/ file or a non-empty list of distinct ones",
        )
    return tuple(items)


def _required_failure(run: Mapping[str, Any], workflows: Collection[str]) -> bool:
    """A failed run of any required CI workflow on a PR or merge-queue event."""
    path = str(run.get("path") or "").split("@", 1)[0]
    return path in workflows and run.get("event") in CI_EVENTS and run.get("conclusion") in FAILED_CONCLUSIONS


def failed_runs_for(
    approved: str, *, number: int, repo_root: Path, github: GitHubReads, workflows: Collection[str]
) -> list[dict[str, Any]]:
    """Failed runs of any of ``workflows`` of the approved head itself, or of this PR's merge-queue candidate built from it."""
    tied = [
        {"run_id": run.get("id"), "event": run.get("event"), "conclusion": run.get("conclusion")}
        for run in github.failed_runs(approved)
        if run.get("head_sha") == approved and _required_failure(run, workflows) and run.get("event") == "pull_request"
    ]
    queue = re.compile(rf"gh-readonly-queue/[^/]+(?:/[^/]+)*/pr-{number}-([0-9a-f]{{40}})\Z")
    for run in github.queue_runs():
        match = queue.match(str(run.get("head_branch") or ""))
        if (
            not match
            or not _required_failure(run, workflows)
            or run.get("event") != "merge_group"
            or not SHA.fullmatch(str(run.get("head_sha")))
        ):
            continue
        # The squash candidate holds exactly the queue base merged with this head.
        try:
            code, lines, _ = _merge_tree(repo_root, match[1], approved)
        except RepairRefused:
            continue
        expected = lines[0] if lines else ""
        if code == 0 and SHA.fullmatch(expected) and github.commit_tree(str(run["head_sha"])) == expected:
            tied.append({"run_id": run.get("id"), "event": "merge_group", "conclusion": run.get("conclusion")})
    return tied


def _diff_sha256(repo_root: Path, approved: str, candidate: str) -> str:
    """The SHA-256 of the complete repair delta's bytes."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1"})
    command = ["git", "-C", str(repo_root), "--no-replace-objects", "diff", "--binary", "--full-index"]
    _, out = _run_git([*command, "--no-renames", "--no-ext-diff", "--no-textconv", approved, candidate], env, (0,))
    return hashlib.sha256(out).hexdigest()


def lineage_keys(repository: str, number: int, branch: str, issues: Sequence[int]) -> list[str]:
    repo = ascii_repo_slug(repository, strip=False)
    if repo is None:
        raise RepairRefused(SPENT, f"repair repository must be an ASCII owner/name: {repository!r}")
    try:
        identity = str(repository_identity(repo))
        legacy = {slug.casefold() for slug in repository_slugs(repo)}
    except FleetRepoError:
        raise RepairRefused(SPENT, "fleet repository identity is unavailable") from None
    # Reserve the legacy keys too so overlapping releases share the same one-round limit.
    return sorted({
        key
        for name in {identity, *legacy}
        for key in (f"pr:{name}#{number}", f"branch:{name}:{branch}", *(f"issue:{name}#{issue}" for issue in issues))
    })


def _receipt_path(root: Path, key: str) -> Path:
    return root / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]}.json"


def _read_receipt(path: Path) -> dict[str, Any] | None:
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RepairRefused(SPENT, f"repair receipt {path.name} unreadable: {exc}") from None
    if not isinstance(data, dict) or data.get("schema") != RECEIPT_SCHEMA:
        raise RepairRefused(SPENT, f"repair receipt {path.name} is not a {RECEIPT_SCHEMA} record")
    return data


def _same_round(receipt: Mapping[str, Any], *, repository: str, number: int, approved: str, candidate: str) -> bool:
    receipt_repo = ascii_repo_slug(receipt.get("repository"), strip=False)
    target_repo = ascii_repo_slug(repository, strip=False)
    return (
        receipt_repo is not None
        and target_repo is not None
        and same_repository(receipt_repo, target_repo)
        and receipt.get("pr") == number
        and receipt.get("approved_head") == approved
        and receipt.get("candidate_head") == candidate
    )


def repair_heads(receipt_root: Path, *, repository: str, number: int, branch: str) -> frozenset[str]:
    """Candidate heads this PR's repair round admitted: they consume no budgeted round."""
    repo = ascii_repo_slug(repository, strip=False)
    if repo is None:
        return frozenset()
    receipts = [_read_receipt(_receipt_path(receipt_root, key)) for key in lineage_keys(repo, number, branch, ())]
    heads = frozenset(
        str(item["candidate_head"])
        for item in receipts
        if item and same_repository(item.get("repository"), repo) and item.get("pr") == number
    )
    if len(heads) > 1:
        raise RepairRefused(SPENT, f"repair receipts name conflicting rounds for PR #{number}")
    return heads


def admit_repair_round(
    *,
    repository: str,
    number: int,
    branch: str,
    head: str,
    comments: Sequence[Mapping[str, Any]],
    login: str,
    task_root: Path,
    repo_root: Path,
    receipt_root: Path,
    github: GitHubReads | None = None,
    fetch: bool = True,
) -> dict[str, Any]:
    """The receipt of the lineage's one repair round at ``head``, or a refusal. Reads only."""
    if github is None:
        # Lineage keys and receipts keep the stored spelling; GitHub is read at the row's active slug.
        entry = _registry_entry(repository)
        github = github_reads(entry[0].active_github if entry else repository, number)
    comments = recorder.review_comments(comments)
    others = [marker for _, marker in recorder._trusted_markers(comments, login) if marker["sha"] != head]
    if not others:
        raise RepairRefused(LINEAGE, f"PR #{number} has no reviewed head before {head}")
    approved = others[-1]["sha"]
    keys = lineage_keys(repository, number, branch, github.closing_issues())
    # Every key is checked: one receipt of another round anywhere spends the lineage.
    found = {key: _read_receipt(_receipt_path(receipt_root, key)) for key in keys}
    for key, receipt in found.items():
        if receipt is not None and not _same_round(
            receipt, repository=repository, number=number, approved=approved, candidate=head
        ):
            raise RepairRefused(
                SPENT,
                f"lineage {key} used its one repair round at PR #{receipt.get('pr')} "
                f"({receipt.get('approved_head')} to {receipt.get('candidate_head')}); escalate to the CTO",
            )
    try:
        runs = lineage_runs(task_root, repository=repository, number=number, branch=branch)
        seats = check_lineage(
            runs=runs, comments=comments, login=login, approved=approved, exclude_head=head,
            **recorder.head_approval_context(repo_root, approved, repository=repository, fetch=fetch),
        )
    except LineageRefused as exc:
        raise RepairRefused(
            LINEAGE, f"the last reviewed head {approved} is not an approval of record: {exc.detail}"
        ) from None
    # Listed, never dropped: each unpublished run that its seat's later verdict superseded.
    superseded = superseded_runs(runs=runs, comments=comments, login=login, exclude_head=head)
    prior = next((receipt for receipt in found.values() if receipt is not None), None)
    if prior is not None:
        # A retry of the round admitted here: the lineage is checked again above, its receipt
        # stands, and any key it lacks is added.
        keys = sorted({*prior.get("lineage_keys", ()), *keys})
        return {
            **prior,
            "lineage_keys": keys,
            "approved_seats": seats,
            "superseded_runs": superseded,
            "same_round": True,
        }
    base_tip, _ = recorder.default_branch_review_base(repo_root, head, fetch=fetch)
    delta = classify_delta(repo_root, approved=approved, candidate=head, base_tip=base_tip)
    kinds = delta.kinds
    evidence: dict[str, Any] = {}
    if "conflict-merge" in kinds and kinds <= {"conflict-merge", "clean-merge"}:
        kind = CONFLICT_RESOLUTION
        evidence["conflicted_paths"] = sorted(
            {path for commit in delta.commits for path in commit.get("conflicted_paths", ())}
        )
    elif "commit" in kinds and kinds <= {"commit", "clean-merge"}:
        kind = CI_FIX
        workflows = required_workflows(repository)
        runs = failed_runs_for(approved, number=number, repo_root=repo_root, github=github, workflows=workflows)
        if not runs:
            raise RepairRefused(
                EVIDENCE,
                f"no failed CI run is tied to the approved head {approved} (its own PR run, or this PR's "
                f"merge-queue candidate built from it, of {', '.join(workflows)}); a change after approval without one escalates",
            )
        evidence["failed_runs"] = runs
    else:
        raise RepairRefused(
            UNCLASSIFIABLE,
            f"the change after approval mixes {sorted(kinds)}; only a CI fix or a conflict resolution "
            "is verified outside the budget, so escalate to the CTO",
        )
    return {
        "schema": RECEIPT_SCHEMA,
        "repository": repository,
        "pr": number,
        "branch": branch,
        "lineage_keys": keys,
        "approved_head": approved,
        "approved_seats": seats,
        "superseded_runs": superseded,
        "candidate_head": head,
        "class": kind,
        "commits": delta.commits,
        "delta_sha256": _diff_sha256(repo_root, approved, head),
        **evidence,
        "state": "admitted",
    }


def _write_json(path: Path, data: Mapping[str, Any], *, exclusive: bool) -> None:
    payload = (json.dumps(data, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if exclusive:
        target = path
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    else:
        descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        target = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if not exclusive:
            os.replace(target, path)
    finally:
        if not exclusive:
            target.unlink(missing_ok=True)


def record_admission(receipt_root: Path, receipt: Mapping[str, Any]) -> None:
    """Write the admission receipt under every lineage key that lacks it; a key held by another round refuses.

    A retry completes the keys an interrupted attempt left unwritten, so the
    round is spent under every key before its verdict is posted.
    """
    receipt_root.mkdir(parents=True, exist_ok=True)
    body = {key: value for key, value in receipt.items() if key != "same_round"}
    stamped = {**body, "admitted_at": body.get("admitted_at") or datetime.now(UTC).isoformat(timespec="seconds")}
    written: list[Path] = []
    for key in receipt["lineage_keys"]:
        path = _receipt_path(receipt_root, key)
        try:
            _write_json(path, {**stamped, "state": "admitted"}, exclusive=True)
        except FileExistsError:
            existing = _read_receipt(path)
            if existing and _same_round(
                existing,
                repository=str(receipt["repository"]),
                number=int(receipt["pr"]),
                approved=str(receipt["approved_head"]),
                candidate=str(receipt["candidate_head"]),
            ):
                continue
            for done in written:
                done.unlink(missing_ok=True)
            raise RepairRefused(
                SPENT, f"lineage {key} took its repair round concurrently; escalate to the CTO"
            ) from None
        written.append(path)


def receipt_at(receipt_root: Path, *, repository: str, number: int, branch: str, head: str) -> dict[str, Any] | None:
    """This PR's repair-round receipt when ``head`` is its candidate, else None."""
    repo = ascii_repo_slug(repository, strip=False)
    if repo is None:
        return None
    admitted = None
    for key in lineage_keys(repo, number, branch, ()):
        receipt = _read_receipt(_receipt_path(receipt_root, key))
        if (
            receipt
            and same_repository(receipt.get("repository"), repo)
            and receipt.get("pr") == number
            and receipt.get("candidate_head") == head
        ):
            # An interrupted alias backfill can leave an admitted copy of an already consumed round.
            if receipt.get("state") == "consumed":
                return receipt
            admitted = admitted or receipt
    return admitted


def require_repair_verified(reply: str, receipt: Mapping[str, Any]) -> None:
    """An APPROVE in the repair round names the delta it verified as only the repair.

    A whole ``code-review-findings.v1`` reply attests only in the lines of its
    ``overall.explanation``, the reviewer's statement about the change; a finding describes a
    defect and never attests (#12726). Any other reply is read whole, line by line.
    """
    explanation = _structured_explanation(reply)
    attested = REPAIR_VERIFIED.findall(reply if explanation is None else explanation)
    if attested != [receipt.get("delta_sha256")]:
        raise RepairRefused(
            VERIFICATION,
            "an APPROVE in the repair round needs exactly one line "
            f"`REPAIR_VERIFIED: {receipt.get('delta_sha256')}`, the reviewer's statement that the complete "
            "delta is only the repair it names; a structured reply carries it in overall.explanation",
        )


def record_consumption(receipt_root: Path, receipt: Mapping[str, Any], *, comment: str) -> None:
    """Mark the round consumed once its verdict is posted; the receipt itself is never removed."""
    for key in receipt["lineage_keys"]:
        path = _receipt_path(receipt_root, key)
        current = _read_receipt(path)
        if current is None or current.get("state") == "consumed":
            continue
        _write_json(
            path,
            {
                **current,
                "state": "consumed",
                "verdict_comment": comment,
                "consumed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
            exclusive=False,
        )


# Repeat-review packet builder (machinery#3908, point 2 / AC-03)

REPEAT_PACKET_SCHEMA = "repeat-review-packet.v1"
FALLBACK_INCOMPLETE_PREVIOUS = "previous_round_incomplete"
FALLBACK_MAIN_TOUCHED_PR = "main_touched_pr_files"
FALLBACK_CONFLICT_RESOLUTION = "conflict_resolution"
FALLBACK_ADDED_FILES = "repair_added_files"
FALLBACK_GREW_OVER_HALF = "repair_grew_over_half"
FALLBACK_PROTECTION_BOUNDARY = "protection_boundary_changed"

_DETAILS_REPLY_PREFIX = "<details><summary>Reviewer's reply</summary>\n\n"
_WITHHELD_FINDINGS_RE = re.compile(r"(?m)^Withheld findings:\s*(\d+|unknown)\s*$")
_RANGE_DIFF_HEADER_RE = re.compile(r"^\s*(?:\d+|-):\s+([0-9a-f]+|-+)\s+([=!<>])\s+(?:\d+|-):\s+([0-9a-f]+|-+)\s*(.*)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PLAIN_PATH_RE = re.compile(r"[A-Za-z0-9._/@+=,~-]+")
_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:function\s+([A-Za-z_$][\w$]*)\s*\("
    r"|(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>\s*\{"
    r"|([A-Za-z_$][\w$]*)\s*\(\)\s*\{)"
)
_API_ROUTE_RE = re.compile(r"/api/[A-Za-z0-9_./:-]+")
_GENERIC_ATTR_METHODS = frozenset({
    "add", "append", "clear", "close", "copy", "count", "decode", "encode", "endswith", "extend", "findall", "format",
    "fullmatch", "get", "group", "groups", "index", "items", "join", "keys", "lower", "lstrip", "match", "pop", "read",
    "replace", "rstrip", "search", "setdefault", "sort", "split", "splitlines", "startswith", "strip", "sub", "update",
    "upper", "values", "write",
})
_GENERIC_CALLER_NAMES = frozenset({
    "add", "check", "close", "delete", "format", "get", "load", "open", "parse", "read", "remove", "render", "run",
    "save", "set", "start", "stop", "update", "write",
})
_OPEN_DISPOSITIONS = frozenset({"wrong", "no_live_trigger", "not_applicable", "contested", "open", "in_scope_blocker"})
_DIFF_SAFE_FLAGS = ("--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none")
_MAX_FULL_FUNCTION_LINES, _MONOLITH_HEADER_LINES, _MONOLITH_WINDOW_RADIUS = 260, 25, 50


def _inert_path(path: str) -> str:
    return path if _PLAIN_PATH_RE.fullmatch(path) else json.dumps(path, ensure_ascii=True).replace("`", "\\u0060")


def _fence(text: str, lang: str = "") -> str:
    runs = [len(m.group(0)) for m in re.finditer(r"`+", text)]
    marker = "`" * max(3, (max(runs) + 1) if runs else 3)
    return f"{marker}{lang}\n{text if text.endswith(chr(10)) else text + chr(10)}{marker}"


def _resolve_commit(repo_root: Path, ref: str, *, label: str) -> str:
    if not ref or ref.startswith("-") or any(ord(ch) < 0x20 for ch in ref):
        raise RepairRefused(UNCLASSIFIABLE, f"{label} revision invalid: {ref!r}")
    sha = _git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")[1].strip()
    if not is_commit_id(sha):
        raise RepairRefused(UNCLASSIFIABLE, f"{label} did not resolve to a commit id")
    return sha


def _tree_blobs(repo_root: Path, commit: str) -> dict[str, str]:
    code, listing = _git(repo_root, "ls-tree", "-r", "-z", "--full-tree", commit, ok=(0, 1))
    if code != 0 or not listing:
        return {}
    return {
        name: parts[2]
        for entry in listing.split("\x00") if entry
        for meta, _, name in (entry.partition("\t"),)
        if len(parts := meta.split(" ")) == 3 and parts[1] == "blob" and parts[0] in {"100644", "100755"}
    }


def _read_blob_text(
    repo_root: Path, commit: str, path: str, cache: dict[tuple[str, str], str | None],
    *, tree_index: Mapping[str, str] | None = None,
) -> str | None:
    if (key := (commit, path)) in cache:
        return cache[key]
    oid = (tree_index if tree_index is not None else _tree_blobs(repo_root, commit)).get(path)
    if oid is None:
        return cache.setdefault(key, None)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1"})
    _, raw = _run_git(["git", "-C", str(repo_root), "--no-replace-objects", "cat-file", "blob", oid], env, (0,))
    cache[key] = None if b"\x00" in raw[:8192] else raw.decode("utf-8", "replace")
    return cache[key]


def _numstat(
    repo_root: Path, start: str, end: str, *, paths: Sequence[str] | None = None
) -> tuple[dict[str, tuple[int, int]], int, int]:
    if paths is not None and not paths:
        return {}, 0, 0
    _, out = _git(repo_root, "diff", "--numstat", "-z", *_DIFF_SAFE_FLAGS, start, end, "--", *(paths or ()))
    stats: dict[str, tuple[int, int]] = {}
    ins_total = del_total = 0
    for entry in out.split("\x00"):
        parts = entry.split("\t", 2)
        if len(parts) == 3:
            ins, dels = (int(parts[0]) if parts[0].isdigit() else 0), (int(parts[1]) if parts[1].isdigit() else 0)
            stats[parts[2]] = (ins, dels)
            ins_total, del_total = ins_total + ins, del_total + dels
    return stats, ins_total, del_total


def _unquote_git_path(raw: str) -> str:
    if not (raw.startswith('"') and raw.endswith('"') and len(raw) >= 2):
        return raw
    out, body, idx = bytearray(), raw[1:-1], 0
    escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
    while idx < len(body):
        if body[idx] != "\\":
            out += body[idx].encode("utf-8")
            idx += 1
        elif (nxt := body[idx + 1 : idx + 2]) in escapes:
            out.append(escapes[nxt])
            idx += 2
        elif re.fullmatch(r"[0-7]{3}", body[idx + 1 : idx + 4]):
            out.append(int(body[idx + 1 : idx + 4], 8))
            idx += 4
        else:
            out.append(ord(nxt or "\\"))
            idx += 2
    return out.decode("utf-8", "replace")


def _parse_fix_hunks(
    repo_root: Path, prev_head: str, head: str, paths: Sequence[str]
) -> tuple[dict[str, list[tuple[int, int, int, int]]], dict[str, list[tuple[int, str]]]]:
    if not paths:
        return {}, {}
    _, patch = _git(
        repo_root, "-c", "core.quotePath=true", "diff", "--no-color", "--text", *_DIFF_SAFE_FLAGS,
        "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/", "--inter-hunk-context=0", "-U0",
        prev_head, head, "--", *paths,
    )
    hunks: dict[str, list[tuple[int, int, int, int]]] = {}
    changed_lines: dict[str, list[tuple[int, str]]] = {}
    current: str | None = None
    old_path, old_line, new_line, old_left, new_left = "", 0, 0, 0, 0
    for line in patch.splitlines():
        if old_left or new_left:
            if line.startswith("-") and old_left:
                if current is not None:
                    changed_lines.setdefault(current, []).append((old_line, line[1:]))
                old_line, old_left = old_line + 1, old_left - 1
            elif line.startswith("+") and new_left:
                if current is not None:
                    changed_lines.setdefault(current, []).append((new_line, line[1:]))
                new_line, new_left = new_line + 1, new_left - 1
            elif line.startswith(" ") and old_left and new_left:
                old_line, new_line, old_left, new_left = old_line + 1, new_line + 1, old_left - 1, new_left - 1
        elif line.startswith("--- "):
            old_path = line[4:]
        elif line.startswith("+++ "):
            raw = old_path if line[4:] == "/dev/null" else line[4:]
            name = _unquote_git_path(raw[:-1] if raw.endswith("\t") else raw)
            current = name[2:] if name.startswith(("a/", "b/")) else name
        elif line.startswith("@@ ") and current is not None and (match := _HUNK_HEADER_RE.match(line)):
            old_s, old_c = int(match.group(1)), 1 if match.group(2) is None else int(match.group(2))
            new_s, new_c = int(match.group(3)), 1 if match.group(4) is None else int(match.group(4))
            hunks.setdefault(current, []).append((old_s, old_c, new_s, new_c))
            old_line, new_line, old_left, new_left = old_s, new_s, old_c, new_c
    return hunks, changed_lines


def _conflict_merges(repo_root: Path, mb_curr: str, prev_head: str, head: str) -> list[str]:
    _, out = _git(repo_root, "rev-list", "--merges", f"{mb_curr}..{head}", f"^{prev_head}")
    conflicts: list[str] = []
    for sha in (line.strip() for line in out.splitlines() if line.strip()):
        parents = _git(repo_root, "rev-list", "--parents", "-n", "1", sha)[1].strip().split()[1:]
        if len(parents) != 2 or any(
            _merge_tree(repo_root, parents[0], parents[1], compare=_git(repo_root, "rev-parse", f"{sha}^{{tree}}")[1].strip())[::2]
        ):
            conflicts.append(sha)
    return conflicts


def _range_diff_bundle(repo_root: Path, mb_prev: str, prev_head: str, mb_curr: str, head: str) -> dict[str, Any]:
    _, raw = _git(repo_root, "range-diff", "--no-color", "--no-dual-color", f"{mb_prev}..{prev_head}", f"{mb_curr}..{head}")
    entries, added_patches, dropped_commits = [], [], []
    for line in raw.splitlines():
        if (match := _RANGE_DIFF_HEADER_RE.match(line)) is None:
            continue
        old_sha, op, new_sha, subject = match.groups()
        subj = subject.strip()
        entries.append({"old_sha": old_sha, "op": op, "new_sha": new_sha, "subject": subj})
        if op == ">" and new_sha.strip("-"):
            _, patch = _git(repo_root, "show", "--no-color", "--patch", *_DIFF_SAFE_FLAGS, "--submodule=short", "--format=medium", new_sha)
            added_patches.append({"sha": new_sha, "subject": subj, "patch": patch.rstrip("\n")})
        elif op == "<" and old_sha.strip("-"):
            _, summary = _git(repo_root, "show", "--no-color", "--stat", "--no-renames", "--format=oneline", old_sha)
            dropped_commits.append({"sha": old_sha, "subject": subj, "stat": summary.rstrip("\n")})
    return {"range_diff": raw.rstrip("\n"), "commits": entries, "added_commit_patches": added_patches, "dropped_commits": dropped_commits}


def _parse_single_previous_reply(
    prev_reply: str, *, dispositions: Mapping[str, Mapping[str, Any]] | None = None
) -> tuple[bool, str | None, list[dict[str, Any]]]:
    if not prev_reply.strip():
        return False, "previous review reply missing", []
    inner = prev_reply.strip()
    if _DETAILS_REPLY_PREFIX in prev_reply:
        tail = prev_reply.partition(_DETAILS_REPLY_PREFIX)[2]
        inner = (tail.rpartition("\n\n</details>")[0] if "\n\n</details>" in tail else tail).strip()
    if (withheld := _WITHHELD_FINDINGS_RE.search(prev_reply)) and _DETAILS_REPLY_PREFIX not in prev_reply and is_approved_comment_marker(prev_reply):
        return (True, None, []) if withheld.group(1) == "0" else (False, f"previous reply withheld {withheld.group(1)} findings", [])
    try:
        payload: Any = load_findings_json(inner)
    except ValueError:
        try:
            cands = [v for v in _top_level_json_values(inner) if isinstance(v, dict) and v.get("schema_version") == "code-review-findings.v1"]
        except ValueError as exc:
            return False, f"previous reply is not valid findings JSON: {exc}", []
        if len(cands) != 1:
            return False, "previous reply does not contain one valid code-review-findings.v1 object", []
        payload = cands[0]
    if not isinstance(payload, dict) or payload.get("schema_version") != "code-review-findings.v1":
        return False, "previous reply does not match code-review-findings.v1", []
    overall, raw_findings = payload.get("overall"), payload.get("findings")
    if not isinstance(overall, dict) or not isinstance(raw_findings, list):
        return False, "previous reply lacks overall or findings", []
    if overall.get("review_complete") is not True or overall.get("correctness") == "uncertain" or declares_incomplete_review(inner, findings_payloads=[payload]) or declares_missing_capabilities(inner):
        return False, "previous round was incomplete, BLOCKED, or missing capabilities", []

    disp_map = dispositions or {}
    open_findings: list[dict[str, Any]] = []
    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        fid, priority = str(item.get("id") or ""), str(item.get("priority") or "")
        disp = disp_map.get(fid)
        disp_label = str(disp.get("label") or "").strip().lower() if isinstance(disp, Mapping) else ""
        if priority not in {"P0", "P1", "P2"} and disp_label not in _OPEN_DISPOSITIONS:
            continue
        raw_loc = item.get("location")
        loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
        entry: dict[str, Any] = {
            "id": fid, "priority": priority, "category": item.get("category"), "title": item.get("title"),
            "body": item.get("body"), "why_wrong": item.get("why_wrong"), "verbatim": item.get("verbatim"),
            "smallest_fix": item.get("smallest_fix"),
            "location": {"path": loc.get("path"), "start_line": loc.get("start_line"), "end_line": loc.get("end_line")},
            "trigger": item.get("trigger"), "origin": item.get("origin"),
        }
        if isinstance(disp, Mapping):
            entry["author_disposition"] = {"label": disp.get("label"), "evidence": disp.get("evidence")}
        open_findings.append(entry)
    return True, None, open_findings


def _parse_previous_reply(
    prev_reply: str | Sequence[str] | None, *, dispositions: Mapping[str, Mapping[str, Any]] | None = None
) -> tuple[bool, str | None, list[dict[str, Any]]]:
    """Parse one or more prior replies; fails closed if any seat's reply is missing, incomplete, or unparseable."""
    if prev_reply is None:
        return False, "previous review reply missing", []
    replies = [prev_reply] if isinstance(prev_reply, str) else list(prev_reply)
    if not replies:
        return False, "previous review reply missing", []
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for seat_idx, reply in enumerate(replies, start=1):
        complete, reason, findings = _parse_single_previous_reply(reply, dispositions=dispositions)
        if not complete:
            return False, reason, []
        for entry in findings:
            fid = entry["id"]
            out_entry = {**entry, "id": f"S{seat_idx}:{fid}"} if len(replies) > 1 and fid in seen_ids else entry
            seen_ids.add(out_entry["id"])
            merged.append(out_entry)
    return True, None, merged


def _map_line(prev_line: int, file_hunks: Sequence[tuple[int, int, int, int]]) -> int:
    delta = 0
    for old_s, old_c, new_s, new_c in file_hunks:
        if old_c == 0 and prev_line > old_s:
            delta += new_c
        elif old_c > 0 and prev_line >= old_s + old_c:
            delta += new_c - old_c
        elif old_c > 0 and prev_line >= old_s:
            return max(1, new_s)
    return max(1, prev_line + delta)


def _python_enclosing_span(source: str, line_no: int, *, verbatim: str | None = None) -> tuple[str, int, int] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    nodes: list[tuple[str, int, int, bool]] = []

    def _collect(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                qual = f"{prefix}.{child.name}" if prefix else child.name
                nodes.append((qual, start, child.end_lineno or child.lineno, not isinstance(child, ast.ClassDef)))
                _collect(child, qual)

    _collect(tree)

    def _pick(target: int) -> tuple[str, int, int] | None:
        funcs = [(q, s, e) for q, s, e, is_fn in nodes if is_fn and s <= target <= e]
        if funcs:
            return min(funcs, key=lambda x: x[2] - x[1])
        classes = [(q, s, e) for q, s, e, is_fn in nodes if not is_fn and s <= target <= e and e - s <= 150]
        return min(classes, key=lambda x: x[2] - x[1]) if classes else None

    if (picked := _pick(line_no)) is not None:
        return picked
    if verbatim and (needle := next((p.strip() for p in verbatim.splitlines() if p.strip()), "")):
        for idx, text in enumerate(source.splitlines(), start=1):
            if needle in text and (picked := _pick(idx)) is not None:
                return picked
    return None


def _braced_enclosing_span(lines: list[str], line_no: int) -> tuple[str, int, int] | None:
    idx_target = min(max(line_no, 1), len(lines)) - 1
    for start_idx in range(idx_target, max(0, idx_target - 350) - 1, -1):
        if (match := _JS_FUNC_RE.match(lines[start_idx])) is None:
            continue
        name, depth, opened = next(g for g in match.groups() if g), 0, False
        for end_idx in range(start_idx, min(len(lines), start_idx + 600)):
            depth += lines[end_idx].count("{") - lines[end_idx].count("}")
            opened = opened or "{" in lines[end_idx]
            if opened and depth <= 0:
                return (name, start_idx + 1, end_idx + 1) if start_idx <= idx_target <= end_idx else None
    return None


def _markdown_enclosing_span(lines: list[str], line_no: int) -> tuple[str, int, int] | None:
    idx_target, heading_re = min(max(line_no, 1), len(lines)) - 1, re.compile(r"^(#{1,6})\s+(.+)$")
    found = next(((i, len(m.group(1)), m.group(2).strip()) for i in range(idx_target, -1, -1) if (m := heading_re.match(lines[i]))), None)
    if found is None:
        return None
    start_idx, level, title = found
    limit = min(len(lines) - 1, start_idx + 119)
    end_idx = next((i - 1 for i in range(start_idx + 1, limit + 1) if (m := heading_re.match(lines[i])) and len(m.group(1)) <= level), limit)
    return (title, start_idx + 1, end_idx + 1)


def _format_code_span(lines: list[str], start_l: int, end_l: int, focus_lines: Sequence[int]) -> tuple[str, bool]:
    if end_l - start_l + 1 <= _MAX_FULL_FUNCTION_LINES:
        return "\n".join(f"{n:4d}: {lines[n - 1]}" for n in range(start_l, end_l + 1)), False
    intervals = [(start_l, min(end_l, start_l + _MONOLITH_HEADER_LINES - 1))] + [
        (max(start_l, min(max(f, start_l), end_l) - _MONOLITH_WINDOW_RADIUS), min(end_l, min(max(f, start_l), end_l) + _MONOLITH_WINDOW_RADIUS))
        for f in focus_lines
    ]
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(intervals):
        if merged and lo <= merged[-1][1] + 2:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    parts: list[str] = []
    prev_end: int | None = None
    for lo, hi in merged:
        if prev_end is not None and lo > prev_end + 1:
            parts.append(f"... ({lo - prev_end - 1} lines omitted; full function spans {start_l}-{end_l} in checkout) ...")
        parts.extend(f"{n:4d}: {lines[n - 1]}" for n in range(lo, hi + 1))
        prev_end = hi
    if prev_end is not None and prev_end < end_l:
        parts.append(f"... ({end_l - prev_end} lines omitted; full function spans {start_l}-{end_l} in checkout) ...")
    return "\n".join(parts), True


def _extract_enclosing_section(
    repo_root: Path, head: str, path: str, prev_line: int, file_hunks: Sequence[tuple[int, int, int, int]],
    blob_cache: dict[tuple[str, str], str | None], *, tree_index: Mapping[str, str], verbatim: str | None = None,
) -> dict[str, Any]:
    mapped = _map_line(prev_line, file_hunks)
    text = _read_blob_text(repo_root, head, path, blob_cache, tree_index=tree_index)
    if text is None:
        return {"path": path, "symbol": None, "start_line": mapped, "end_line": mapped, "mapped_line": mapped, "code": None, "windowed": False, "status": "missing_or_binary_at_head"}
    lines = text.splitlines()
    if not lines:
        return {"path": path, "symbol": None, "start_line": 1, "end_line": 1, "mapped_line": 1, "code": "", "windowed": False, "status": "ok"}
    suffix = Path(path).suffix.lower()
    span = (
        _python_enclosing_span(text, mapped, verbatim=verbatim) if suffix == ".py"
        else _braced_enclosing_span(lines, mapped) if suffix in {".js", ".ts", ".tsx", ".jsx", ".html", ".sh", ".mjs", ".cjs"}
        else _markdown_enclosing_span(lines, mapped) if suffix == ".md" else None
    )
    symbol, start_l, end_l = span if span is not None else (None, max(1, mapped - 25), min(len(lines), mapped + 25))
    numbered, windowed = _format_code_span(lines, start_l, end_l, [mapped])
    return {"path": path, "symbol": symbol, "start_line": start_l, "end_line": end_l, "mapped_line": mapped, "code": numbered, "windowed": windowed, "status": "ok"}


def _resolve_local_module_path(current_path: str, module: str | None, level: int, tree_index: Mapping[str, str]) -> str | None:
    cur_parts = Path(current_path).parts[:-1]
    if level > 0 and level - 1 > len(cur_parts):
        return None
    parts = (list(cur_parts[: len(cur_parts) - (level - 1)]) if level > 0 else []) + (module.split(".") if module else [])
    if not parts:
        return None
    joined = "/".join(parts)
    return next((c for c in (f"{joined}.py", f"{joined}/__init__.py") if c in tree_index), None)


def _python_symbol_defs(source: str) -> dict[str, tuple[int, str]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    lines, defs = source.splitlines(), {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs[node.name] = (node.lineno, lines[node.lineno - 1].strip())
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        defs[f"{node.name}.{item.name}"] = (item.lineno, lines[item.lineno - 1].strip())
    return defs


def _python_changed_functions(source: str, file_hunks: Sequence[tuple[int, int, int, int]]) -> list[tuple[str, str, int, int, ast.AST]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    ranges = [(new_s, new_s + max(new_c, 1) - 1) for _, _, new_s, new_c in file_hunks]
    results: list[tuple[str, str, int, int, ast.AST]] = []

    def _walk(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                end = child.end_lineno or child.lineno
                qual = f"{prefix}.{child.name}" if prefix else child.name
                if any(start <= r_end and end >= r_start for r_start, r_end in ranges):
                    results.append((child.name, qual, start, end, child))
                _walk(child, qual)
            elif isinstance(child, ast.ClassDef):
                _walk(child, f"{prefix}.{child.name}" if prefix else child.name)

    _walk(tree)
    return results


def _annotation_name(ann: ast.AST | None) -> str | None:
    if isinstance(ann, (ast.Name, ast.Attribute)):
        return ann.id if isinstance(ann, ast.Name) else ann.attr
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        return ann.value.split("[", 1)[0].strip().rsplit(".", 1)[-1]
    return None


def _python_data_sources(
    repo_root: Path, head: str, path: str, source: str, fn_node: ast.AST,
    blob_cache: dict[tuple[str, str], str | None], defs_cache: dict[str, dict[str, tuple[int, str]]],
    *, tree_index: Mapping[str, str],
) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    def _collect_imports(nodes: Sequence[ast.AST]) -> dict[str, tuple[str, str | None]]:
        found: dict[str, tuple[str, str | None]] = {}
        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if (mod_file := _resolve_local_module_path(path, alias.name, 0, tree_index)):
                        found[alias.asname or alias.name.split(".")[-1]] = (mod_file, None)
            elif isinstance(node, ast.ImportFrom):
                base_file = _resolve_local_module_path(path, node.module, node.level, tree_index)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_file = _resolve_local_module_path(path, f"{node.module}.{alias.name}" if node.module else alias.name, node.level, tree_index)
                    local_name = alias.asname or alias.name
                    if sub_file and (base_file is None or base_file.endswith("/__init__.py")):
                        found[local_name] = (sub_file, None)
                    elif base_file:
                        found[local_name] = (base_file, alias.name)
        return found

    mod_nodes = [
        sub for stmt in tree.body if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for sub in ast.walk(stmt) if isinstance(sub, (ast.Import, ast.ImportFrom))
    ]
    mod_imports = _collect_imports(mod_nodes)
    imports = {**mod_imports, **_collect_imports(list(ast.walk(fn_node)))}
    local_funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def _defs_for(target_file: str) -> dict[str, tuple[int, str]]:
        if target_file not in defs_cache:
            blob = _read_blob_text(repo_root, head, target_file, blob_cache, tree_index=tree_index)
            defs_cache[target_file] = _python_symbol_defs(blob) if blob is not None else {}
        return defs_cache[target_file]

    var_types: dict[str, str] = {}
    if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in (*fn_node.args.posonlyargs, *fn_node.args.args, *fn_node.args.kwonlyargs):
            if (tname := _annotation_name(arg.annotation)):
                var_types[arg.arg] = tname
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Call) and isinstance(sub.value.func, ast.Name) and sub.value.func.id in imports:
            for tgt in sub.targets:
                if isinstance(tgt, ast.Name):
                    var_types[tgt.id] = sub.value.func.id
        elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) and (tname := _annotation_name(sub.annotation)):
            var_types[sub.target.id] = tname

    candidates: set[tuple[str, str]] = set()

    def _scan_calls(root: ast.AST, active_imports: Mapping[str, tuple[str, str | None]], *, follow_helpers: bool) -> None:
        for sub in ast.walk(root):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if isinstance(func, ast.Name):
                if func.id in active_imports:
                    tfile, tsym = active_imports[func.id]
                    candidates.add((tfile, tsym or func.id))
                elif follow_helpers and func.id in local_funcs and local_funcs[func.id] is not root:
                    helper = local_funcs[func.id]
                    _scan_calls(helper, {**mod_imports, **_collect_imports(list(ast.walk(helper)))}, follow_helpers=False)
            elif isinstance(func, ast.Attribute):
                attr, base = func.attr, func.value
                if isinstance(base, ast.Name) and (base.id in active_imports or var_types.get(base.id) in active_imports):
                    tfile, tsym = active_imports[base.id if base.id in active_imports else var_types[base.id]]
                    candidates.add((tfile, f"{tsym}.{attr}" if tsym else attr))
                elif isinstance(base, ast.Call) and isinstance(base.func, ast.Name):
                    if base.func.id in local_funcs:
                        helper = local_funcs[base.func.id]
                        h_imports = {**mod_imports, **_collect_imports(list(ast.walk(helper)))}
                        ret = _annotation_name(helper.returns)
                        if ret and ret in h_imports:
                            tfile, tsym = h_imports[ret]
                            candidates.add((tfile, f"{tsym}.{attr}" if tsym else attr))
                        for inner in ast.walk(helper):
                            if isinstance(inner, ast.Name) and inner.id in h_imports:
                                tfile, tsym = h_imports[inner.id]
                                if tsym and f"{tsym}.{attr}" in _defs_for(tfile):
                                    candidates.add((tfile, f"{tsym}.{attr}"))
                    elif base.func.id in active_imports:
                        tfile, tsym = active_imports[base.func.id]
                        candidates.add((tfile, f"{tsym}.{attr}" if tsym else attr))
                elif attr not in _GENERIC_ATTR_METHODS:
                    for tfile, tsym in active_imports.values():
                        if tsym and f"{tsym}.{attr}" in _defs_for(tfile):
                            candidates.add((tfile, f"{tsym}.{attr}"))

    _scan_calls(fn_node, imports, follow_helpers=True)
    sources: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for tfile, sym in sorted(candidates):
        if tfile == path:
            continue
        defs = _defs_for(tfile)
        if sym in defs:
            resolved_sym, (line_no, sig) = sym, defs[sym]
        elif "." in sym and (owner := sym.split(".", 1)[0]) in defs:
            method = sym.split(".", 1)[1]
            resolved_sym = owner if method in _GENERIC_ATTR_METHODS else sym
            line_no, sig = defs[owner]
        else:
            resolved_sym, line_no, sig = sym, 1, sym
        if (tfile, resolved_sym) not in seen_keys:
            seen_keys.add((tfile, resolved_sym))
            sources.append({"path": tfile, "symbol": resolved_sym, "line": line_no, "signature": sig})
    return sources


def _find_callers(
    repo_root: Path, head: str, symbol: str, *, def_path: str, def_line: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, str | None]:
    if len(symbol) < 3 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol):
        return [], [], 0, None
    scope_paths: list[str] = []
    search_scope: str | None = None
    if symbol.lstrip("_") in _GENERIC_CALLER_NAMES:
        parent = str(Path(def_path).parent)
        search_scope = parent if parent and parent != "." else def_path
        scope_paths = [search_scope]
    code, out = _git(repo_root, "grep", "-n", "-E", "--no-color", rf"\b{symbol}[[:space:]]*\(", head, "--", *scope_paths, ok=(0, 1))
    if code != 0 or not out:
        return [], [], 0, search_scope
    prod: list[dict[str, Any]] = []
    tests: list[dict[str, Any]] = []
    prefix = f"{head}:"
    def_re = re.compile(rf"^\s*(?:async\s+)?(?:def|class|function)\s+{re.escape(symbol)}\b")
    for line in out.splitlines():
        if not line.startswith(prefix):
            continue
        parts = line[len(prefix) :].split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            continue
        cpath, cline, snippet = parts[0], int(parts[1]), parts[2].strip()
        if (cpath == def_path and cline == def_line) or def_re.match(snippet):
            continue
        (tests if is_test_path(cpath) else prod).append({"path": cpath, "line": cline, "snippet": snippet[:140]})
    return prod[:12], tests[:5], len(prod) + len(tests), search_scope


def _collect_callers_and_sources(
    repo_root: Path, head: str, fix_hunks: Mapping[str, list[tuple[int, int, int, int]]],
    blob_cache: dict[tuple[str, str], str | None], *, tree_index: Mapping[str, str],
) -> list[dict[str, Any]]:
    defs_cache: dict[str, dict[str, tuple[int, str]]] = {}
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(fix_hunks):
        if is_test_path(path) or (text := _read_blob_text(repo_root, head, path, blob_cache, tree_index=tree_index)) is None:
            continue
        suffix = Path(path).suffix.lower()
        if suffix == ".py":
            for name, qual, start_l, end_l, fn_node in _python_changed_functions(text, fix_hunks[path]):
                if (path, qual) not in seen:
                    seen.add((path, qual))
                    prod_c, test_c, total_c, scope = _find_callers(repo_root, head, name, def_path=path, def_line=start_l)
                    srcs = _python_data_sources(repo_root, head, path, text, fn_node, blob_cache, defs_cache, tree_index=tree_index)
                    items.append({"path": path, "symbol": qual, "start_line": start_l, "end_line": end_l, "callers": prod_c, "test_callers": test_c, "total_callers": total_c, "caller_search_scope": scope, "data_sources": srcs})
        elif suffix in {".js", ".ts", ".tsx", ".jsx", ".html", ".sh", ".mjs", ".cjs"}:
            lines = text.splitlines()
            for _, _, new_s, _ in fix_hunks[path]:
                if (span := _braced_enclosing_span(lines, new_s)) and (path, span[0]) not in seen:
                    name, start_l, end_l = span
                    seen.add((path, name))
                    prod_c, test_c, total_c, scope = _find_callers(repo_root, head, name, def_path=path, def_line=start_l)
                    routes = sorted(set(_API_ROUTE_RE.findall("\n".join(lines[start_l - 1 : end_l]))))
                    srcs = [{"path": r, "symbol": "API endpoint", "line": 0, "signature": r} for r in routes]
                    items.append({"path": path, "symbol": name, "start_line": start_l, "end_line": end_l, "callers": prod_c, "test_callers": test_c, "total_callers": total_c, "caller_search_scope": scope, "data_sources": srcs})
    return items


def _is_comment_line(path: str, text: str) -> bool:
    s, suf = text.strip(), Path(path).suffix.lower()
    if not s:
        return True
    if suf in {".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".css"}:
        return s.startswith("//")
    if suf in {".html", ".xml", ".md"}:
        return s.startswith("<!--")
    return suf in {"", ".py", ".sh", ".bash", ".zsh", ".yaml", ".yml", ".toml", ".ini", ".cfg"} and s.startswith("#") and not s.startswith("#!")


def _protection_boundary_changed(
    repo_root: Path, prev_head: str, head: str, fix_changed_files: Sequence[str],
    fix_changed_lines: Mapping[str, Sequence[tuple[int, str]]], *, explicit: bool = False,
) -> tuple[bool, list[str]]:
    if explicit:
        return True, ["explicit --protection-boundary-changed"]
    sec_paths = sorted(p for p in fix_changed_files if is_security_sensitive_change([p]))
    tokens = _git(repo_root, "diff", "--raw", "-z", *_DIFF_SAFE_FLAGS, prev_head, head, "--", *sec_paths)[1].split("\x00") if sec_paths else []
    mode_changes = {
        tokens[i + 1]: f"{parts[0]}->{parts[1]}"
        for i in range(0, len(tokens) - 1, 2)
        if len(parts := tokens[i].lstrip(":").split(" ")) >= 2 and parts[0] != parts[1] and tokens[i + 1]
    }
    hits = [
        hit for path in sec_paths
        if (hit := (
            f"{path}:mode({mode_changes[path]})" if path in mode_changes
            else path if not (raw_lines := fix_changed_lines.get(path, ()))
            else next((f"{path}:{ln}" for ln, txt in raw_lines if not _is_comment_line(path, txt)), None)
        ))
    ]
    return bool(hits), hits


def _render_repeat_brief(packet: Mapping[str, Any]) -> str:
    mode, dg = packet["mode"], packet["diff_growth"]
    lines = [
        "## Repeat-review packet", "",
        f"Packet target: {packet['merge_base']}..{packet['head']}",
        f"Previous reviewed target: {packet['prev_merge_base']}..{packet['prev_head']}",
        f"Packet mode: `{mode}`",
    ]
    if packet["fallback_reasons"]:
        lines.append(f"Full-diff fallback reasons: {', '.join(f'`{r}`' for r in packet['fallback_reasons'])}")
    lines += [
        f"Previous round shortstat: {dg['prev_shortstat']}",
        f"Current PR shortstat: {dg['curr_shortstat']}",
        f"Repair lines since previous head (PR files only): {dg['fix_changed_lines']} (+{dg['fix_insertions']} / -{dg['fix_deletions']}; previous round total: {dg['prev_changed_lines']})",
        "", "### All files of the change", "", _fence(packet["file_manifest"] or "(no changed files)"), "",
        "PR files also modified on base branch between merge bases: " + (
            ", ".join(f"`{_inert_path(p)}`" for p in packet["main_touched_pr_files"]) if packet["main_touched_pr_files"] else "none."
        ), "",
    ]
    if mode == "full":
        lines += ["### Full change required", "", f"The full PR diff is required (`git diff {packet['merge_base']}..{packet['head']}`) because one or more mandatory fallback conditions triggered.", ""]
    else:
        rd = packet["range_diff"]
        lines += ["### Changes since previous reviewed head (git range-diff)", "", _fence(rd["range_diff"] or "(no commit differences)", "diff"), ""]
        for added in rd["added_commit_patches"]:
            lines += [f"#### New commit `{added['sha']}` — {added['subject']}", "", _fence(added["patch"], "diff"), ""]
        for dropped in rd["dropped_commits"]:
            lines += [f"#### Dropped commit `{dropped['sha']}` — {dropped['subject']}", "", _fence(dropped["stat"]), ""]

    lines += ["### Open and contested findings", ""]
    if not packet["open_findings"]:
        lines += ["No open or contested findings carried from the previous round.", ""]
    else:
        for f in packet["open_findings"]:
            loc = f.get("location") or {}
            lines.append(f"#### {f['id']} [{f['priority']}] {f.get('title') or ''}")
            lines.append(f"- Location: `{_inert_path(str(loc.get('path') or '<unknown>'))}:{loc.get('start_line')}`")
            if (disp := f.get("author_disposition")):
                ev = f" — {disp['evidence']}" if disp.get("evidence") else ""
                lines.append(f"- Author disposition: `{disp.get('label')}`{ev}")
            for label, key in (("Finding", "body"), ("Why wrong", "why_wrong"), ("Suggested fix", "smallest_fix")):
                if f.get(key):
                    lines.append(f"- {label}: {f[key]}")
            if f.get("verbatim"):
                lines += ["- Verbatim cited code:", _fence(str(f["verbatim"]))]
            lines.append("")
        if packet["enclosing_sections"]:
            lines += ["### Current enclosing functions at HEAD for open findings", ""]
            for sec in packet["enclosing_sections"]:
                sym = f"`{sec['symbol']}` " if sec.get("symbol") else ""
                lines.append(f"#### {sym}`{_inert_path(sec['path'])}:{sec['start_line']}-{sec['end_line']}` (for {', '.join(sec['finding_ids'])})")
                lines += [_fence(sec["code"]) if sec.get("code") is not None else f"File status at HEAD: `{sec.get('status')}`.", ""]

    lines += ["### Callers and data sources of changed functions", ""]
    if not packet["changed_functions"]:
        lines += ["No production functions changed in the repair diff.", ""]
    else:
        for item in packet["changed_functions"]:
            lines.append(f"- `{item['symbol']}` (`{_inert_path(item['path'])}:{item['start_line']}-{item['end_line']}`)")
            shown = item["callers"][:8] + item["test_callers"][:3]
            scope = item.get("caller_search_scope")
            scope_tag = f", scoped to `{_inert_path(scope)}`" if scope else ""
            if shown:
                caller_refs = ", ".join(f"`{_inert_path(c['path'])}:{c['line']}`" for c in shown)
                extra = f" (+{item['total_callers'] - len(shown)} more)" if item["total_callers"] > len(shown) else ""
                lines.append(f"  - Callers ({item['total_callers']}{scope_tag}): {caller_refs}{extra}")
            else:
                lines.append(f"  - Callers{f' (scoped to `{_inert_path(scope)}`)' if scope else ''}: no direct call sites found at HEAD.")
            if item["data_sources"]:
                grouped: dict[str, list[str]] = {}
                for s in item["data_sources"]:
                    grouped.setdefault(_inert_path(s["path"]), []).append(f"{s['symbol']}:{s['line']}" if s["line"] else s["symbol"])
                refs = ", ".join(f"`{p}` ({', '.join(ss[:6])}{f' +{len(ss) - 6}' if len(ss) > 6 else ''})" for p, ss in grouped.items())
                lines.append(f"  - Data sources: {refs}")
            else:
                lines.append("  - Data sources: none outside this module.")
        lines.append("")

    scope_note = (
        f"The verdict remains bound to the full head `{packet['head']}` (`{packet['merge_base']}..{packet['head']}`). "
        f"The full read-only checkout and all shell/file inspection tools remain available to open any collaborator, caller, or full diff (`git diff {packet['merge_base']}..{packet['head']}`)."
    )
    lines += ["### Review scope and checkout access", "", scope_note]
    return "\n".join(lines) + "\n"


def build_repeat_review_packet(
    repo_root: Path, *, base: str, prev_head: str, head: str, prev_base: str | None = None,
    prev_reply: str | Sequence[str] | None = None, dispositions: Mapping[str, Mapping[str, Any]] | None = None,
    protection_boundary_changed: bool = False,
) -> dict[str, Any]:
    """Assemble a round 2+ repeat-review packet from ``git range-diff``, open findings, and callers/data sources."""
    base_sha = _resolve_commit(repo_root, base, label="base")
    prev_head_sha = _resolve_commit(repo_root, prev_head, label="prev_head")
    head_sha = _resolve_commit(repo_root, head, label="head")
    if prev_base is not None:
        mb_prev = _resolve_commit(repo_root, prev_base, label="prev_base")
        if _git(repo_root, "merge-base", "--is-ancestor", mb_prev, prev_head_sha, ok=(0, 1))[0] != 0:
            raise RepairRefused(UNCLASSIFIABLE, f"prev_base {mb_prev} is not an ancestor of prev_head {prev_head_sha}")
    else:
        mb_prev = _git(repo_root, "merge-base", base_sha, prev_head_sha)[1].strip()
    mb_curr = _git(repo_root, "merge-base", base_sha, head_sha)[1].strip()

    prev_stats, prev_ins, prev_dels = _numstat(repo_root, mb_prev, prev_head_sha)
    curr_stats, curr_ins, curr_dels = _numstat(repo_root, mb_curr, head_sha)
    prev_files, curr_files = set(prev_stats), set(curr_stats)
    prev_changed_lines, curr_changed_lines = prev_ins + prev_dels, curr_ins + curr_dels
    main_touched = sorted(
        {p for p in _git(repo_root, "diff", "--name-only", "-z", *_DIFF_SAFE_FLAGS, mb_prev, mb_curr, "--")[1].split("\x00") if p}
        & (prev_files | curr_files)
    ) if mb_prev != mb_curr else []
    conflict_commits, added_files = _conflict_merges(repo_root, mb_curr, prev_head_sha, head_sha), sorted(curr_files - prev_files)
    fix_stats, fix_ins, fix_dels = _numstat(repo_root, prev_head_sha, head_sha, paths=sorted(prev_files | curr_files))
    fix_changed_lines, fix_changed_files = fix_ins + fix_dels, sorted(fix_stats)
    fix_hunks, fix_code_lines = _parse_fix_hunks(repo_root, prev_head_sha, head_sha, fix_changed_files)
    grew_over_half = (prev_changed_lines == 0 and fix_changed_lines > 0) or (fix_changed_lines * 2 > prev_changed_lines)
    prev_complete, prev_incomplete_reason, open_findings = _parse_previous_reply(prev_reply, dispositions=dispositions)
    boundary_hit, boundary_evidence = _protection_boundary_changed(
        repo_root, prev_head_sha, head_sha, fix_changed_files, fix_code_lines, explicit=protection_boundary_changed
    )
    fallback_reasons = [r for c, r in (
        (not prev_complete, FALLBACK_INCOMPLETE_PREVIOUS), (bool(main_touched), FALLBACK_MAIN_TOUCHED_PR),
        (bool(conflict_commits), FALLBACK_CONFLICT_RESOLUTION), (bool(added_files), FALLBACK_ADDED_FILES),
        (grew_over_half, FALLBACK_GREW_OVER_HALF), (boundary_hit, FALLBACK_PROTECTION_BOUNDARY),
    ) if c]

    tree_index = _tree_blobs(repo_root, head_sha)
    blob_cache: dict[tuple[str, str], str | None] = {}
    section_index: dict[tuple[str, int, int], dict[str, Any]] = {}
    enclosing_sections: list[dict[str, Any]] = []
    for finding in open_findings:
        loc = finding.get("location") or {}
        fpath, sline = loc.get("path"), loc.get("start_line")
        if not isinstance(fpath, str) or not fpath or not isinstance(sline, int) or sline < 1:
            continue
        sec = _extract_enclosing_section(
            repo_root, head_sha, fpath, sline, fix_hunks.get(fpath, ()), blob_cache,
            tree_index=tree_index, verbatim=finding.get("verbatim") if isinstance(finding.get("verbatim"), str) else None,
        )
        dedup_key = (sec["path"], sec["start_line"], sec["end_line"])
        if dedup_key in section_index:
            existing = section_index[dedup_key]
            existing["finding_ids"].append(finding["id"])
            existing["focus_lines"].append(sec["mapped_line"])
            if existing.get("windowed") and (blob := _read_blob_text(repo_root, head_sha, sec["path"], blob_cache, tree_index=tree_index)):
                existing["code"], existing["windowed"] = _format_code_span(
                    blob.splitlines(), existing["start_line"], existing["end_line"], existing["focus_lines"]
                )
        else:
            sec["finding_ids"], sec["focus_lines"] = [finding["id"]], [sec["mapped_line"]]
            section_index[dedup_key] = sec
            enclosing_sections.append(sec)

    packet: dict[str, Any] = {
        "schema_version": REPEAT_PACKET_SCHEMA, "mode": "full" if fallback_reasons else "delta",
        "fallback_reasons": fallback_reasons, "prev_complete": prev_complete,
        "prev_incomplete_reason": prev_incomplete_reason, "base": base_sha, "prev_merge_base": mb_prev,
        "prev_head": prev_head_sha, "merge_base": mb_curr, "head": head_sha,
        "files": sorted(curr_files), "added_files": added_files, "main_touched_pr_files": main_touched,
        "conflict_commits": conflict_commits, "protection_boundary_evidence": boundary_evidence,
        "file_manifest": _git(repo_root, "diff", "--stat=120", "--no-color", *_DIFF_SAFE_FLAGS, mb_curr, head_sha, "--")[1].strip(),
        "diff_growth": {
            "prev_shortstat": _git(repo_root, "diff", "--shortstat", *_DIFF_SAFE_FLAGS, mb_prev, prev_head_sha, "--")[1].strip() or "0 files changed",
            "curr_shortstat": _git(repo_root, "diff", "--shortstat", *_DIFF_SAFE_FLAGS, mb_curr, head_sha, "--")[1].strip() or "0 files changed",
            "prev_insertions": prev_ins, "prev_deletions": prev_dels, "prev_changed_lines": prev_changed_lines,
            "curr_insertions": curr_ins, "curr_deletions": curr_dels, "curr_changed_lines": curr_changed_lines,
            "fix_insertions": fix_ins, "fix_deletions": fix_dels, "fix_changed_lines": fix_changed_lines,
            "fix_changed_files": fix_changed_files, "grew_over_half": grew_over_half,
        },
        "range_diff": _range_diff_bundle(repo_root, mb_prev, prev_head_sha, mb_curr, head_sha),
        "open_findings": open_findings, "enclosing_sections": enclosing_sections,
        "changed_functions": _collect_callers_and_sources(repo_root, head_sha, fix_hunks, blob_cache, tree_index=tree_index),
    }
    packet["brief_section"] = _render_repeat_brief(packet)
    return packet
