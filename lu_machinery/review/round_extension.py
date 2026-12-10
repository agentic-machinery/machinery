"""The CTO's one additional review round on an open PR."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal

from lu_machinery import cto_safe_mode
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.opsec.prepublish import check_texts, publication_boundary
from lu_machinery.publish.github import REVIEW_ROUND_EXTENSION_MARKER_PREFIX, ReviewRoundExtensionRecord
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.repair_round import repair_heads

HEADER = f"### Review round extension\n\nRecorded by: {cto_safe_mode.CTO_SEAT}\nAdditional rounds: +1\nReason: "


@dataclass(frozen=True)
class RoundExtension:
    """One trusted, unedited grant and its GitHub receipt."""

    comment_id: int
    granted_at: str
    reason: str
    actor: str = cto_safe_mode.CTO_SEAT
    additional_rounds: Literal[1] = 1

    def receipt(self) -> dict[str, Any]:
        return asdict(self)


def _valid_reason(reason: str) -> bool:
    return bool(reason and reason == reason.strip() and reason.isprintable() and "<!--" not in reason)


def _marker(repository: str, pr: int) -> str:
    return f"{REVIEW_ROUND_EXTENSION_MARKER_PREFIX} v1 repo={repository} pr={pr} -->"


def _body(repository: str, pr: int, reason: str) -> str:
    return f"{HEADER}{reason}\n\n{_marker(repository, pr)}"


def _timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def read_extension(
    comments: Sequence[Mapping[str, Any]], login: str, *, repository: str, pr: int,
) -> RoundExtension | None:
    """Read the scoped grant from the same trusted publisher as the verdicts."""
    extension = None
    for comment in comments:
        body = comment.get("body")
        if (
            not isinstance(body, str)
            or not body.rsplit("\n", 1)[-1].startswith(REVIEW_ROUND_EXTENSION_MARKER_PREFIX)
            or recorder._author_login(comment, rest_only=True) != login
            or comment.get("author_association") not in recorder.TRUSTED_ASSOCIATIONS
        ):
            continue
        reason = body.removeprefix(HEADER).removesuffix(f"\n\n{_marker(repository, pr)}")
        created_at, comment_id = comment.get("created_at"), comment.get("id")
        if (
            not _valid_reason(reason)
            or body != _body(repository, pr, reason)
            or type(comment_id) is not int
            or not isinstance(created_at, str)
            or not _timestamp(created_at)
            or created_at != comment.get("updated_at")
        ):
            raise ValueError(f"REVIEW_EXTENSION_INVALID: PR #{pr} has a malformed or edited extension")
        if extension is not None:
            raise ValueError(f"REVIEW_EXTENSION_INVALID: PR #{pr} has multiple extension records")
        extension = RoundExtension(comment_id, created_at, reason)
    return extension


def _require_cap(
    repository: str, pr: int, branch: str, sha: str, *,
    comments: Sequence[Mapping[str, Any]], login: str, task_root: Path, review_root: Path,
) -> None:
    budget = recorder.repository_review_rounds(repository)
    # Decide whether a new head could open a charged round. Include the current head in
    # the history so the CTO can extend the cap as soon as the last round has been spent.
    history = recorder._charging(
        task_root=task_root, repository=repository, number=pr, branch=branch, comments=comments, login=login, sha="",
    )
    prove = recorder._clean_merge_descent_prover(review_root, sha, fetch=False)
    try:
        recorder.require_review_round_within_budget(
            comments, "", login, budget=budget, pr=pr,
            prove_merge_only=lambda anchor, candidate: prove(anchor, candidate) if candidate else None,
            approval_context=partial(recorder.head_approval_context, review_root, repository=repository, fetch=False),
            repair_heads=repair_heads(recorder._repair_receipts(task_root), repository=repository, number=pr, branch=branch),
            dispatched_heads=lambda: frozenset(history.rounds),
            exemption=lambda: history.exemption,
        )
    except recorder.ReviewBudgetExhausted:
        return
    raise recorder.RecordError(f"REVIEW_EXTENSION_BELOW_CAP: PR #{pr} still has room in its {budget}-round budget")


@publication_boundary(recorder.RecordError)
def record_extension(
    repository: str, pr: int, reason: str, *, task_root: Path | None = None,
) -> dict[str, Any]:
    """Record the CTO's grant once and verify the comment before returning its receipt."""
    if not cto_safe_mode.is_cto_caller(os.environ):
        raise recorder.RecordError("CTO_CALLER_REQUIRED: extend-budget requires the CTO launcher session")
    reason = reason.strip()
    if not _valid_reason(reason):
        raise recorder.RecordError("REVIEW_EXTENSION_INVALID: give a nonempty, single-line public reason")
    if pr < 1:
        raise recorder.RecordError("REVIEW_EXTENSION_INVALID: give a positive open PR number")

    root = recorder._repo_root()
    github = recorder._review_github(repository)
    repository = github.stored
    review_root = recorder._review_repository_root(repository, root)
    adapter = recorder.GitHubAdapter(review_root)
    task_root = task_root or tasks_dir()
    body = _body(repository, pr, reason)
    check_texts(github.active, [body], environment={})
    with recorder.pr_lock(repository, pr, task_root.parent / "locks"):
        sha, branch = _open_pr(github.active, pr)
        login = adapter.identity()
        comments = adapter.comments(github.active, pr)
        existing = read_extension(comments, login, repository=repository, pr=pr)
        if existing is not None:
            if existing.reason != reason:
                raise recorder.RecordError(f"REVIEW_EXTENSION_ALREADY_RECORDED: PR #{pr} already has its one extension")
            return {"pr": pr, "comment": "existing", **existing.receipt()}
        _require_cap(
            repository, pr, branch, sha, comments=comments, login=login, task_root=task_root, review_root=review_root,
        )
        if _open_pr(github.active, pr) != (sha, branch):
            raise recorder.RecordError(f"REVIEW_EXTENSION_INVALID: PR #{pr} moved before publication")
        readback = recorder._post_comment(github.active, pr, ReviewRoundExtensionRecord(body), login)
        extension = read_extension([readback], login, repository=repository, pr=pr)
        if extension is None:
            raise recorder.RecordError("extension comment readback mismatch. Retry to reconcile.")
        return {"pr": pr, "comment": "posted", **extension.receipt()}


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
        "The CTO runs this command once per PR after the PR reaches its review cap.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"{recorder.RECORDER_EXAMPLES}  {recorder.RECORDER_COMMAND} extend-budget "
        "--repository owner/name --pr 42 --reason 'Verify the fix for F2'\n"
        "Outputs: One PR comment and a JSON receipt with the actor, time, reason, and additional round.\n"
        "Exit codes: 0: recorded or already recorded. 1: refused. 2: invalid arguments or bootstrap refusal.\n"
        "Related: agents_extensions/shared/skills/review-loop/references/policy.md",
    )
    parser.add_argument("--repository", required=True, help="GitHub owner/name of the PR, for example owner/name")
    parser.add_argument("--pr", required=True, type=int, help="Open PR number, for example 42")
    parser.add_argument("--reason", required=True, help="Public reason on one line, for example 'Verify the fix for F2'")
    args = parser.parse_args(argv)
    try:
        result = record_extension(args.repository, args.pr, args.reason)
    except (recorder.RecordError, recorder.SweepError, ValueError) as exc:
        print(json.dumps({"pr": args.pr, "refusal": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0
