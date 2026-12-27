"""The CTO's additional review rounds on an open PR, one per grant."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, Literal

from lu_machinery import cto_safe_mode
from lu_machinery.common.commit_id import COMMIT_ID
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.opsec.prepublish import check_texts, publication_boundary
from lu_machinery.orchestration.fleet_repos import learn_ukrainian_slug
from lu_machinery.publish.github import REVIEW_ROUND_EXTENSION_MARKER_PREFIX, ReviewRoundExtensionRecord
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.repair_round import repair_heads

HEADER = f"### Review round extension\n\nRecorded by: {cto_safe_mode.CTO_SEAT}\nAdditional rounds: +1\n"


@dataclass(frozen=True)
class RoundExtension:
    """One trusted, unedited grant and its GitHub receipt."""

    comment_id: int
    granted_at: str
    reason: str
    number: int = 1
    head: str | None = None
    actor: str = cto_safe_mode.CTO_SEAT
    additional_rounds: Literal[1] = 1

    def receipt(self) -> dict[str, Any]:
        return asdict(self)


def _valid_reason(reason: str) -> bool:
    return bool(reason and reason == reason.strip() and reason.isprintable() and "<!--" not in reason)


def _marker(repository: str, pr: int) -> str:
    return f"{REVIEW_ROUND_EXTENSION_MARKER_PREFIX} v1 repo={repository} pr={pr} -->"


def _body(repository: str, pr: int, reason: str, number: int = 1, head: str | None = None) -> str:
    """A grant names its number and the PR head at which the earlier rounds were spent.

    Without a head it is the form from before repeated grants, which stays valid as a PR's first grant.
    """
    count = f"Extension: {number} on this PR\nHead: {head}\n" if head else ""
    return f"{HEADER}{count}Reason: {reason}\n\n{_marker(repository, pr)}"


def _timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def read_extensions(
    comments: Sequence[Mapping[str, Any]], login: str, *, repository: str, pr: int,
) -> tuple[RoundExtension, ...]:
    """Read the scoped grants, numbered from 1 in order, from the same trusted publisher as the verdicts."""
    extensions: list[RoundExtension] = []
    for comment in comments:
        body, association = comment.get("body"), comment.get("author_association")
        if (
            not isinstance(body, str) or not isinstance(association, str)
            or not body.rsplit("\n", 1)[-1].startswith(REVIEW_ROUND_EXTENSION_MARKER_PREFIX)
            or recorder._author_login(comment, rest_only=True) != login
            or association not in recorder.TRUSTED_ASSOCIATIONS
        ):
            continue
        number = len(extensions) + 1
        opening, _, rest = body.partition("\nReason: ")
        reason = rest.removesuffix(f"\n\n{_marker(repository, pr)}")
        named = re.search(rf"\nHead: ({COMMIT_ID.pattern})\Z", opening)
        head = named[1] if named else None
        created_at, comment_id = comment.get("created_at"), comment.get("id")
        if (
            not _valid_reason(reason)
            or (head is None and number > 1)
            or body != _body(repository, pr, reason, number, head)
            or type(comment_id) is not int
            or not isinstance(created_at, str)
            or not _timestamp(created_at)
            or created_at != comment.get("updated_at")
        ):
            raise ValueError(f"REVIEW_EXTENSION_INVALID: PR #{pr} has a malformed, edited or misnumbered extension {number}")
        extensions.append(RoundExtension(comment_id, created_at, reason, number, head))
    return tuple(extensions)


def _clean_merge_proof(
    review_root: Path, repository: str, sha: str, approved: set[str],
) -> tuple[Callable[[str, str], list[str] | None], Callable[[str], dict[str, Any]]]:
    """The proof that a clean merge onto one of the ``approved`` heads spent no round, and those heads' own facts.

    Admission counts a merge it cannot prove as a spent round. A grant must not: it reads the newest default branch,
    fetches what is missing, and refuses when a proof cannot be made.
    """
    tip = ""
    contexts: dict[str, dict[str, Any]] = {}
    if approved:  # without an approval no merge is free
        for head in (sha, *approved):
            recorder._import_commit(review_root, head)
        tip, _ = recorder.default_branch_review_base(review_root, sha)
        contexts = {head: recorder.head_approval_context(review_root, head, repository=repository, fetch=False)
                    for head in approved}

    def prove(anchor: str, head: str) -> list[str] | None:
        if not head:
            return None
        recorder._import_commit(review_root, head)
        return recorder.clean_base_merge_descent(review_root, approved=anchor, head=head, base_tip=tip, strict=True)

    return cache(prove), contexts.__getitem__


def _require_cap(
    repository: str, active: str, pr: int, branch: str, sha: str, *, granted: int,
    comments: Sequence[Mapping[str, Any]], login: str, task_root: Path, review_root: Path,
) -> None:
    """Every round the PR has is spent, and one more is a round its reviews can use."""
    budget = recorder.repository_review_rounds(repository)
    if repository == learn_ukrainian_slug():
        # Learner content has six rounds without a grant, so a grant on such a PR would add none.
        facts = recorder.pr_review_facts(
            repository, pr, head_sha=sha, task_root=task_root, repo_root=review_root, fetch=False,
            fetch_missing_head=True, github_repository=active, unknown_history=recorder.admitted_unknown_history(
                repository=repository, branch=branch, head_sha=sha, task_root=task_root, repo_root=review_root),
        )
        budget = recorder._pr_review_rounds(repository, sha, facts, "ukrainian")
    budget += granted
    if budget >= recorder.CONTENT_REVIEW_ROUNDS:
        raise recorder.RecordError(
            f"REVIEW_EXTENSION_CEILING: PR #{pr} has {budget} rounds; no PR gets more than {recorder.CONTENT_REVIEW_ROUNDS}"
        )
    # Decide whether a new head could open a charged round. Include the current head in
    # the history so the CTO can extend the cap as soon as the last round has been spent.
    # A review that can still give its round back has not spent it, so every way they can settle must reach the cap.
    prove, approval_context = _clean_merge_proof(review_root, repository, sha, {
        marker["sha"] for _, marker in recorder._trusted_markers(comments, login) if marker["verdict"] == "APPROVED"
    })

    def reaches_cap(history: recorder._Charging) -> bool:
        try:
            recorder.require_review_round_within_budget(
                comments, "", login, budget=budget, pr=pr,
                prove_merge_only=prove, approval_context=approval_context,
                repair_heads=repair_heads(
                    recorder._repair_receipts(task_root), repository=repository, number=pr, branch=branch),
                dispatched_heads=lambda: frozenset(history.rounds),
                exemption=lambda: history.exemption,
            )
        except recorder.ReviewBudgetExhausted:
            return True
        return False

    if not all(map(reaches_cap, recorder.settled_chargings(
        task_root=task_root, repository=repository, number=pr, branch=branch, comments=comments, login=login,
    ))):
        raise recorder.RecordError(
            f"REVIEW_EXTENSION_BELOW_CAP: PR #{pr} has an unspent or unfinished round in its {budget}-round budget")


@publication_boundary(recorder.RecordError)
def record_extension(
    repository: str, pr: int, reason: str, *, number: int = 1, task_root: Path | None = None,
) -> dict[str, Any]:
    """Record the CTO's grant ``number`` once and verify the comment before returning its receipt.

    A new grant takes the next number and needs every earlier round spent. Repeating a number with its reason
    returns the receipt on record, so a retry never adds a round.
    """
    if not cto_safe_mode.is_cto_caller(os.environ):
        raise recorder.RecordError("CTO_CALLER_REQUIRED: extend-budget requires the CTO launcher session")
    reason = reason.strip()
    if not _valid_reason(reason):
        raise recorder.RecordError("REVIEW_EXTENSION_INVALID: give a nonempty, single-line public reason")
    if pr < 1 or number < 1:
        raise recorder.RecordError("REVIEW_EXTENSION_INVALID: give a positive open PR number and grant number")

    root = recorder._repo_root()
    github = recorder._review_github(repository)
    repository = github.stored
    review_root = recorder._review_repository_root(repository, root)
    adapter = recorder.GitHubAdapter(review_root)
    task_root = task_root or tasks_dir()
    with recorder.pr_lock(repository, pr, task_root.parent / "locks"):
        sha, branch = _open_pr(github.active, pr)
        login = adapter.identity()
        comments = adapter.comments(github.active, pr)
        existing = read_extensions(comments, login, repository=repository, pr=pr)
        if number <= len(existing):
            if existing[number - 1].reason != reason:
                raise recorder.RecordError(
                    f"REVIEW_EXTENSION_ALREADY_RECORDED: PR #{pr} has extension {number} with another reason"
                )
            return {"pr": pr, "comment": "existing", **existing[number - 1].receipt()}
        if number != len(existing) + 1:
            raise recorder.RecordError(f"REVIEW_EXTENSION_INVALID: the next extension of PR #{pr} is {len(existing) + 1}")
        _require_cap(
            repository, github.active, pr, branch, sha, granted=len(existing), comments=comments, login=login,
            task_root=task_root, review_root=review_root,
        )
        body = _body(repository, pr, reason, number, sha)
        check_texts(github.active, [body], environment={})
        if _open_pr(github.active, pr) != (sha, branch):
            raise recorder.RecordError(f"REVIEW_EXTENSION_INVALID: PR #{pr} moved before publication")
        readback = recorder._post_comment(github.active, pr, ReviewRoundExtensionRecord(body), login)
        recorded = read_extensions([*comments, readback], login, repository=repository, pr=pr)
        if len(recorded) != len(existing) + 1:
            raise recorder.RecordError("extension comment readback mismatch. Retry to reconcile.")
        return {"pr": pr, "comment": "posted", **recorded[-1].receipt()}


def _open_pr(repository: str, number: int) -> tuple[str, str]:
    pr = recorder._run_json([
        "gh", "pr", "view", str(number), "--repo", repository, "--json", "number,headRefOid,headRefName,state",
    ])
    if not isinstance(pr, dict) or pr.get("number") != number or pr.get("state") != "OPEN":
        raise recorder.RecordError(f"REVIEW_EXTENSION_INVALID: PR #{number} is not open")
    sha, branch = pr.get("headRefOid"), pr.get("headRefName")
    if not isinstance(sha, str) or not recorder.SHA.fullmatch(sha) or not isinstance(branch, str) or not branch:
        raise recorder.RecordError(f"REVIEW_EXTENSION_INVALID: PR #{number} head unavailable")
    return sha, branch


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="record_cf_verdict.py extend-budget",
        description="Record one additional review round on an open PR.\n"
        "The CTO runs this command after the PR reaches its review cap, and again with the next --grant number\n"
        "when that round is spent. Repeating a number adds nothing. No PR gets more than six rounds.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"{recorder.RECORDER_EXAMPLES}  {recorder.RECORDER_COMMAND} extend-budget "
        "--repository owner/name --pr 42 --reason 'Verify the fix for F2'\n"
        "Outputs: One PR comment and a JSON receipt with the actor, time, reason, number, head, and additional round.\n"
        "Exit codes: 0: recorded or already recorded. 1: refused. 2: invalid arguments or bootstrap refusal.\n"
        "Related: agents_extensions/shared/skills/review-loop/references/policy.md",
    )
    parser.add_argument("--repository", required=True, help="GitHub owner/name of the PR, for example owner/name")
    parser.add_argument("--pr", required=True, type=int, help="Open PR number, for example 42")
    parser.add_argument("--reason", required=True, help="Public reason on one line, for example 'Verify the fix for F2'")
    parser.add_argument("--grant", type=int, default=1, help="Number of this grant on the PR (default: 1), for example 2")
    args = parser.parse_args(argv)
    try:
        result = record_extension(args.repository, args.pr, args.reason, number=args.grant)
    except (recorder.RecordError, recorder.SweepError, ValueError) as exc:
        print(json.dumps({"pr": args.pr, "refusal": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0
