"""The shared path/status classifier for recorded review and landing admission.

The tiers and what each requires before merge are ``agents_extensions/shared/skills/
review-loop/references/policy.md`` section 2; the path lists are
``lu_machinery/config/review_tiers.yaml``. A pull request takes the highest tier any
of its files takes, so one non-Trivial file makes the whole change non-Trivial.
"""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Mapping
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple

import yaml

from lu_machinery.common import json_depth
from lu_machinery.orchestration.fleet_repos import repository_review_risk
from lu_machinery.orchestration.integration_sweep import pr_file_paths
from lu_machinery.review.security_paths import effective_review_risk, is_security_sensitive_change

ReviewTier = Literal["trivial", "low", "medium", "ukrainian-content", "high"]
_RANK: dict[ReviewTier, int] = {"trivial": 0, "low": 1, "medium": 2, "ukrainian-content": 3, "high": 4}
_MATCH_ORDER: tuple[ReviewTier, ...] = ("high", "ukrainian-content", "trivial", "low")
_STATUSES = {"added", "modified", "removed", "renamed", "copied", "changed", "unchanged"}
_TABLE_KEYS = {"schema_version", "default", "tiers"}
_DEFAULT_TIERS: frozenset[str] = frozenset({"medium", "high"})
_TABLE_CACHE_LOCK = threading.Lock()
_TABLE_CACHE_KEY: tuple[Any, ...] | None = None
_TABLE_CACHE_VALUE: dict[str, object] | None = None

# Verdict states (``integration_sweep.lookup_verdict``) that mean no review is on record at
# the head. A Trivial head needs none, so it lands on these; a rejection or an unreadable
# record still stops it.
UNREVIEWED_STATES = frozenset({"needs-CF", "CF-stale", "CF-unrecorded"})


class LandingReview(NamedTuple):
    tier: ReviewTier
    required: bool


def landing_review(
    tier: ReviewTier, *, is_cross_repository: object, recorder: bool = True,
) -> LandingReview:
    """Only a confirmed same-repository head can land without a recorded review."""
    if is_cross_repository is not False:
        # A reviewed Trivial change already uses Low's non-author qualification.
        return LandingReview("low" if tier == "trivial" else tier, True)
    return LandingReview(tier, tier == "high" or (recorder and tier != "trivial"))


def review_satisfied(tier: ReviewTier, state: str) -> bool:
    """Whether a head at ``tier`` whose verdict reads ``state`` meets the review the policy asks for."""
    return state == "APPROVED" or (tier == "trivial" and state in UNREVIEWED_STATES)


def clear_table_cache() -> None:
    """Clear the stat-validated in-process cache for ``review_tiers.yaml``."""
    global _TABLE_CACHE_KEY, _TABLE_CACHE_VALUE
    with _TABLE_CACHE_LOCK:
        _TABLE_CACHE_KEY = None
        _TABLE_CACHE_VALUE = None


def _validate_loaded_table(table: object) -> dict[str, object] | None:
    if (
        not isinstance(table, dict) or set(table) != _TABLE_KEYS
        or type(table["schema_version"]) is not int or table["schema_version"] != 2
        or table["default"] not in _DEFAULT_TIERS
    ):
        return None
    tiers = table["tiers"]
    if not isinstance(tiers, dict) or set(tiers) != set(_MATCH_ORDER):
        return None
    lists = list(tiers.values())
    if any(
        not isinstance(patterns, list) or not patterns
        or any(not isinstance(pattern, str) or not pattern for pattern in patterns)
        for patterns in lists
    ):
        return None
    return table


def _load_table(table_path: Path | None) -> dict[str, object] | None:
    global _TABLE_CACHE_KEY, _TABLE_CACHE_VALUE
    if table_path is None:
        from lu_machinery.config_layer.loader import config_cache_key, load_config

        cache_key = config_cache_key("review_tiers.yaml")
        with _TABLE_CACHE_LOCK:
            if cache_key == _TABLE_CACHE_KEY and _TABLE_CACHE_VALUE is not None:
                return _TABLE_CACHE_VALUE
        resolution = load_config("review_tiers.yaml")
        validated = _validate_loaded_table(resolution.data)
        if validated is None:
            return None
        with _TABLE_CACHE_LOCK:
            _TABLE_CACHE_KEY = cache_key
            _TABLE_CACHE_VALUE = validated
        return validated
    table = yaml.safe_load(table_path.read_text(encoding="utf-8"))
    return _validate_loaded_table(table)


def classify_pr_files(
    rows: object,
    *,
    repository: str | None = None,
    table_path: Path | None = None,
    pr_number: int | None = None,
    expected_head: str | None = None,
    squash: tuple[str, str] | None = None,
) -> ReviewTier:
    """Classify a complete REST PR-files response; unknown input/table is High.

    Use the sweep's validator, including its rename and 3,000-file protections.
    A patch alone never proves a release. Only callers with a live PR or queue
    member can supply the immutable revision pair for a complete replay.
    """
    try:
        paths = pr_file_paths(rows)
        if not paths or any(
            path.startswith("/") or "\\" in path or any(part in {".", "..", ""} for part in path.split("/"))
            or PurePosixPath(path).as_posix() != path
            for path in paths
        ):
            return "high"
        table = _load_table(table_path)
        if table is None:
            return "high"
        tiers: Mapping[str, list[str]] = table["tiers"]  # type: ignore[assignment]
        default_tier: ReviewTier = table["default"]  # type: ignore[assignment]
        path_tiers: list[ReviewTier] = []
        from lu_machinery.orchestration.integration_sweep import (
            METADATA_ONLY_RELEASE_MANIFESTS,
            _repository_ukrainian_quorum_applies,
            changes_learner_content,
        )

        ukrainian_repo = _repository_ukrainian_quorum_applies(repository)
        non_content_order: tuple[ReviewTier, ...] = tuple(
            tier for tier in _MATCH_ORDER if tier != "ukrainian-content"
        )
        match_order: tuple[ReviewTier, ...] = (
            non_content_order if ukrainian_repo is False else _MATCH_ORDER
        )
        # pr_file_paths validated the shape; every status must also be explicit.
        assert isinstance(rows, list)
        for row in rows:
            status = row.get("status")
            if not isinstance(status, str) or status not in _STATUSES:
                return "high"
            for path in pr_file_paths([row]):
                path_order = (
                    non_content_order
                    if ukrainian_repo is True and path in METADATA_ONLY_RELEASE_MANIFESTS
                    else match_order
                )
                tier: ReviewTier = next(
                    (tier for tier in path_order if any(fnmatchcase(path, pattern) for pattern in tiers[tier])),
                    default_tier,
                )
                if status == "removed" and tier == "medium":
                    tier = "low"
                path_tiers.append(tier)
        result = max(path_tiers, key=_RANK.__getitem__)
        if result == "high" and repository and pr_number is not None and not is_security_sensitive_change(paths):
            from lu_machinery.review.release_proof import proven

            if proven(repository, rows, pr_number, expected_head, squash):
                result = "trivial"
        if result == "trivial":
            # Security paths and learner content (the product's deploy policy, which can name
            # more than the table) are never Trivial; an unreadable policy is unknown, so High.
            from lu_machinery.ci.deploy_paths import DeployPathsError
            if is_security_sensitive_change(paths):
                return "medium"
            try:
                if changes_learner_content(paths, repository=repository):
                    return "ukrainian-content"
            except DeployPathsError:
                return "high"
        # Dispatch, recording and readiness all take their independence rules
        # from this tier. Critical adds a sign-off to High's cross-family review.
        if repository and result in {"trivial", "low", "medium"}:
            floor = repository_review_risk(repository)
            if floor in {"high", "critical"}:
                return "high"
            if floor == "medium":
                return "medium"
            if floor == "low" and result == "trivial":
                return "low"
        return result
    except (OSError, UnicodeError, ValueError, TypeError, yaml.YAMLError):
        return "high"


def diff_file_rows(repo_root: Path, base: str, head: str, *, timeout: float = 60) -> list[dict[str, object]]:
    """REST-shaped file rows for ``base..head`` from local Git.

    Renames are split into a removal and an addition, so both names count. Raises
    ``ValueError`` when Git fails or prints an unexpected status.
    """
    def git(*args: str) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args], capture_output=True, timeout=timeout, check=False,
        )
        if result.returncode:
            raise ValueError("git diff failed")
        return result.stdout

    fields = git("diff", "--no-renames", "--no-ext-diff", "--name-status", "-z", base, head, "--").decode("utf-8")
    parts = fields.split("\0")
    if parts.pop() != "" or len(parts) % 2:
        raise ValueError("git diff file statuses unavailable")
    statuses = {"A": "added", "D": "removed", "M": "modified", "T": "changed"}
    rows: list[dict[str, object]] = []
    for status, path in zip(parts[::2], parts[1::2], strict=True):
        if status not in statuses:
            raise ValueError("git diff file status unexpected")
        row: dict[str, object] = {"filename": path, "status": statuses[status]}
        rows.append(row)
    return rows


# What each tier asks for before merge; review policy section 2 is the text of record.
REVIEW_REQUIRED: dict[ReviewTier, str] = {
    "trivial": "none: required CI only; do not run review-loop",
    "low": "one quick red-team pass: one non-author reviewer, --risk low, at most one fix confirmation",
    "medium": "one cross-family review",
    "ukrainian-content": "the Ukrainian profile's seats",
    "high": "one cross-family review at --risk high (the resolver picks)",
}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(
        description="Print a pull request's landing tier and reviewer risk.\n"
        "Use risk for the code or infra resolver before review-loop round 1.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.review.tiers --repository owner/name --pr 714\n"
            "  .venv/bin/python -m lu_machinery.review.tiers --rows-file pr-files.json\n"
            "Outputs: one JSON object on stdout with tier, risk, and review. No writes.\n"
            "Security paths raise risk to critical. Risk is null for tiers without a code/infra review\n"
            "unless the security floor applies.\n"
            "Exit codes: 0 result printed (an unreadable file list prints tier high, risk critical);\n"
            "2 invalid arguments. An unreadable tier table falls back to tier high.\n"
            "Related: lu_machinery/config/review_tiers.yaml; agents_extensions/shared/skills/review-loop/"
            "references/policy.md section 2."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pr", type=int, help="pull request number to read through gh (needs --repository)")
    source.add_argument(
        "--rows-file", type=Path,
        help="JSON list of GitHub PR-files rows (filename, status, patch) instead of reading GitHub",
    )
    parser.add_argument("--repository", help="owner/name of the pull request's repository")
    args = parser.parse_args(argv)
    if args.pr is not None and not args.repository:
        parser.error("--pr needs --repository")
    rows: object
    try:
        if args.rows_file is not None:
            rows = json_depth.loads(args.rows_file.read_text(encoding="utf-8"), max_depth=512)
        else:
            from lu_machinery.orchestration.integration_sweep import (
                GitHubAdapter,
                SweepError,
            )

            try:
                rows = GitHubAdapter(Path.cwd()).pr_file_rows(args.repository, args.pr)
            except SweepError:
                rows = None
    except (OSError, ValueError):
        rows = None
    tier = classify_pr_files(rows, repository=args.repository, pr_number=args.pr)
    try:
        risk = effective_review_risk(tier, pr_file_paths(rows))
        if args.repository and repository_review_risk(args.repository) == "critical":
            risk = "critical"
    except ValueError:
        risk = "critical"  # An incomplete file list cannot rule out security paths.
    review = REVIEW_REQUIRED[tier]
    if risk == "critical":
        review = "one cross-family review at --risk critical (the resolver picks)"
        if tier == "ukrainian-content":
            review = f"{review}; {REVIEW_REQUIRED[tier]} for learner content"
    json.dump({"tier": tier, "risk": None if risk in {"trivial", "ukrainian-content"} else risk, "review": review},
              sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
