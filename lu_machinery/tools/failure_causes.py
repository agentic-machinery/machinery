#!/usr/bin/env python3
"""Count daily recurring task failures directly from the read-only task store (#3494).

Reads ended task records through ``iter_strict_task_inventory`` (no new store or cache)
so both the command line and the Monitor page report the same daily counts and reasons.
Use this to track recurring failure counts over any UTC date range; do not use it to
mutate or archive task records.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.dispatcher.store import TERMINAL, tasks_dir
from lu_machinery.dispatcher.types import NEVER_STARTED
from lu_machinery.identity import resolve_family
from lu_machinery.orchestration import task_record_store
from lu_machinery.orchestration.dispatch_admission import (
    _is_valid_run_identity,
    is_admission_deferred,
    is_read_only_review,
    is_safe_identical_copy,
    read_regular_task_record_bytes,
    scan_record_candidates,
)
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work, is_public_cause, safety_filter_refusal

SCHEMA_VERSION = "failure-causes.v1"

CAUSE_ROWS: tuple[tuple[str, str], ...] = (
    ("start_refused_no_room", "Start refused, no room"),
    ("report_form_wrong", "Work done, report form wrong"),
    ("review_refused", "Review refused before it starts"),
    ("provider_safety_refusal", "Refused by provider safety filter"),
    ("placement_transfer_lost", "Result not taken over from another server"),
    ("nothing_pushed", "Nothing pushed"),
    ("crashed", "Crashed"),
)

_STATUS_ROWS = (("failed", "Failed"), (NEVER_STARTED, "Never started"))
# Older settled records also occur in the daily inventory. These labels confer no settlement authority.
_ENDED = TERMINAL | {"ran", "interrupted", "refused", NEVER_STARTED}
_CAUSE_LABELS: dict[str, str] = dict(CAUSE_ROWS)
_COMMIT_COUNT_CAUSES = {"no_commits_no_changes", "commit_count_unknown", "no_commits_or_unknown"}

_NON_PREVENTABLE_REVIEW_REASONS = frozenset({
    "github_transient",
    "review_required_check_unverifiable",
})

_UNNAMED_CRASH_REASONS = frozenset({
    "unnamed_crash",
    "provider_exited_unsuccessfully",
    "supervisor_exited_without_result",
})

_PLACEMENT_EMBEDDED_MARKERS: tuple[str, ...] = (
    "hands_serve:",
    "dispatch_isolation_failed",
)

DEFAULT_WINDOW_DAYS = 7  # not-a-parameter: CLI display window default

_EPILOG = """\
Examples:
  "$LU_PYTHON" -m lu_machinery.tools.failure_causes --days 7
  "$LU_PYTHON" -m lu_machinery.tools.failure_causes --from 2026-12-21 --to 2026-12-24 --breakdown
  "$LU_PYTHON" -m lu_machinery.tools.failure_causes --days 4 --json

Outputs:
  Writes a Markdown table (or JSON with --json) to stdout. Strictly read-only;
  creates no files, stores, or caches.

Exit codes:
  0  Counts computed and printed.
  1  Invalid date range, missing/unreadable task store, or corrupt task record.
  2  Invalid command-line arguments.

Related:
  Issue #3494; lu_machinery.orchestration.dispatch_admission.iter_strict_task_inventory.
"""


def _parse_iso_date(value: date | str, *, label: str) -> date:
    if isinstance(value, datetime):
        return value.astimezone(UTC).date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {label} date {value!r}; expected YYYY-MM-DD") from exc


def _record_day(record: Mapping[str, Any]) -> str | None:
    """UTC calendar day (YYYY-MM-DD) for a terminal task record, or None if unavailable."""
    for key in ("finished_at", "started_at"):
        raw = record.get(key)
        if not isinstance(raw, str) or len(raw) < 10:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                return date.fromisoformat(raw[:10]).isoformat()
            except ValueError:
                continue
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC)
        return parsed.date().isoformat()
    return None


def _review_refusal_reason(record: Mapping[str, Any], error: str) -> str:
    if "REVIEW_REQUIRED_CHECK_FAILED" in error:
        return "review_required_check_failed"
    if "REVIEW_OUTCOME_REQUIRED" in error:
        return "review_outcome_required_verdict" if ": verdict" in error else "review_outcome_required_findings"
    if "not outside the branch's author families" in error:
        return "same_family_branch_advisory" if record.get("pr") is None else "same_family_branch_pr"
    if "REVIEW_BUDGET_EXHAUSTED" in error:
        return "review_budget_exhausted"
    if "review repository checkout unavailable" in error:
        return "review_repo_checkout_unavailable"
    if "review independence requires two known, different model families" in error:
        return "unknown_or_same_model_families"
    if "branch author families unavailable" in error:
        return "branch_author_families_unavailable"
    if "REVIEW_REQUIRED_CHECK_UNVERIFIABLE" in error:
        return "review_required_check_unverifiable"
    if "github_rate_limited" in error or "github_http_error" in error:
        return "github_transient"
    if "checkout does not match the PR head SHA" in error or "PR commit set differs" in error:
        return "head_mismatch"
    if "review_profile_refused" in error:
        return "review_profile_refused"
    if "review_repo_required" in error:
        return "review_repo_required"
    if "mixed-family review requires" in error:
        return "mixed_family_seat_ineligible"
    return "other_review_refusal"


def _placement_reason(never_started_reason: str, error: str) -> str:
    if never_started_reason == "worker_placement" or "dispatch_isolation_failed" in error:
        return "worker_placement_isolation"
    if "placement_unreachable" in error:
        return "placement_unreachable"
    if "placement_landing_refused:publication_unverifiable" in error:
        return "landing_publication_unverifiable"
    if "placement_landing_refused:not_descendant" in error:
        return "landing_not_descendant"
    if "placement_landing_refused:paths_unverifiable" in error:
        return "landing_paths_unverifiable"
    if "placement_landing_refused:git_TimeoutExpired" in error:
        return "landing_git_timeout"
    if "placement_landing_refused:" in error:
        return "landing_other"
    if "placement_landing_unknown" in error:
        return "landing_unknown"
    if "placement_publish_refused:" in error:
        return "publish_refused"
    if "placement_publish_unknown" in error:
        return "publish_unknown"
    if "placement_publish_expired" in error:
        return "publish_expired"
    if "placement_not_imported" in error:
        return "not_imported"
    if "placement_stop_refused" in error:
        return "placement_stop_refused"
    if "placement_stop_unproven" in error:
        return "placement_stop_unproven"
    if "placement_start_refused:" in error:
        return "placement_start_refused"
    if "placement_prepare_refused:" in error:
        return "placement_prepare_refused"
    if "placement_supervisor_failed" in error:
        return "placement_supervisor_failed"
    if "placement_commits_missing" in error:
        return "placement_commits_missing"
    if "placement_import_refused:import_deadline" in error:
        return "import_deadline"
    if "placement_artifacts_invalid" in error:
        return "import_artifacts_invalid"
    if "placement_import_refused:parser_input_too_large" in error:
        return "import_parser_input_too_large"
    if "review_test_environment_unavailable" in error or "review_test_environment_stale" in error:
        return "import_review_test_env"
    if "placement_sources_read_timeout" in error:
        return "import_sources_read_timeout"
    if "placement_import_refused:receipt: write_boundary_refused: cancelled" in error:
        return "import_cancelled"
    if "placed_site_deps_invalid" in error:
        return "hands_serve_site_deps_invalid"
    if "placement_sources_binding_invalid" in error:
        return "hands_serve_sources_binding_invalid"
    if "hands_serve: exec_failed:" in error:
        return "hands_serve_exec_failed"
    if "placement_sources_read_unproven" in error:
        return "placement_sources_read_unproven"
    if "placement_start_unknown" in error:
        return "placement_start_unknown"
    if "placement_import_refused:" in error:
        return "import_other"
    if "hands_serve:" in error:
        return "hands_serve_other"
    return "other_placement"


def _crash_reason(record: Mapping[str, Any], error: str) -> str:
    rc_reason = record.get("returncode_reason")
    if rc_reason == "dispatch_died_after_admission":
        return "dispatch_died_after_admission"
    if error == "supervisor exited without a result":
        return "supervisor_exited_during_settlement" if record.get("settling_at") else "supervisor_exited_without_result"
    if error == "provider exited unsuccessfully" and not (isinstance(rc_reason, str) and rc_reason.strip()):
        return "provider_exited_unsuccessfully"
    if (isinstance(rc_reason, str) and rc_reason.strip()) or error.strip():
        return "other_named_crash"
    return "unnamed_crash"


def _strip_orphaned_prefix(error: str) -> str:
    """Strip a leading ``orphaned_child_tasks: ...; `` wrapper added by worker settlement."""
    if error.startswith("orphaned_child_tasks:") and ";" in error:
        return error.split(";", 1)[1].lstrip()
    return error


def _has_error_prefix(error: str, prefix: str) -> bool:
    """Whether ``error`` or any semicolon-separated segment starts with ``prefix``."""
    return any(part.strip().startswith(prefix) for part in error.split(";"))


def classify_failure_cause(
    record: Mapping[str, Any],
    *,
    record_path: Path | None = None,
) -> tuple[str | None, str | None]:
    """Classify one terminal task record into ``(cause_key, reason_key)``.

    Returns ``(None, None)`` for ``done`` tasks and terminal failures outside the six tracked
    recurring causes. Precedence is deterministic so no task is counted in two primary rows.
    """
    status = task_record_store.display_status(record)
    if status not in _ENDED or status == "done":
        return None, None
    if is_admission_deferred(record):
        return None, None
    if status == "no_deliverable" and not counts_as_lost_work(record, record_path=record_path):
        return None, None
    nsr = str(record.get("never_started_reason") or "") if status == NEVER_STARTED else ""
    error = _strip_orphaned_prefix(str(record.get("error") or ""))

    if nsr == "admission_capacity" or error.startswith("admission_capacity:"):
        return "start_refused_no_room", "admission_capacity"
    if error == "changes_report_missing_or_invalid":
        return "report_form_wrong", "changes_report_missing_or_invalid"
    if nsr == "review_setup_refusal" or error.startswith("review_setup_refusal:"):
        return "review_refused", _review_refusal_reason(record, error)
    if (refusal := safety_filter_refusal(record)) is not None:
        cause, provider = refusal
        return "provider_safety_refusal", f"{provider}:{cause}"
    if nsr not in ("admission_capacity", "route_eligibility") and (
        nsr == "worker_placement"
        or _has_error_prefix(error, "placement_")
        or any(marker in error for marker in _PLACEMENT_EMBEDDED_MARKERS)
    ):
        return "placement_transfer_lost", _placement_reason(nsr, error)
    if status == "crashed":
        return "crashed", _crash_reason(record, error)
    if status == "no_deliverable":
        ndr = str(record.get("no_deliverable_reason") or "")
        if (
            record.get("mode") == "read-only"
            or ndr.startswith("missing_final_message")
            or error.startswith(("outside_owned_paths", "owned_paths_"))
            or _has_error_prefix(error, "orchestrator_")
        ):
            return None, None
        if (code := error.partition(":")[0]) in _COMMIT_COUNT_CAUSES:
            reason = f"{code}_pr_scope" if record.get("pr_scope") else code
        elif error in ("work_not_pushed_or_unknown", "worktree_dirty_or_unknown"):
            reason = error
        else:
            reason = "other_nothing_pushed"
        return "nothing_pushed", reason
    return None, None


def failure_cause(
    record: Mapping[str, Any],
    *,
    record_path: Path | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(cause_key, label)`` for one terminal task record, or ``(None, None)``.

    Single per-record classifier shared by the CLI table and the Monitor page (#3494).
    """
    cause_key, _ = classify_failure_cause(record, record_path=record_path)
    if cause_key is None:
        return None, None
    return cause_key, _CAUSE_LABELS[cause_key]


def is_work_done_recorded_failed(record: Mapping[str, Any]) -> bool:
    """Whether a task ended failed/no_deliverable despite proven delivery or possible PR-scope work (#3167).

    For ``--pr-scope`` write runs, matches only empty or unknown commit counts (possible false failure
    where work may have been pushed to a scoped PR); real failures like ``outside_owned_paths`` or
    ``worktree_dirty_or_unknown`` return ``False``.
    """
    status = task_record_store.display_status(record)
    error = _strip_orphaned_prefix(str(record.get("error") or ""))
    if status == "failed" and (record.get("delivery_merge_sha") or error == "changes_report_missing_or_invalid"):
        return True
    return status == "no_deliverable" and bool(record.get("pr_scope")) and error.partition(":")[0] in _COMMIT_COUNT_CAUSES


def _resolve_day_range(
    *,
    days: int,
    start_date: date | str | None,
    end_date: date | str | None,
    now: datetime | None,
) -> tuple[date, date, list[str]]:
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError(f"days must be a positive integer, got {days!r}")
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    resolved_end = _parse_iso_date(end_date, label="end") if end_date is not None else ref_now.date()
    if start_date is not None:
        resolved_start = _parse_iso_date(start_date, label="start")
    else:
        try:
            resolved_start = resolved_end - timedelta(days=days - 1)
        except OverflowError as exc:
            raise ValueError(f"days value {days!r} is out of range for end date {resolved_end.isoformat()}") from exc
    if resolved_start > resolved_end:
        raise ValueError(f"start date {resolved_start.isoformat()} is after end date {resolved_end.isoformat()}")
    span = (resolved_end - resolved_start).days + 1
    day_list = [(resolved_start + timedelta(days=offset)).isoformat() for offset in range(span)]
    return resolved_start, resolved_end, day_list


def _iter_strict_task_records(
    tasks_root: Path,
    *,
    include_archive: bool = True,
    not_before: float | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield ``(record_path, record)`` with the same fail-closed guarantees as ``iter_strict_task_inventory``."""
    with task_record_store.task_archive_lock(tasks_root):
        candidates = scan_record_candidates(tasks_root)
        if include_archive:
            archive_dir = tasks_root / task_record_store.ARCHIVE_DIR_NAME
            try:
                archive_dir.lstat()
            except FileNotFoundError:
                archive_present = False
            else:
                archive_present = True
            if archive_present:
                candidates.extend(scan_record_candidates(archive_dir))
        for listed in candidates:
            if task_record_store.written_before(listed, not_before):
                continue
            try:
                raw = read_regular_task_record_bytes(listed)
                parsed = task_record_store.parse_task_record(listed, raw)
            except task_record_store.TaskIdentityMismatch as exc:
                if is_safe_identical_copy(exc):
                    continue
                raise ValueError(f"unreadable task record {listed.name}") from None
            except (OSError, ValueError, RecursionError):
                raise ValueError(f"unreadable task record {listed.name}") from None
            if parsed is None:
                continue
            if not _is_valid_run_identity(parsed.get("task_id")):
                raise ValueError(f"unreadable task record {listed.name}")
            yield listed, parsed


def review_safety_line(tasks_root: Path, *, until: datetime) -> str | None:
    """Count refused attempts in the last 24 hours and the first completed retry per review target."""
    from lu_machinery.review.record_cf_verdict import review_role_excluded

    since = until - timedelta(days=1)  # not-a-parameter: rolling 24-hour report window
    providers: Counter[str] = Counter()
    follow_ups: Counter[str] = Counter({"Claude": 0})
    pending: dict[tuple[str, int | str, str | None], datetime] = {}
    reviews = []
    for path, record in _iter_strict_task_records(tasks_root, not_before=min(since.timestamp(), time.time())):
        if record.get("status") not in ("failed", "done") or not is_read_only_review(record):
            continue
        finished = task_record_store.parse_utc_timestamp(record.get("finished_at"))
        if finished is None or not since <= finished < until or review_role_excluded(record):
            continue
        reviews.append((finished, path, record))

    for finished, path, record in sorted(reviews, key=lambda item: item[0]):
        repo = record.get("repository") or record.get("repo")
        target = record.get("pr") or record.get("review_branch")
        head = record.get("pinned_head") or record.get("worktree_base_sha")
        key = (repo, target, head) if (
            isinstance(repo, str) and isinstance(target, (str, int)) and not isinstance(target, bool)
            and (head is None or isinstance(head, str))
        ) else None
        cause, reason = classify_failure_cause(record, record_path=path)
        if cause == "provider_safety_refusal" and reason:
            providers[reason.partition(":")[0]] += 1
            if key is not None:
                pending.setdefault(key, finished)
        elif record["status"] == "done" and key in pending:
            started = task_record_store.parse_utc_timestamp(record.get("started_at"))
            if started is not None and started >= pending[key]:
                model = record.get("resolved_model") or record.get("model") or record.get("agent")
                family = resolve_family(model) if isinstance(model, str) else "unknown"
                follow_ups["Claude" if family == "anthropic" else family] += 1
                del pending[key]

    if not providers:
        return None
    by_provider = ", ".join(f"{name} {count}" for name, count in sorted(providers.items()))
    completed = ", ".join(f"{name} {count}" for name, count in sorted(follow_ups.items()))
    total = sum(providers.values())
    return (
        f"Safety filters ended {total} review{'s' if total != 1 else ''} in the last 24 hours ({by_provider}). "
        f"Completed follow-ups ({completed})."
    )


def count_failure_causes(
    *,
    days: int = DEFAULT_WINDOW_DAYS,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    tasks_root: Path | None = None,
    include_archive: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Count ended tasks by UTC day and recurring failure cause from the strict task inventory.

    Read-only: opens task records under ``tasks_root`` (default ``store.tasks_dir()``) via
    ``iter_strict_task_inventory`` and creates no store or side-effect files. Raises
    ``ValueError`` or ``OSError`` if the task store is missing, unreadable, or holds a corrupt
    task record.
    """
    resolved_start, resolved_end, day_list = _resolve_day_range(
        days=days, start_date=start_date, end_date=end_date, now=now,
    )
    day_set = set(day_list)
    root = Path(tasks_root) if tasks_root is not None else tasks_dir()
    start_midnight = datetime(resolved_start.year, resolved_start.month, resolved_start.day, tzinfo=UTC)
    # Skip archived files last written more than one day before the requested window (and before real
    # wall clock so tests using synthetic future dates still read freshly created fixtures).
    not_before = min(start_midnight.timestamp(), time.time()) - 86400.0

    all_ended: Counter[str] = Counter()
    false_failed: Counter[str] = Counter()
    cause_counts: dict[str, Counter[str]] = {key: Counter() for key, _ in (*CAUSE_ROWS, *_STATUS_ROWS)}
    reason_counts: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))

    for record_path, record in _iter_strict_task_records(root, include_archive=include_archive, not_before=not_before):
        status = task_record_store.display_status(record)
        if status is None or status not in _ENDED:
            continue
        day = _record_day(record)
        if day is None or day not in day_set:
            continue
        all_ended[day] += 1
        if is_work_done_recorded_failed(record):
            false_failed[day] += 1
        cause, reason = classify_failure_cause(record, record_path=record_path)
        # Keep the existing issue-specific breakdown (including review refusal diagnostics)
        # separate from the exhaustive split of refused starts and failed runs.
        if status in ("failed", NEVER_STARTED):
            cause_counts[status][day] += 1
            if status == NEVER_STARTED:
                code = record["never_started_reason"]
            else:
                code = reason or next((record[k] for k in ("returncode_reason", "error")
                                       if is_public_cause(record.get(k))), "other")
            reason_counts[status][code][day] += 1
        if cause is not None:
            cause_counts[cause][day] += 1
            if reason is not None:
                reason_counts[cause][reason][day] += 1

    def _day_map(counter: Counter[str]) -> dict[str, int]:
        return {d: counter[d] for d in day_list}

    rows = [
        {
            "key": key,
            "label": label,
            "counts": _day_map(cause_counts[key]),
            "total": sum(cause_counts[key][d] for d in day_list),
        }
        for key, label in CAUSE_ROWS
    ]

    reasons_payload: dict[str, list[dict[str, Any]]] = {}
    for cause_key, _ in (*CAUSE_ROWS, *_STATUS_ROWS):
        items = []
        for reason_key, ctr in sorted(
            reason_counts.get(cause_key, {}).items(),
            key=lambda kv: (-sum(kv[1][d] for d in day_list), kv[0]),
        ):
            entry: dict[str, Any] = {
                "reason": reason_key,
                "counts": _day_map(ctr),
                "total": sum(ctr[d] for d in day_list),
            }
            if cause_key == "review_refused":
                entry["preventable"] = reason_key not in _NON_PREVENTABLE_REVIEW_REASONS
            elif cause_key == "crashed":
                entry["named_cause"] = reason_key not in _UNNAMED_CRASH_REASONS
            items.append(entry)
        reasons_payload[cause_key] = items

    generated_at = (now or datetime.now(UTC)).astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {
        "schema": SCHEMA_VERSION,
        "generated_at": generated_at,
        "start_date": resolved_start.isoformat(),
        "end_date": resolved_end.isoformat(),
        "days": day_list,
        "rows": rows,
        **{key: {"key": key, "label": label, "counts": _day_map(cause_counts[key]),
                 "total": cause_counts[key].total()} for key, label in _STATUS_ROWS},
        "all_ended": {
            "counts": _day_map(all_ended),
            "total": sum(all_ended[d] for d in day_list),
        },
        "work_done_recorded_failed": {
            "counts": _day_map(false_failed),
            "total": sum(false_failed[d] for d in day_list),
        },
        "reasons": reasons_payload,
    }


def format_markdown_table(report: Mapping[str, Any], *, breakdown: bool = False) -> str:
    """Format a ``count_failure_causes`` report as a Markdown table matching #3494."""
    days: list[str] = list(report["days"])
    day_headers = [d[5:] for d in days]
    lines = [
        "| Cause | " + " | ".join(day_headers) + " | Total |",
        "| --- | " + " | ".join("---" for _ in days) + " | --- |",
    ]
    rows = [report[key] for key, _ in _STATUS_ROWS if key in report] + report["rows"]
    for row in rows:
        counts = row["counts"]
        cells = " | ".join(str(counts[d]) for d in days)
        lines.append(f"| {row['label']} | {cells} | {row['total']} |")
    all_ended = report["all_ended"]
    all_cells = " | ".join(str(all_ended["counts"][d]) for d in days)
    lines.append(f"| All ended tasks | {all_cells} | {all_ended['total']} |")

    if breakdown:
        reasons = report.get("reasons", {})
        for row in rows:
            items = reasons.get(row["key"], [])
            if not items:
                continue
            lines.append("")
            lines.append(f"### {row['label']}")
            lines.append("| Reason | " + " | ".join(day_headers) + " | Total |")
            lines.append("| --- | " + " | ".join("---" for _ in days) + " | --- |")
            for item in items:
                rcounts = item["counts"]
                rcells = " | ".join(str(rcounts[d]) for d in days)
                lines.append(f"| {item['reason']} | {rcells} | {item['total']} |")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lu_machinery.tools.failure_causes",
        description=(
            "Count ended tasks by UTC day and recurring failure cause from the task store.\n"
            "Use for daily #3494 tracking and Monitor views; never modifies or archives records."
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help="Number of UTC days ending at --to inclusive when --from is omitted (default: 7, e.g. 4).",
    )
    parser.add_argument(
        "--from",
        dest="start_date",
        default=None,
        help="First UTC calendar date inclusive in YYYY-MM-DD format (default: --days before --to, e.g. 2026-12-21).",
    )
    parser.add_argument(
        "--to",
        dest="end_date",
        default=None,
        help="Last UTC calendar date inclusive in YYYY-MM-DD format (default: today UTC, e.g. 2026-12-24).",
    )
    parser.add_argument(
        "--tasks-dir",
        default=None,
        help="Path to the task store directory (default: lu_machinery.dispatcher.store.tasks_dir()).",
    )
    parser.add_argument(
        "--no-archive",
        action="store_true",
        help="Read only the hot task store directory, skipping archive/ (default: include archive).",
    )
    parser.add_argument(
        "--breakdown",
        action="store_true",
        help="Print per-reason breakdown tables beneath the summary table (default: off; Markdown only).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit the structured JSON report instead of a Markdown table (default: off).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = count_failure_causes(
            days=args.days,
            start_date=args.start_date,
            end_date=args.end_date,
            tasks_root=Path(args.tasks_dir) if args.tasks_dir else None,
            include_archive=not args.no_archive,
        )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_markdown_table(report, breakdown=args.breakdown))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
