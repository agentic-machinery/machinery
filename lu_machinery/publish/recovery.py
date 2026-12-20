"""One durable CI rerun allowance per PR head."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.opsec.prepublish import PublishBlocked, normalize_repository

MARKER = re.compile(r"<!-- ci-recovery-evidence\s+(\{.*?\})\s*-->", re.S)
SHA = re.compile(r"[0-9a-f]{40}\Z")
RECOVERY_ACTIONS = frozenset({"run-rerun", "re-enqueue"})
CANCELLED_MERGE_GROUP_RECOVERY_MODE = "cancelled_merge_group_no_artifact"
INCOHERENT_CHECK_RECOVERY_MODE = "incoherent_check_row_full_rerun"
DEFAULT_REQUIRED_WORKFLOW = ".github/workflows/ci.yml"
PR_WORKFLOW_EVENTS = frozenset({"pull_request", "pull_request_target"})
PASSING_RUN_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
_PASSING_JOB_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
_INCOHERENT_JOB_STATUSES = frozenset({"in_progress", "queued", "pending", "waiting", "expected", "requested", "stale"})
_ISO_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)\Z"
)
_WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml\Z")
_MERGE_GROUP_BRANCH = re.compile(r"gh-readonly-queue/(main)/pr-([1-9][0-9]*)-[0-9a-f]{40}")
_CLEAN_CANCELLED_JOB_CONCLUSIONS = frozenset({"success", "skipped", "neutral", "cancelled"})
_CLEAN_CANCELLED_STEP_CONCLUSIONS = frozenset({None, "success", "skipped", "neutral", "cancelled"})


def _is_valid_timestamp(value: object) -> bool:
    """True when *value* is an ISO-8601 UTC/offset timestamp string."""
    if not isinstance(value, str) or not _ISO_TIMESTAMP.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def incoherent_completed_run_job_ids(run: object, jobs: object) -> set[int] | None:
    """Return incoherent job IDs for a completed all-green run, empty set if coherent, or None if invalid.

    Every job in *jobs* must have a passing conclusion, a valid ``completed_at`` timestamp,
    and completed passing steps with valid ``completed_at`` timestamps. A job with status
    ``completed`` is coherent; a job with a known non-completed status (such as
    ``in_progress``) while ``conclusion`` and ``completed_at`` are set is incoherent. Any
    failing, running, missing-field, or mismatched row returns ``None`` so recovery fails closed.
    """
    if not isinstance(run, dict) or not isinstance(jobs, list) or not jobs:
        return None
    run_id = run.get("id")
    if type(run_id) is not int or run_id <= 0:
        return None
    if "event" in run:
        run_event = run.get("event")
        if not isinstance(run_event, str) or run_event not in PR_WORKFLOW_EVENTS:
            return None
    run_conclusion = run.get("conclusion")
    if (
        run.get("status") != "completed"
        or not isinstance(run_conclusion, str)
        or run_conclusion not in PASSING_RUN_CONCLUSIONS
    ):
        return None
    run_head_sha = run.get("head_sha")
    if not isinstance(run_head_sha, str) or not SHA.fullmatch(run_head_sha):
        return None
    run_attempt = run.get("run_attempt")
    if type(run_attempt) is not int or run_attempt < 1:
        return None
    incoherent_ids: set[int] = set()
    for job in jobs:
        if not isinstance(job, dict):
            return None
        job_id = job.get("id")
        if type(job_id) is not int or job_id <= 0:
            return None
        if "run_id" in job and (type(job["run_id"]) is not int or job["run_id"] != run_id):
            return None
        if "run_attempt" in job and (type(job["run_attempt"]) is not int or job["run_attempt"] != run_attempt):
            return None
        if "head_sha" in job and (not isinstance(job["head_sha"], str) or job["head_sha"] != run_head_sha):
            return None
        job_conclusion = job.get("conclusion")
        if not isinstance(job_conclusion, str) or job_conclusion not in _PASSING_JOB_CONCLUSIONS:
            return None
        if not _is_valid_timestamp(job.get("completed_at")):
            return None
        status = job.get("status")
        if status == "completed":
            pass
        elif isinstance(status, str) and status in _INCOHERENT_JOB_STATUSES:
            incoherent_ids.add(job_id)
        else:
            return None
        if "steps" not in job or not isinstance(job["steps"], list):
            return None
        for step in job["steps"]:
            if not isinstance(step, dict):
                return None
            step_conclusion = step.get("conclusion")
            if (
                step.get("status") != "completed"
                or not isinstance(step_conclusion, str)
                or step_conclusion not in _PASSING_JOB_CONCLUSIONS
                or not _is_valid_timestamp(step.get("completed_at"))
            ):
                return None
    return incoherent_ids


def is_valid_workflow_path(value: object) -> bool:
    """True when *value* is a single `.github/workflows/<file>.yml|.yaml` path."""
    return isinstance(value, str) and bool(_WORKFLOW_PATH.fullmatch(value))


def cancelled_merge_group_without_failure(
    run: object,
    jobs: object,
    *,
    required_workflow: str | None = None,
    pr_number: int | None = None,
) -> bool:
    """True only for a completed cancelled merge-group run of the configured CI workflow with zero failing jobs or steps."""
    if not isinstance(run, dict) or not isinstance(jobs, list):
        return False
    if not is_valid_workflow_path(required_workflow):
        return False
    if (
        run.get("event") != "merge_group"
        or run.get("status") != "completed"
        or run.get("conclusion") != "cancelled"
    ):
        return False
    raw_path = run.get("path")
    if not isinstance(raw_path, str) or raw_path.split("@", 1)[0] != required_workflow:
        return False
    run_id = run.get("id")
    branch = run.get("head_branch")
    head = run.get("head_sha")
    match = _MERGE_GROUP_BRANCH.fullmatch(branch) if isinstance(branch, str) else None
    if not match:
        return False
    if pr_number is not None and (type(pr_number) is not int or int(match[2]) != pr_number):
        return False
    if not isinstance(head, str) or not SHA.fullmatch(head):
        return False
    for job in jobs:
        if not isinstance(job, dict):
            return False
        if type(job.get("id")) is not int or job["id"] <= 0:
            return False
        if "run_id" in job and (type(job["run_id"]) is not int or job["run_id"] != run_id):
            return False
        if job.get("status") != "completed":
            return False
        job_conclusion = job.get("conclusion")
        if not isinstance(job_conclusion, str) or job_conclusion not in _CLEAN_CANCELLED_JOB_CONCLUSIONS:
            return False
        if "steps" not in job or not isinstance(job["steps"], list):
            return False
        for step in job["steps"]:
            if not isinstance(step, dict) or "conclusion" not in step:
                return False
            step_conclusion = step["conclusion"]
            if step_conclusion is not None and (
                not isinstance(step_conclusion, str) or step_conclusion not in _CLEAN_CANCELLED_STEP_CONCLUSIONS
            ):
                return False
    return True


def _repo_key(repo: object) -> str:
    """Canonical host/owner/name so ``owner/name`` and ``github.com/owner/name`` share one row."""
    if not isinstance(repo, str) or not repo.isascii() or not repo.strip():
        raise PublishBlocked("RECOVERY_RECORD_UNAVAILABLE: repository identity invalid")
    normalized = normalize_repository(repo)
    if normalized == "unknown":
        raise PublishBlocked("RECOVERY_RECORD_UNAVAILABLE: repository identity invalid")
    return normalized


def _repo_lookup_keys(repo: object) -> tuple[str, ...]:
    canonical = _repo_key(repo)
    assert isinstance(repo, str)
    raw = repo.strip().lower()
    slug = canonical.split("/", 1)[1]
    return tuple(dict.fromkeys((canonical, slug, raw)))


def _require_target(repo: object, number: object, head: object) -> tuple[str, int, str]:
    key = _repo_key(repo)
    if type(number) is not int or number <= 0 or not isinstance(head, str) or not SHA.fullmatch(head):
        raise PublishBlocked("RECOVERY_RECORD_UNAVAILABLE: PR head identity invalid")
    return key, number, head


def require_queue_diff(evidence: dict, run: dict, fetch: Callable[..., dict]) -> None:
    """Bind a service-failure diagnosis to every path in the failed queue candidate.

    Read the event's original base from its same-run artifact, then compare
    those immutable SHAs. This includes earlier PRs in a grouped candidate
    without inferring group membership from the leading PR in a ref name.
    GitHub limits comparison files to 300, so a saturated response is unknown.
    Matching failed-job names never establish that changes are unrelated.
    """
    try:
        match = _MERGE_GROUP_BRANCH.fullmatch(run["head_branch"])
        head = run["head_sha"]
        if not match or not SHA.fullmatch(head) or evidence["tested_sha"] != head:
            raise ValueError
        record = fetch("queue-candidate", number=evidence["run_id"])
        if (record["head_sha"] != head or record["head_ref"] != "refs/heads/" + run["head_branch"]
                or record["run_id"] != evidence["run_id"] or record["run_attempt"] != run["run_attempt"]):
            raise ValueError
        base = record["base_sha"]
        if not SHA.fullmatch(base) or base == head:
            raise ValueError
        diff = fetch("compare", base=base, head=head)
        files = diff["files"]
        if (diff["base_commit"]["sha"] != base or diff["merge_base_commit"]["sha"] != base
                or diff["status"] != "ahead" or not isinstance(files, list) or len(files) >= 300):
            raise ValueError
        paths = set()
        for row in files:
            for key in ("filename", "previous_filename"):
                if key not in row and key == "previous_filename":
                    continue
                name = row[key]
                if (not isinstance(name, str) or not name or name.startswith("/")
                        or any(part in {"", ".", ".."} for part in name.split("/"))
                        or any(ord(c) < 32 for c in name) or "\\" in name):
                    raise ValueError
                paths.add(name)
        proof = evidence["queue_group_diff"]
        if (proof["base_sha"] != base or proof["head_sha"] != head
                or proof["paths"] != sorted(paths)):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise PublishBlocked(
            "RECOVERY_QUEUE_DIFF_UNKNOWN: diagnose the complete queue-group base/head diff, including renamed paths"
        ) from None


def ledger_path(cwd: Path) -> Path:
    """Anchor rerun callers to Git's common directory, never a worktree-local store."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        common = Path(result.stdout.strip())
        if not common.is_absolute() or not common.is_dir():
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise PublishBlocked("RECOVERY_RECORD_UNAVAILABLE: Git common directory unknown") from None
    return common / "ci-recovery.sqlite3"


def first_attempt(path: Path, repo: str, number: int, head: str) -> dict | None:
    """Read durable rerun consumption for the exact PR head."""
    keys = _repo_lookup_keys(repo)
    _, number, head = _require_target(repo, number, head)
    try:
        if path.exists():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
                placeholders = ",".join("?" for _ in keys)
                row = db.execute(
                    f"SELECT attempt FROM recovery WHERE repo IN ({placeholders}) AND pr=? AND head=?",
                    (*keys, number, head),
                ).fetchone()
                if row:
                    parsed = json_depth.loads(row[0], max_depth=512)
                    if not isinstance(parsed, dict):
                        raise ValueError("malformed recovery attempt")
                    return parsed
        return None
    except (OSError, ValueError, AttributeError, sqlite3.Error):
        raise PublishBlocked("RECOVERY_RECORD_UNAVAILABLE: allowance unreadable") from None


def spent_reason(attempt: dict) -> str:
    """A typed refusal names the first attempt without exposing local paths."""
    return (
        f"RECOVERY_ALLOWANCE_SPENT: first={attempt['action']} at={attempt['at']} run={attempt.get('run_id', 'unknown')}"
    )


def require_infra_diagnosis_evidence(evidence: dict) -> None:
    """Require positive infrastructure diagnosis and explicit undermines_approval=False for same-head re-enqueue."""
    if evidence.get("diagnosis") != "infrastructure":
        raise PublishBlocked(
            "RECOVERY_INFRA_DIAGNOSIS_REQUIRED: positive infrastructure diagnosis required"
        )
    if evidence.get("undermines_approval") is not False:
        raise PublishBlocked(
            "RECOVERY_REVIEW_DISPOSITION_REQUIRED: explicit undermines_approval=false required"
        )


def evidence_from_comments(
    comments: list,
    number: int,
    head: str,
    *,
    authenticated_login: str,
    run_id: int | None = None,
    require_infra_diagnosis: bool = False,
    allow_empty_jobs: bool = False,
) -> dict:
    """Require the written evidence to already exist on this PR and exact head.

    Any posted evidence for this PR/head that marks ``undermines_approval``, names
    failing tests, or carries a non-infrastructure diagnosis fails closed immediately.
    When ``require_infra_diagnosis`` is True (same-head re-enqueue recovery), positive
    ``diagnosis == "infrastructure"`` and explicit ``undermines_approval is False`` are
    mandatory.
    """
    from lu_machinery.orchestration.integration_sweep import TRUSTED_ASSOCIATIONS, _author_login, _field

    for comment in reversed(comments):
        if not isinstance(comment, dict) or type(comment.get("id")) is not int or comment["id"] <= 0:
            continue
        if (
            _author_login(comment) != authenticated_login
            or _field(comment, "author_association", "authorAssociation") not in TRUSTED_ASSOCIATIONS
        ):
            continue
        for match in MARKER.finditer(str(comment.get("body", ""))):
            try:
                evidence = json_depth.loads(match[1], max_depth=512)
            except ValueError:
                continue
            if not isinstance(evidence, dict):
                continue
            jobs = evidence.get("job_ids")
            if (
                type(evidence.get("pr")) is int
                and evidence["pr"] == number
                and evidence.get("head") == head
                and SHA.fullmatch(head)
                and type(evidence.get("run_id")) is int
                and evidence["run_id"] > 0
                and (run_id is None or evidence["run_id"] == run_id)
                and isinstance(jobs, list)
                and (bool(jobs) or allow_empty_jobs)
                and all(type(job) is int and job > 0 for job in jobs)
                and len(set(jobs)) == len(jobs)
                and isinstance(evidence.get("tested_sha"), str)
                and SHA.fullmatch(evidence["tested_sha"])
                and all(
                    isinstance(evidence.get(key), str) and evidence[key].strip()
                    for key in ("failure_evidence", "unrelated_to_diff")
                )
            ):
                if "undermines_approval" in evidence and evidence["undermines_approval"] is not False:
                    raise PublishBlocked(
                        "RECOVERY_REVIEW_DISPOSITION_REQUIRED: CI evidence undermines approval; "
                        "reviewer disposition required before recovery"
                    )
                if "failed_tests" in evidence:
                    failed_tests = evidence["failed_tests"]
                    if not isinstance(failed_tests, list) or len(failed_tests) > 0:
                        raise PublishBlocked(
                            "RECOVERY_TEST_FAILURE_FORBIDDEN: a failing test node is never infrastructure"
                        )
                if "diagnosis" in evidence and evidence["diagnosis"] != "infrastructure":
                    raise PublishBlocked(
                        "RECOVERY_INFRA_DIAGNOSIS_REQUIRED: positive infrastructure diagnosis required"
                    )
                if require_infra_diagnosis:
                    require_infra_diagnosis_evidence(evidence)
                return {**evidence, "comment_id": comment["id"]}
    raise PublishBlocked(
        "RECOVERY_EVIDENCE_MISSING: run/job IDs, tested SHA, failure evidence and diff diagnosis required on PR"
    )


_ACTIONS_JOB_URL = re.compile(r"https://github\.com/[^/]+/[^/]+/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)\Z")
_FAILED_RUN_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required"})
_FAILED_JOB_CONCLUSIONS = _FAILED_RUN_CONCLUSIONS | {"startup_failure"}


def _require_every_record_infrastructure(comments: list, number: int, head: str, login: str, run_id: int) -> None:
    """Refuse when any trusted record for this PR, head and run is not a positive infrastructure diagnosis.

    :func:`evidence_from_comments` returns the newest qualifying record, so an earlier
    record naming a failing test node would stay unread. Each marker is parsed on its own.
    """
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        for match in MARKER.finditer(str(comment.get("body", ""))):
            try:
                evidence_from_comments(
                    [{**comment, "body": match[0]}], number, head, authenticated_login=login,
                    run_id=run_id, require_infra_diagnosis=True,
                )
            except PublishBlocked as exc:
                if not str(exc).startswith("RECOVERY_EVIDENCE_MISSING:"):
                    raise


def require_infrastructure_failures(
    repository: str,
    number: int,
    head: str,
    failing_rows: list,
    *,
    get_json: Callable[[str], object],
    evidence_context: Callable[[], tuple[list, str]],
) -> list[dict]:
    """Prove that every failing PR check at ``head`` is CI infrastructure, or raise PublishBlocked (#2408).

    The proof is the evidence ``run-rerun`` already requires: per failed Actions run, a
    trusted ``ci-recovery-evidence`` record on this PR and exact head, naming that run and
    exactly its failed jobs, with a positive infrastructure diagnosis and no failing test
    node, read by :func:`evidence_from_comments`; every other trusted record for that run
    must agree. Each run must be a completed failed first attempt of a PR workflow at this
    exact head and PR. A failed job in a completed PR run that GitHub concluded passing is a
    ``continue-on-error`` advisory job (#2985): it needs no record and is not recovered, but
    every trusted record naming its run must still agree, and at least one failed run must
    remain to prove. The failed checks are the failing rollup rows the guard judged
    (``failing_rows``) and the latest failed attempt of each check in the head's complete
    check-run listing, collapsed by the guard's workflow-aware supersession rules. Each
    must be a GitHub Actions job of this repository; a third-party check, a status context,
    a failed job without a record, or any unreadable read refuses. ``evidence_context``
    returns ``(comments, authenticated_login)``. Returns the matched records.
    """
    from lu_machinery.github_check_rollup import bind_workflow_runs, collapse_status_rollup, project_check_runs
    from lu_machinery.publish.merge_guard import _read_all_pages, _repository_urls, _rollup_result

    def actions_job(url: object) -> tuple[int, int] | None:
        match = _ACTIONS_JOB_URL.fullmatch(url) if isinstance(url, str) else None
        if match is None or url not in _repository_urls(repository, f"actions/runs/{match[1]}/job/{match[2]}"):
            return None
        return int(match[1]), int(match[2])

    if not failing_rows:
        raise PublishBlocked("RECOVERY_EVIDENCE_MISSING: no failing check rows to diagnose")
    listing = _read_all_pages(
        get_json, f"repos/{repository}/commits/{head}/check-runs?filter=all&per_page=100", "check_runs",
    )
    if listing is None:
        raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: live evidence unavailable")
    run_reads: dict[int, object] = {}

    def read_run(run_id: int) -> object:
        if run_id not in run_reads:
            run_reads[run_id] = get_json(f"repos/{repository}/actions/runs/{run_id}")
        return run_reads[run_id]

    # An Actions check run's ID is its job ID; only GitHub assigns the app identity.
    actions_checks: dict[int, tuple[object, int]] = {}
    for check in listing["check_runs"]:
        if not isinstance(check, dict) or check.get("head_sha") != head:
            raise PublishBlocked("RECOVERY_RUN_INVALID: malformed check-run metadata")
        app = check.get("app")
        job = actions_job(check.get("details_url"))
        if (isinstance(app, dict) and app.get("slug") == "github-actions" and job is not None
                and type(check.get("id")) is int and check["id"] == job[1]):
            actions_checks[check["id"]] = (check.get("name"), job[0])
    not_actions = "RECOVERY_RUN_INVALID: a failing check is not an Actions job of this repository"
    failed_jobs: set[tuple[int, int]] = set()
    # The failing rows the guard judged, each bound to the Actions check run with its ID and name.
    for row in failing_rows:
        if not isinstance(row, dict) or row.get("__typename") != "CheckRun":
            raise PublishBlocked(not_actions)
        # REST projections carry the check-run ID directly; GitHub's rollup supplies the job URL.
        job = actions_job(row.get("details_url") or row.get("detailsUrl"))
        if (
            job is None
            or row.get("id", job[1]) != job[1]
            or actions_checks.get(job[1]) != (row.get("name"), job[0])
        ):
            raise PublishBlocked(not_actions)
        failed_jobs.add(job)
    # The listing's latest attempt of each check, by the guard's supersession rules, so a
    # check reported after the rollup read is proven too and a superseded attempt is not.
    bound = bind_workflow_runs(listing["check_runs"], head, repository, read_run)
    if bound is None:
        if not all(isinstance(run, dict) for run in run_reads.values()):
            raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: live evidence unavailable")
        if any(run.get("head_sha") != head for run in run_reads.values() if isinstance(run, dict)):
            raise PublishBlocked("RECOVERY_HEAD_MOVED: run belongs to another PR head")
        raise PublishBlocked("RECOVERY_RUN_INVALID: check runs do not bind to their Actions runs")
    for row in collapse_status_rollup(project_check_runs(bound)):
        if not isinstance(row, dict) or _rollup_result(row) != "FAILURE":
            continue
        job = actions_job(row.get("details_url"))
        if row.get("id") not in actions_checks or job is None or job[1] != row.get("id"):
            raise PublishBlocked(not_actions)
        failed_jobs.add(job)
    runs: dict[int, set[int]] = {}
    for check_run, check_job in failed_jobs:
        runs.setdefault(check_run, set()).add(check_job)
    comments, login = evidence_context()
    proofs = []
    for run_id, check_jobs in sorted(runs.items()):
        run = read_run(run_id)
        if not isinstance(run, dict) or run.get("id") != run_id:
            raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: live evidence unavailable")
        associations = run.get("pull_requests")
        association = (
            associations[0] if isinstance(associations, list) and len(associations) == 1
            and isinstance(associations[0], dict) else {}
        )
        association_head = association.get("head")
        # GitHub concludes a run "success" over a failed continue-on-error job: that job is advisory.
        advisory = run.get("status") == "completed" and run.get("conclusion") in PASSING_RUN_CONCLUSIONS
        if (
            run.get("event") not in PR_WORKFLOW_EVENTS
            or run.get("status") != "completed"
            or (not advisory and (
                run.get("conclusion") not in _FAILED_RUN_CONCLUSIONS
                or run.get("run_attempt") != 1
                or type(run.get("run_attempt")) is not int
            ))
        ):
            raise PublishBlocked("RECOVERY_RUN_INVALID: completed failed first attempt of a PR run required")
        if (
            run.get("head_sha") != head
            or not isinstance(association_head, dict)
            or association.get("number") != number
            or type(association.get("number")) is not int
            or association_head.get("sha") != head
        ):
            raise PublishBlocked("RECOVERY_HEAD_MOVED: run belongs to another PR head")
        jobs = _read_all_pages(get_json, f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100", "jobs")
        if jobs is None:
            raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: live evidence unavailable")
        failed_ids: set[int] = set()
        seen: set[int] = set()
        for job in jobs["jobs"]:
            job_id = job.get("id") if isinstance(job, dict) else None
            conclusion = job.get("conclusion") if isinstance(job, dict) else None
            if (
                type(job_id) is not int
                or job_id <= 0
                or job_id in seen
                or ("run_id" in job and job["run_id"] != run_id)
                or job.get("status") != "completed"
                or not isinstance(conclusion, str)
                or conclusion not in _FAILED_JOB_CONCLUSIONS | PASSING_RUN_CONCLUSIONS
            ):
                raise PublishBlocked("RECOVERY_RUN_INVALID: malformed job metadata")
            seen.add(job_id)
            if conclusion in _FAILED_JOB_CONCLUSIONS:
                failed_ids.add(job_id)
        _require_every_record_infrastructure(comments, number, head, login, run_id)
        if advisory:
            if not check_jobs <= failed_ids:
                raise PublishBlocked("RECOVERY_RUN_INVALID: an advisory check is not a failed job of its run")
            continue
        evidence = evidence_from_comments(
            comments, number, head, authenticated_login=login, run_id=run_id, require_infra_diagnosis=True,
        )
        if evidence["tested_sha"] != run["head_sha"]:
            raise PublishBlocked("RECOVERY_EVIDENCE_MISMATCH: tested SHA does not match run")
        if not failed_ids or failed_ids != set(evidence["job_ids"]) or not check_jobs <= failed_ids:
            raise PublishBlocked("RECOVERY_EVIDENCE_MISMATCH: every failing job must be diagnosed")
        proofs.append(evidence)
    if not proofs:
        raise PublishBlocked("RECOVERY_RUN_INVALID: only advisory jobs failed; no failed run to recover")
    return proofs


def consume(path: Path, repo: str, number: int, head: str, action: str, evidence: dict) -> None:
    """Commit a reservation before mutation; uncertain/failed transport never refunds it."""
    canonical, number, head = _require_target(repo, number, head)
    if action not in RECOVERY_ACTIONS:
        raise PublishBlocked(f"RECOVERY_ACTION_INVALID: unsupported recovery action {action!r}")
    keys = _repo_lookup_keys(repo)
    try:
        with closing(sqlite3.connect(path, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS recovery (repo TEXT, pr INTEGER, head TEXT, attempt TEXT NOT NULL, PRIMARY KEY (repo, pr, head))"
            )
            # The transaction serializes this read and insert across concurrent rerun/re-enqueue requests.
            placeholders = ",".join("?" for _ in keys)
            row = db.execute(
                f"SELECT attempt FROM recovery WHERE repo IN ({placeholders}) AND pr=? AND head=?",
                (*keys, number, head),
            ).fetchone()
            if row:
                raise PublishBlocked(spent_reason(json_depth.loads(row[0], max_depth=512)))
            attempt = {**evidence, "action": action, "at": datetime.now(UTC).isoformat()}
            db.execute("INSERT INTO recovery VALUES (?, ?, ?, ?)", (canonical, number, head, json.dumps(attempt)))
    except PublishBlocked:
        raise
    except (OSError, ValueError, AttributeError, sqlite3.Error):
        raise PublishBlocked("RECOVERY_RECORD_UNAVAILABLE: reservation failed; mutation refused") from None
