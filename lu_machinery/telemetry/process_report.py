"""Daily rolling 7-day process report (#1880, #1938): flow metrics, week over week, and the worst regression.

One command assembles the daily improvement loop's rolling 7-day data pack from records the fleet already keeps, so
the loop reads data, not memory:

- the ``telemetry-event.v2`` log (``lu_machinery.telemetry.query``): lead time from dispatch to merge, review rounds
  per merged PR, PR CI failure rate (with failure causes), merge-queue re-entry and the share of
  delivered tasks with a complete stage split;
- the durable model-stats ledgers: first-pass review approval (``lu_machinery.review.first_pass_report``), worker
  outcomes (``model_stats_rows.read_rows``), and four review-quality measures beside first-pass approval:
  ``later_round_findings``, ``confirmed_real_share``, ``rework_after_merge`` and ``revert_after_merge``;
- each delivering repository's local ``origin/main`` first-parent history (read without fetching), which supplies the
  14-day follow-up repairs and reverts for ``rework_after_merge`` and ``revert_after_merge``.

Every metric is shown for this week (the 7 days ending at ``until``) and last week (the 7 days before), each with its
denominator, how many items in it are known, and its unknown share. ``None`` is unknown, never zero, and an unknown
item never counts as a success. A metric with no recorded source is listed as a gap. The top bottleneck is the flow
metric with the largest adverse relative change between the weeks, among metrics with enough known items in both.

The telemetry log keeps ``EventLogLimits.age_days`` UTC dates including today. Each telemetry week states the
share of its window within that age limit (``retained_share``). If last week starts before the cutoff, the report
compares its remaining span with the same span of this week. The durable ledgers cover both weeks.
Model-stats sources are read only for the trusted caller: they mix private repositories, so a public caller gets
``None`` with the reason ``trusted_scope_only`` for them.
The text for a trusted caller with ledger inputs also includes the reviewer and pool anomaly scan
(``lu_machinery.telemetry.anomaly_report``). A public caller, a host filter, or a caller that did not
supply ledger inputs gets that section withheld, with a reason, and no pool request is made.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.telemetry import emit, query, reader

if TYPE_CHECKING:
    from lu_machinery.review.first_pass_report import FirstPassInputs, Rows

REPORT_SCHEMA = "process-report.v1"
WEEK = timedelta(days=7)
WEEKS = ("this_week", "last_week")
TELEMETRY = "telemetry"
MODEL_STATS = "model_stats"
WORKER_STATUSES = ("done", "no_deliverable", "failed", "timeout", "rate_limited", "cancelled", "crashed")
_MICROSECOND = timedelta(microseconds=1)
_Window = tuple[datetime, datetime]


def _default_floors() -> dict[str, float]:
    return {"rate": 0.05, "seconds": 300.0, "rounds": 1.0}


@dataclass(frozen=True)
class ReportSettings:
    """Bounds of one report. Production uses the defaults; tests and operators pass their own."""

    # Known items each week needs before a metric's change can name the top bottleneck.
    min_samples: int = 5
    # The smallest baseline a relative change divides by, per unit, so a change from a near-zero week is not infinite.
    floors: Mapping[str, float] = field(default_factory=_default_floors)
    # Keep the attempt details readable without capping the failure totals.
    max_unknown_failures: int = 30


DEFAULT_SETTINGS = ReportSettings()


@dataclass(frozen=True)
class _Spec:
    id: str
    title: str
    unit: str  # rate, seconds or rounds
    better: str  # lower or higher
    source: str
    ranked: bool  # a flow metric that can be the bottleneck (data-quality and gap metrics are not)
    definition: str


SPECS = (
    _Spec("lead_time_p50_s", "Lead time, dispatch to merge (p50)", "seconds", "lower", TELEMETRY, True,
          "Per PR merged in the week (pr.landed merged_at): merge time minus the requested_at of the run that "
          "recorded the PR as its delivery (the earliest such run), or, when no run recorded delivery_prs, the "
          "unique workspace-write run that recorded the PR in opened_prs. Earlier failed runs and predecessor tasks "
          "are not included when a delivering run exists. Unknown: no delivering or unique opening run in the "
          "retained log, or one without requested_at."),
    _Spec("review_rounds_per_merged_pr", "Review rounds per merged PR (mean)", "rounds", "lower", TELEMETRY, True,
          "Per PR merged in the week: the highest review_round in its review.round events (the recorder numbers "
          "each distinct reviewed head, so earlier rounds that aged out still count). Unknown: no review event for "
          "the PR in the retained log (an unreviewed PR and an unrecorded one look the same)."),
    _Spec("first_pass_approval_rate", "First-pass review approval", "rate", "higher", MODEL_STATS, True,
          "PRs whose first published review of record falls in the week, approved on that first verdict "
          "(lu_machinery.review.first_pass_report). Detail: by task family and risk tier."),
    _Spec("later_round_findings", "Merged PRs with later-round findings", "rate", "lower", MODEL_STATS, False,
          "PRs merged in the week with findings on a subsequent reviewed head. Unknown when published "
          "reviews or later finding counts are missing. Detail includes the number of findings."),
    _Spec("confirmed_real_share", "Findings confirmed real", "rate", "higher", MODEL_STATS, False,
          "Of findings on the week's merged PRs with uncontested real or refuted labels, the fraction fixed. "
          "Other findings are unknown. PRs missing counts are reported separately."),
    _Spec("rework_after_merge", "PRs repaired within 14 days", "rate", "lower", MODEL_STATS, False,
          "Deliveries whose 14 days end this week named by a later fix in local mainline history, directly "
          "or via a qualified finding. Incomplete history without a hit is unknown."),
    _Spec("revert_after_merge", "PRs reverted within 14 days", "rate", "lower", MODEL_STATS, False,
          "Same 14-day cohort as repairs. A revert names the PR or merge commit. Incomplete history without "
          "a hit is unknown."),
    _Spec("ci_failure_rate", "PR CI failure rate", "rate", "lower", TELEMETRY, True,
          "Exactly bound PR CI attempts (ci.result) in the week that failed, over those that passed or failed. "
          "Unknown: unbound, pending or unreadable attempts. Failure causes use the attempt's staged JUnit and "
          "job evidence: a failing test node, confirmed infrastructure, a named check or unknown. Covers the repositories "
          "whose merge-queue keeper writes ci.result (detail: attempts by repository)."),
    _Spec("merge_queue_reentry_rate", "Merged PRs that re-entered the merge queue", "rate", "lower", TELEMETRY,
          True, "PRs merged in the week (pr.landed) with more than one merge-queue stay: they left the queue and "
          "were enqueued again (an ejection, or a deliberate dequeue such as CI recovery; the timeline records no "
          "removal cause). Unknown: the PR's queue timeline was not recorded. Detail: failed merge-group attempts."),
    _Spec("stage_data_complete_share", "Tasks with complete stage data", "rate", "higher", TELEMETRY, False,
          "Delivered tasks settled in the week whose queue/review/CI/authoring split is complete "
          "(telemetry.query stage-aggregate). Unknown: a stage without evidence, such as a landing without its CI runs "
          "or a review that names no author run. Tasks without a merged PR have no such stages and are not counted."),
    _Spec("worker_done_rate", "Worker outcomes: done", "rate", "higher", MODEL_STATS, True,
          "Write tasks that started and settled in the week (model-stats rows by finished_at) that ended done. "
          "Detail: done, no_deliverable, failed, timeout and the other terminal statuses; never-started tasks are "
          "counted apart. Unknown: a status label outside the terminal set."),
)
GAPS: dict[str, str] = {}
_QUALITY = ("later_round_findings", "confirmed_real_share", "rework_after_merge", "revert_after_merge")
REMOVED_METRICS = {
    "merge_queue_ejections": (
        "covered by merge_queue_reentry_rate (complete pr.landed queue-timeline denominator with "
        "failed_merge_group_attempts in detail); merge_group.result is emitted only on ejection diagnosis"
    ),
}


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _block(value: float | None, denominator: int | None, known: int | None, *,
           detail: Mapping[str, Any] | None = None, retained_share: float | None = None,
           reason: str | None = None) -> dict[str, Any]:
    """One metric for one week. ``unknown_share`` is (denominator - known) / denominator; with no items it is None."""
    unknown = None if denominator is None or known is None else denominator - known
    block: dict[str, Any] = {
        "value": None if value is None else round(value, 4),
        "denominator": denominator,
        "known": known,
        "unknown": unknown,
        "unknown_share": round(unknown / denominator, 4) if denominator and unknown is not None else None,
        "detail": dict(detail or {}),
    }
    if retained_share is not None:
        block["retained_share"] = retained_share
    if reason is not None:
        block["reason"] = reason
    return block


def _withheld(reason: str) -> dict[str, Any]:
    return _block(None, None, None, reason=reason)


def _in(moment: datetime | None, window: tuple[datetime, datetime]) -> bool:
    return moment is not None and window[0] <= moment < window[1]


def _ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _rate(numerator: int, known: int) -> float | None:
    return numerator / known if known else None


# --- telemetry metrics ---------------------------------------------------------------------------------------------


def retained_since(read: query._Read, now: datetime) -> datetime:
    """The start of the oldest UTC day ``read`` holds: the reader keeps ``age_days`` whole days up to its own today
    (the read's ``today`` and limits when it was opened with them)."""
    _repos, limits, today = read._source
    day = (today or now).astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=(limits or emit.DEFAULT_LIMITS).age_days - 1)


def _retained_share(window: tuple[datetime, datetime], kept_from: datetime) -> float:
    start, end = window
    covered = max(timedelta(0), end - max(start, kept_from))
    return round(min(covered, end - start) / (end - start), 4)


def _landings(events: Sequence[Mapping[str, Any]], window: tuple[datetime, datetime]) -> list[Mapping[str, Any]]:
    return [event for event in events
            if event["event_type"] == emit.LANDING_EVENT and _in(_ts(event.get("merged_at")), window)]


def _lead_time(read: query._Read, window: tuple[datetime, datetime], share: float) -> dict[str, Any]:
    # Each delivering run's own requested_at, from the settlement that names the PR: no earlier event is needed, so
    # nothing that aged out of the log can shorten a lead time that still reads as known. When no settlement recorded
    # delivery_prs (for example, a worker that settled while its PR was still open or in the merge queue), fall back
    # to the unique workspace-write opener recorded in opened_prs (matching query._opened_landings).
    starts: dict[tuple[object, int], list[datetime | None]] = {}  # a settlement repo can be absent (null)
    openers: dict[tuple[object, int], list[datetime | None]] = {}
    for event in read.all_events:
        if event["event_type"] == emit.SETTLEMENT_EVENT and event.get("mode") != query._REVIEW_MODE:
            requested_at = _ts(event.get("requested_at"))
            for pr in event.get("delivery_prs") or ():
                starts.setdefault((event.get("repo"), pr), []).append(requested_at)
            if event.get("mode") == "workspace-write":
                for pr in event.get("opened_prs") or ():
                    openers.setdefault((event.get("repo"), pr), []).append(requested_at)
    landed = _landings(read.events, window)
    seconds = []
    for landing in landed:
        key = (landing["repo"], landing["pr"])
        requested = starts.get(key)
        if not requested:
            opened = openers.get(key, [])
            requested = opened if len(opened) == 1 else []
        merged = _ts(landing["merged_at"])
        if requested and None not in requested and merged is not None:
            first = min(moment for moment in requested if moment is not None)
            if merged >= first:
                seconds.append((merged - first).total_seconds())
    return _block(query._percentile(seconds, 50), len(landed), len(seconds),
                  detail={"p95_s": query._percentile(seconds, 95)}, retained_share=share)


def _review_rounds(read: query._Read, window: tuple[datetime, datetime], share: float) -> dict[str, Any]:
    highest: dict[tuple[str, int], int] = {}
    for event in read.all_events:
        if event["event_type"] == emit.REVIEW_EVENT:
            key = (event["repo"], event["pr"])
            highest[key] = max(highest.get(key, 0), event["review_round"])
    landed = _landings(read.events, window)
    rounds = [highest[key] for landing in landed if (key := (landing["repo"], landing["pr"])) in highest]
    return _block(sum(rounds) / len(rounds) if rounds else None, len(landed), len(rounds),
                  detail={"distribution": {str(count): number for count, number in sorted(Counter(rounds).items())}},
                  retained_share=share)


def _failure_kind(read: query._Read, event: Mapping[str, Any], junit: Path) -> tuple[str, str | None]:
    """Prefer a failing test node, then use the attempt's job diagnosis. Explain any remaining gap."""
    try:
        result = query.tests(read, event["repo"], event["run_id"], run_attempt=event["run_attempt"], junit=junit)["result"]
    except (query.NotFound, query.QueryError, KeyError):
        junit_gap = "no matching attempt for JUnit"
    except query.Unavailable:
        junit_gap = "staged JUnit unavailable"
    else:
        if result["evidence"] == "exact_attempt_junit":
            counts = result["test_counts"]
            if counts["failed"] + counts["error"]:
                return "test_node", None
            junit_gap = "staged JUnit has no failing test nodes"
        elif result["evidence"] == "missing_junit":
            junit_gap = "no staged JUnit"
        else:
            junit_gap = "JUnit attempt binding unavailable"
    try:
        repo = query._repo(event["repo"])
        directory = query._attempt_directory(junit, (repo, str(event["run_id"]), str(event["run_attempt"])))
    except (query.QueryError, KeyError):
        return "unknown", "no matching attempt for evidence lookup"
    except query.Unavailable:
        return "unknown", "attempt evidence directory unavailable"
    receipt = query._ci_failure_receipt(directory) if directory is not None else None
    if receipt is not None and receipt["kind"] != "unknown":
        return str(receipt["kind"]), None
    job_gap = "no usable job diagnosis receipt" if receipt is None else "job diagnosis is unknown"
    return "unknown", f"{junit_gap}, {job_gap}"


def _ci_failures(read: query._Read, window: tuple[datetime, datetime], share: float, junit: Path,
                 settings: ReportSettings) -> dict[str, Any]:
    attempts = [event for event in read.ci_attempts.ci_events if _in(_ts(event["ts"]), window)]
    outcomes = [query._outcome(event) for event in attempts]
    failed = [event for event, outcome in zip(attempts, outcomes, strict=True) if outcome == "failed"]
    known = sum(1 for outcome in outcomes if outcome in {"ok", "failed"})
    split = Counter(dict.fromkeys(("test_node", "infrastructure", "unknown"), 0))
    unknown: list[dict[str, str | int | None]] = []
    for event in failed:
        kind, gap = _failure_kind(read, event, junit)
        split[kind] += 1
        if gap is not None and len(unknown) < settings.max_unknown_failures:
            unknown.append({"repo": event["repo"], "run_id": event.get("run_id"),
                            "run_attempt": event.get("run_attempt"), "evidence_gap": gap})
    detail: dict[str, Any] = {
        "failed": len(failed), "passed": known - len(failed), "pending": outcomes.count("pending"),
        "failed_by_kind": dict(split),
        "attempts_by_repo": dict(sorted(Counter(str(event["repo"]) for event in attempts).items())),
    }
    if split["unknown"]:
        detail["unknown_failures"] = unknown
    return _block(_rate(len(failed), known), len(attempts), known, detail=detail, retained_share=share)


def _reentries(events: Sequence[Mapping[str, Any]], window: tuple[datetime, datetime], share: float) -> dict[str, Any]:
    landed = _landings(events, window)
    timelines = [landing["queue_stays"] for landing in landed
                 if landing["timeline_state"] == "recorded" and isinstance(landing.get("queue_stays"), list)]
    reentered = sum(1 for stays in timelines if len(stays) > 1)
    group_failures = sum(1 for event in events if event["event_type"] == emit.MERGE_GROUP_EVENT
                         and _in(_ts(event["ts"]), window) and query._outcome(event) == "failed")
    return _block(_rate(reentered, len(timelines)), len(landed), len(timelines), retained_share=share,
                  detail={"reentered": reentered, "failed_merge_group_attempts": group_failures})


def _stage_complete(read: query._Read, window: tuple[datetime, datetime], share: float) -> dict[str, Any]:
    # stage_aggregate's window is closed at both ends; ending it a microsecond early keeps the weeks disjoint.
    answer = query.stage_aggregate(read, since=window[0].isoformat(), until=(window[1] - _MICROSECOND).isoformat())
    result = answer["result"]
    delivered, complete = result["delivered_tasks"], result["complete_splits"]
    detail = {"classified_tasks": delivered, "complete_splits": complete,
              "legacy_unclassified_runs": result["legacy_unclassified_runs"],
              "slowest_stage_counts": result["slowest_stage_counts"],
              "stage_p50_s": {stage: block["p50_s"] for stage, block in result["stages"].items()}}
    if not result["denominator_complete"]:
        # Runs the reader cannot classify may be delivered tasks: the cohort's size is unknown, never the subset.
        return _block(None, None, None, detail=detail, retained_share=share, reason="denominator_incomplete")
    return _block(_rate(complete, delivered), delivered, complete, retained_share=share, detail=detail)


def _daily_outcomes(read: query._Read, end: datetime) -> list[dict[str, Any]]:
    """Per completed UTC day before ``end`` that the log still holds: false failures and refused starts (#3325).

    A false failure is a write run that settled other than ``done`` (or cancelled) although every PR it opened had
    merged by then. Where only some had, or they merged afterwards or at a time not recorded yet, another task may have
    finished the work: counted apart in ``merged_part_or_later``. A refused start never ran; ``refused_jobs`` counts
    the task ids its callers asked for, so the difference is repeated submissions.

    The log drops a scope's oldest days first, by age or size: ``reader.complete_from``. An earlier day is shown only
    if a run of it is still there, because its last event was written on a later day. ``complete`` is false for such a
    day, for one since which the log lost events, and when an opened PR lacks a merge time: the counts are minimums.
    """
    merged = {(event["repo"], event["pr"]): query._parse_ts(event["merged_at"])
              for event in read.all_events if event["event_type"] == emit.LANDING_EVENT}
    # After the read above: a segment removed in between then hides its day, never empties it.
    whole_from = reader.complete_from(read.batch_state, read.caller.scopes, limits=read._source[1], today=read._source[2])
    midnight = end.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    days: dict[date, dict[str, Any]] = {}
    for back in range(WEEK.days, 0, -1):
        start = midnight - timedelta(days=back)
        days[start.date()] = {
            "day": (day := start.date().isoformat()),
            "complete": whole_from is not None and day >= whole_from and read.nothing_lost_since(start),
            "write_runs": 0, "not_done": 0, "false_failures": 0, "merged_part_or_later": 0, "refused_starts": 0,
            "refused_jobs": set(), "refused_by_reason": Counter()}
    for event in read.events:
        if event["event_type"] != emit.SETTLEMENT_EVENT:
            continue
        settled = query._event_time(event)
        if (row := days.get(settled.date())) is None:
            continue
        if reason := event.get("never_started_reason"):
            row["refused_starts"] += 1
            row["refused_jobs"].add(event.get("requested_task_id") or event["task_id"])
            row["refused_by_reason"][event.get("refusal_reason") or reason] += 1
        elif event.get("mode") == "workspace-write":
            row["write_runs"] += 1
            if event["status"] in {"done", "cancelled"}:
                continue
            row["not_done"] += 1
            opened = set(event.get("opened_prs") or ())
            verified_times = {item["pr"]: query._parse_ts(item["merged_at"]) for item in event.get("delivery_merges") or ()}
            landed = {pr: at for pr in opened
                      if (at := merged.get((event.get("repo"), pr)) or verified_times.get(pr)) is not None}
            verified_without_time = opened.intersection(event.get("delivery_prs") or ()).difference(landed)
            # A landing may have aged out before the settlement. Only a verified delivery still proves a merge.
            if len(landed) < len(opened):
                row["complete"] = False
            if landed and len(landed) == len(opened) and max(landed.values()) <= settled:
                row["false_failures"] += 1
            elif landed or verified_without_time:
                row["merged_part_or_later"] += 1
    return [{**row, "refused_jobs": len(row["refused_jobs"]),
             "refused_by_reason": dict(sorted(row["refused_by_reason"].items()))} for row in days.values()
            if (whole_from is not None and row["day"] >= whole_from) or row["write_runs"] or row["refused_starts"]]


# --- quality beside first-pass approval (#1966) --------------------------------------------------------------------

_Pr = tuple[str, int]
_FOLLOW_UP = 2 * WEEK
_MAX_LINK_BODY_CHARS = 65_536  # not-a-parameter: per-commit body scan cap to keep _links bounded
_MAX_LINK_LINE_CHARS = 4_096  # not-a-parameter: per-line scan cap to keep _links bounded
_PREFIX_LOOKBACK = 64  # not-a-parameter: fixed prefix slice bound for explicit relation prefixes
_FIX_TITLE = re.compile(r"^(?:fix|bugfix|hotfix)\b", re.I)
_REVERT_TITLE = re.compile(r"^revert\b", re.I)
_PARENTHETICAL_REFS = re.compile(r"\(\s*refs?\b[^()]*$", re.I)
_QUOTED_REVERT = re.compile(r'^revert\s+"(.+)"\s*$', re.I)
_REVERT_TITLE_LEAD = re.compile(
    r"^(?:revert(?:\([^)]*\))?!?:\s*(?:revert(?:s|ed)?(?::\s*|\s+))?|revert(?:s|ed)?(?::\s*|\s+))(?:pr\s+)?$",
    re.I,
)
_FIX_TITLE_REVERT = re.compile(
    r"^(?:fix|bugfix|hotfix)(?:\([^)]*\))?!?:\s*revert(?:s|ed)?(?::\s*|\s+)(?:pr\s+)?$",
    re.I,
)
_BODY_LEAD = r"^(?:[-*+]\s+)?(?:this(?:\s+(?:pr|commit|change))?\s+)?"
_REPAIR_LEAD = re.compile(_BODY_LEAD + r"(?:fix(?:es|ed)?|repair(?:s|ed)?|address(?:es|ed)?)(?::\s*|\s+)(?:pr\s+)?$", re.I)
_REVERT_LEAD = re.compile(_BODY_LEAD + r"revert(?:s|ed)?(?::\s*|\s+)(?:pr\s+)?$", re.I)
_REGRESSION = re.compile(
    r"(?:^|[(;:]\s*|"
    + _BODY_LEAD
    + r"(?:fix(?:es|ed)?|repair(?:s|ed)?|address(?:es|ed)?)\s+(?:a\s+|the\s+)?)"
    r"regression\s+(?:from|in|introduced by)\s+(?:pr\s+)?$",
    re.I,
)
_FINDING = re.compile(r"\bfinding\s+([A-Za-z0-9._-]+):([A-Za-z0-9][A-Za-z0-9._:-]{0,63})", re.I)


@dataclass
class _FollowUp:
    observed: set[_Pr] = field(default_factory=set)
    repairs: dict[_Pr, datetime] = field(default_factory=dict)
    reverts: dict[_Pr, datetime] = field(default_factory=dict)


def _merged(read: query._Read, window: _Window) -> dict[_Pr, datetime]:
    return {(event["repo"], event["pr"]): merged
            for event in _landings(read.events, window)
            if (merged := _ts(event.get("merged_at"))) is not None}


def _history(repo: str, since: datetime) -> tuple[frozenset[str], list[tuple[str, datetime, str]]]:
    """One local first-parent walk per delivering repository, newest first. Never fetch."""
    from lu_machinery.common.git_context import sanitized_git_env  # lazy-ok: trusted callers only
    from lu_machinery.common.repo_root import primary_root  # lazy-ok: trusted callers only
    from lu_machinery.orchestration.fleet_repos import resolve_fleet_repo  # lazy-ok: trusted only

    try:
        record, checkout = resolve_fleet_repo(repo, primary_root=primary_root())
        result = subprocess.run(
            ["git", "-C", str(checkout), "log", "--first-parent", "-z", "--format=%H%x00%cI%x00%B",
             f"--since={since.isoformat()}", "refs/remotes/origin/main"],
            env={**sanitized_git_env(strip_config_injection=True), "GIT_OPTIONAL_LOCKS": "0",
                 "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"},
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=5,  # not-a-parameter: per-repo local git log safety bound inside the process-report refresh
            check=True,
        )
        fields = result.stdout.split("\0")
        if fields.pop():
            return frozenset(), []
        parts = iter(fields)
        return (frozenset(s.lower() for s in record.slugs),
                [(sha, datetime.fromisoformat(at).astimezone(UTC), message)
                 for sha, at, message in zip(parts, parts, parts, strict=True)])
    except (OSError, ValueError, subprocess.SubprocessError):
        return frozenset(), []


def _has_body_repair(line: str, end: int) -> bool:
    return bool(
        (end <= _PREFIX_LOOKBACK and _REPAIR_LEAD.match(line, 0, end))
        or _REGRESSION.search(line, max(0, end - _PREFIX_LOOKBACK), end)
    )


def _links(title: str, body: str, slugs: frozenset[str], earlier: Mapping[str, int],
           findings: Mapping[tuple[str, str], int]) -> set[tuple[int, bool]]:
    """Named PRs and whether each was reverted. Body prose and misplaced revert-title numbers are ignored."""
    from lu_machinery.api import model_stats_router as stats  # lazy-ok: shared GitHub reference grammar

    links: set[tuple[int, bool]] = set()
    sha_reverts: set[int] = set()
    body_reverts: set[int] = set()
    quoted_revert: int | None = None
    unquoted_revert_refs: set[int] = set()

    bounded_title = title[:_MAX_LINK_LINE_CHARS].lstrip()
    if bounded_title and not bounded_title.startswith(">"):
        if _REVERT_TITLE.match(bounded_title):
            if quoted := _QUOTED_REVERT.fullmatch(bounded_title.rstrip()):
                if squash := stats._SQUASH_SUBJECT.fullmatch(quoted[1]):
                    quoted_revert = int(squash[2])
            else:
                explicit_title_revert = False
                for ref in stats._PR_REFERENCE.finditer(bounded_title):
                    url_slug, url_pr, named_slug, named_pr = ref.groups()
                    slug = url_slug or named_slug
                    if slug and slug.lower() not in slugs:
                        continue
                    pr_num = int(url_pr or named_pr)
                    end = ref.start()
                    if _PARENTHETICAL_REFS.search(bounded_title, 0, end):
                        continue
                    unquoted_revert_refs.add(pr_num)
                    if end <= _PREFIX_LOOKBACK and _REVERT_TITLE_LEAD.match(bounded_title, 0, end):
                        links.add((pr_num, True))
                        explicit_title_revert = True
                if explicit_title_revert:
                    unquoted_revert_refs.clear()
        else:
            fix_title = bool(_FIX_TITLE.match(bounded_title))
            for ref in stats._PR_REFERENCE.finditer(bounded_title):
                url_slug, url_pr, named_slug, named_pr = ref.groups()
                slug = url_slug or named_slug
                if slug and slug.lower() not in slugs:
                    continue
                end = ref.start()
                reverting = bool(
                    end <= _PREFIX_LOOKBACK
                    and (_FIX_TITLE_REVERT.match(bounded_title, 0, end) if fix_title
                         else _REVERT_LEAD.match(bounded_title, 0, end))
                )
                if reverting or fix_title or _has_body_repair(bounded_title, end):
                    links.add((int(url_pr or named_pr), reverting))
            for finding in _FINDING.finditer(bounded_title):
                target = findings.get((finding[1], finding[2].rstrip(".:")))
                if target is not None and (fix_title or _has_body_repair(bounded_title, finding.start())):
                    links.add((target, False))

    for raw_line in stats._unfenced_lines(body[:_MAX_LINK_BODY_CHARS]):
        line = raw_line[:_MAX_LINK_LINE_CHARS]
        stripped = line.lstrip()
        if not stripped or stripped.startswith(">"):
            continue
        if (revert := stats._REVERT_SHA.fullmatch(line)) and revert[1] in earlier:
            target = earlier[revert[1]]
            sha_reverts.add(target)
            links.add((target, True))
        for ref in stats._PR_REFERENCE.finditer(stripped):
            url_slug, url_pr, named_slug, named_pr = ref.groups()
            slug = url_slug or named_slug
            if slug and slug.lower() not in slugs:
                continue
            end = ref.start()
            reverting = bool(end <= _PREFIX_LOOKBACK and _REVERT_LEAD.match(stripped, 0, end))
            if reverting or _has_body_repair(stripped, end):
                pr_num = int(url_pr or named_pr)
                links.add((pr_num, reverting))
                if reverting:
                    body_reverts.add(pr_num)
        for finding in _FINDING.finditer(stripped):
            target = findings.get((finding[1], finding[2].rstrip(".:")))
            end = finding.start()
            if target is not None and end <= _PREFIX_LOOKBACK and _REPAIR_LEAD.match(stripped, 0, end):
                links.add((target, False))

    if quoted_revert is not None and not sha_reverts:
        links.add((quoted_revert, True))
    elif len(unquoted_revert_refs) == 1 and not sha_reverts and not body_reverts:
        links.add((next(iter(unquoted_revert_refs)), True))
    return links


def _follow_up(merged: Mapping[_Pr, datetime], inputs: FirstPassInputs, end: datetime) -> _FollowUp:
    """Count each named delivery once per kind, even if several commits repair the same finding."""
    from lu_machinery.api import model_stats_router as stats  # lazy-ok: reuse GitHub reference grammar
    from lu_machinery.api import model_stats_rows as msr  # lazy-ok: trusted callers only

    result = _FollowUp()
    deliveries = {(row.get("repo") or "public", landing["merge_sha"]): landing["pr"]
                  for row in inputs.rows[0] if (landing := row.get("landing"))}
    margin = timedelta(days=1)  # not-a-parameter: clock-skew margin before earliest merge for git --since
    for repo in {key[0] for key in merged}:
        slugs, commits = _history(repo, min(merged.values()) - margin)
        if not commits:
            continue
        identities = {msr.repository_identity(slug) for slug in slugs}
        # Requirements precede publication and survive failed posts. A bare F1 is not a PR identity.
        findings: dict[tuple[str, str], int] = {}
        for (task, identity, pr_number, head, start), ids in inputs.outcome_requirements.items():
            when = merged.get((repo, pr_number))
            if identity not in identities or when is None:
                continue
            if any(pub["pr"] == pr_number and pub["head"] == head and pub["repository"].lower() in slugs
                   and pub["verdict"] != "APPROVED" and (at := _ts(pub["published_at"])) is not None
                   and start.replace(microsecond=0) <= at <= when for pub in inputs.publications.get(task, ())):
                for fid in ids:
                    key = (task, fid)
                    findings[key] = pr_number if findings.get(key, pr_number) == pr_number else 0
        earlier: dict[str, int] = {}
        for sha, at, message in reversed(commits):
            if at >= end:
                continue
            title, _, body = message.partition("\n")
            number = deliveries.get((repo, sha))
            if squash := stats._SQUASH_SUBJECT.fullmatch(title):
                title, subject = squash.groups()
                number = number or int(subject)
            elif merge := stats._MERGE_SUBJECT.fullmatch(title):
                title, _, body = body.lstrip("\n").partition("\n")
                number = number or int(merge[1])
            for target, reverting in _links(title, body, slugs, earlier, findings):
                pr = (repo, target)
                if target != number and pr in merged and timedelta(0) <= at - merged[pr] <= _FOLLOW_UP:
                    (result.reverts if reverting else result.repairs).setdefault(pr, at)
            if number is not None:
                earlier[sha] = number
                pr = (repo, number)
                if pr in merged and merged[pr] + _FOLLOW_UP <= commits[0][1]:
                    result.observed.add(pr)
    return result


def _quality(read: query._Read, inputs: FirstPassInputs | None, end: datetime,
             reason: str | None, kept_from: datetime) -> dict[str, dict[str, dict[str, Any]]]:
    """Each week's deliveries, plus the cohort whose full 14 days end in that week."""
    results: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in _QUALITY}
    if reason or inputs is None:
        return {name: {week: _withheld(reason or "ledger_inputs_not_supplied") for week in WEEKS} for name in results}
    from lu_machinery.review.first_pass_report import delivered_findings  # lazy-ok: trusted callers only

    follow = _follow_up(_merged(read, (end - 4 * WEEK, end)), inputs, end)
    for week, stop in zip(WEEKS, (end, end - WEEK), strict=True):
        window = (stop - WEEK, stop)
        recent = _merged(read, window)
        mature_window = (stop - WEEK - _FOLLOW_UP, stop - _FOLLOW_UP)
        mature = _merged(read, mature_window)
        for name, found in (("rework_after_merge", follow.repairs), ("revert_after_merge", follow.reverts)):
            n = sum(1 for pr in mature if pr in found)
            known = len((follow.observed | found.keys()).intersection(mature))
            hits = sum(1 for pr in recent if (when := found.get(pr)) is not None and when < stop)
            results[name][week] = _block(
                _rate(n, known), len(mature), known, retained_share=_retained_share(mature_window, kept_from),
                detail={"numerator": n, "merged_since": _iso(mature_window[0]), "merged_until": _iso(mature_window[1]),
                        "recent": _block(None, len(recent), hits, detail={"numerator": hits})})
        share = _retained_share(window, kept_from)
        if inputs.publication_counts.get("missing"):
            results["later_round_findings"][week] = _block(
                None, len(recent), 0, retained_share=share, reason="model_stats_publications_missing")
            results["confirmed_real_share"][week] = _withheld("model_stats_publications_missing")
            continue
        counts = delivered_findings(inputs, recent, stop)
        results["later_round_findings"][week] = _block(
            _rate(counts["later_prs"], counts["known_prs"]), len(recent), counts["known_prs"], retained_share=share,
            detail={"numerator": counts["later_prs"], "findings": counts["later_findings"]})
        known = counts["fixed"] + counts["refuted"]
        results["confirmed_real_share"][week] = _block(
            _rate(counts["fixed"], known), counts["findings"], known, retained_share=share,
            detail={"numerator": counts["fixed"], "prs_without_counts": counts["prs_without_counts"]})
    return results


# --- model-stats metrics -------------------------------------------------------------------------------------------


def _first_pass(batch_state: Path, inputs: FirstPassInputs, until: datetime) -> dict[str, Any]:
    from lu_machinery.review.first_pass_report import build_first_pass_report  # lazy-ok: trusted callers only

    report = build_first_pass_report(batch_state, days=7, now=until, inputs=inputs)
    if report["coverage"]["publications"].get("missing"):
        return _withheld("model_stats_publications_missing")  # no ledger is unknown, never a week without reviews
    overall = report["overall"]
    cells = [{key: cell[key] for key in ("task_family", "risk_tier", "approved", "prs", "rate", "low_sample")}
             for cell in report["by_task_family_and_risk"]]
    # Every first verdict is known; family or risk can be unknown, and those PRs stay in the overall rate.
    return _block(overall["rate"], overall["prs"], overall["prs"], detail={
        "approved": overall["approved"], "ci_95": overall["ci_95"], "by_task_family_and_risk": cells,
        "unjoined_publications": report["coverage"]["unjoined_publications_in_window"],
    })


def _model_stats_rows(batch_state: Path) -> tuple[list[dict[str, Any]], Mapping[str, int]]:
    from lu_machinery.api.model_stats_rows import read_rows  # lazy-ok: trusted callers only

    try:
        return read_rows(batch_state)
    except OSError as exc:
        raise query.Unavailable("the model-stats rows are unreadable") from exc


def read_model_stats(batch_state: Path, *, rows: Callable[[], Rows] | None = None) -> FirstPassInputs:
    """Refresh the shared private inputs for both weeks and both model-stats metrics."""
    from lu_machinery.review.first_pass_report import read_first_pass_inputs  # lazy-ok: trusted callers only

    try:
        return read_first_pass_inputs(batch_state, rows=rows)
    except OSError as exc:
        raise query.Unavailable("the model-stats ledgers are unreadable") from exc


def _worker_outcomes(rows: Sequence[Mapping[str, Any]], counts: Mapping[str, int],
                     window: tuple[datetime, datetime]) -> dict[str, Any]:
    if counts.get("missing"):
        return _withheld("model_stats_rows_missing")  # no ledger is unknown, never a week without tasks
    from lu_machinery.api.model_stats_rows import NEVER_STARTED  # lazy-ok: trusted callers only

    writes = [row for row in rows if row.get("role") == "write"]
    in_window = [row for row in writes if _in(_ts(row.get("finished_at")), window)]
    statuses = Counter(str(row.get("status")) for row in in_window)
    never_started = statuses.pop(NEVER_STARTED, 0)
    denominator = sum(statuses.values())
    known = sum(statuses[name] for name in WORKER_STATUSES)
    not_lost = sum(
        1 for row in in_window
        if row.get("status") in WORKER_STATUSES and not counts_as_lost_work(row)
    )
    detail = {name: statuses[name] for name in WORKER_STATUSES}
    detail.update(never_started=never_started, unknown_status=denominator - known,
                  malformed_ledger_lines=counts.get("malformed_lines", 0),
                  # A settled write task with no readable finish time belongs to no week: counted here, never dropped.
                  rows_without_finish_time=sum(1 for row in writes if _ts(row.get("finished_at")) is None))
    return _block(_rate(not_lost, known), denominator, known, detail=detail)


# --- comparison and bottleneck -------------------------------------------------------------------------------------


def _change(spec: _Spec, compared: Mapping[str, Mapping[str, Any]] | None, basis: str,
            settings: ReportSettings) -> dict[str, Any]:
    """The change between the compared blocks (the weekly blocks, or matched retained windows): ``values`` and
    ``known`` are what the change and the bottleneck were measured on."""
    if compared is None:
        return {"state": "unknown", "basis": basis, "delta": None, "adverse_score": None, "values": None,
                "known": None, "reason": "no_retained_overlap"}
    values = {week: compared[week]["value"] for week in WEEKS}
    change: dict[str, Any] = {"basis": basis, "values": values, "known": {week: compared[week]["known"] for week in WEEKS}}
    now_value, then_value = values["this_week"], values["last_week"]
    if now_value is None or then_value is None:
        return {"state": "unknown", **change, "delta": None, "adverse_score": None, "reason": "value_unknown_in_a_week"}
    delta = now_value - then_value
    adverse = delta if spec.better == "lower" else -delta
    score = adverse / max(abs(then_value), settings.floors[spec.unit])
    state = "worse" if adverse > 0 else "better" if adverse < 0 else "same"
    return {"state": state, **change, "delta": round(delta, 4), "adverse_score": round(score, 4)}


def _bottleneck(metrics: Sequence[Mapping[str, Any]], settings: ReportSettings, *, log_complete: bool) -> dict[str, Any]:
    candidates, low, incomplete = [], [], []
    for metric in metrics:
        change = metric["change"]
        if not metric["ranked"] or change["state"] != "worse":
            continue
        if metric["source"] == TELEMETRY and not log_complete:
            incomplete.append(metric["id"])  # dropped events can fall in either week: no fair comparison
        elif min(count or 0 for count in change["known"].values()) < settings.min_samples:
            low.append(metric["id"])
        else:
            candidates.append(metric)
    if not candidates:
        reason = ("too_few_known_items" if low else "event_log_incomplete" if incomplete
                  else "no_ranked_metric_worsened")
        return {"metric": None, "reason": reason, "worsened_below_min_samples": low,
                "worsened_with_incomplete_log": incomplete}
    top = max(candidates, key=lambda metric: metric["change"]["adverse_score"])
    change = top["change"]
    return {"metric": top["id"], "title": top["title"], "this_week": change["values"]["this_week"],
            "last_week": change["values"]["last_week"], "adverse_score": change["adverse_score"],
            "basis": change["basis"], "reason": None}


# --- assembly ------------------------------------------------------------------------------------------------------


def _anomaly(read: query._Read, trusted: bool, inputs: FirstPassInputs | None, end: datetime,
             withheld_reason: str, pool_pace: Callable[[], Mapping[str, Any]] | None) -> dict[str, Any]:
    """The anomaly section. Pool pace is read only when this caller already loaded the ledgers and asked for it."""
    from lu_machinery.telemetry.anomaly_report import build_anomaly, withheld  # lazy-ok: trusted callers only

    if not trusted or inputs is None:
        return withheld(withheld_reason if not trusted else "ledger_inputs_not_supplied")
    pace = None
    if pool_pace is not None:
        try:
            loaded = pool_pace()
        except Exception:
            loaded = {"available": False, "reason": "source_unavailable"}
        pace = loaded if isinstance(loaded, Mapping) else {"available": False, "reason": "source_unavailable"}
    from lu_machinery.review.first_pass_report import build_first_pass_report  # lazy-ok: trusted callers only

    scanned = build_first_pass_report(read.batch_state, days=7, now=end, inputs=inputs)
    return build_anomaly(scanned, pace if pool_pace is not None else None)


def _coordinator_shifts(
    read: query._Read,
    trusted: bool,
    inputs: FirstPassInputs | None,
    end: datetime,
    report_day: date,
    withheld_reason: str,
    *,
    log_missing: bool,
    tasks_dir: Path | None,
    expected_streams: Sequence[Any] | None,
    coordinator_reports: Callable[..., Any] | None,
    owner_corrections: Callable[..., Any] | None,
) -> dict[str, Any]:
    """Daily coordinator shift token and output report (#2954). Public and server-filtered callers get withheld."""
    from lu_machinery.telemetry.coordinator_shift_report import (  # lazy-ok: trusted callers only
        build_coordinator_shifts,
        withheld,
    )

    if not trusted:
        return withheld(withheld_reason, report_day=report_day)
    repos = read._source[0]
    return build_coordinator_shifts(
        read.batch_state,
        until=end,
        report_day=report_day,
        tasks_dir=tasks_dir,
        repos=repos,
        telemetry_events=None if log_missing else read.all_events,
        publications=inputs.publications if inputs is not None else None,
        expected_streams=expected_streams,
        coordinator_reports=coordinator_reports,
        owner_corrections=owner_corrections,
    )


def _coordinator_day(value: date | str | None, end: datetime) -> date:
    from lu_machinery.telemetry.coordinator_shift_report import resolve_report_day  # lazy-ok: light validation

    try:
        return resolve_report_day(end, value)
    except ValueError as exc:
        raise query.QueryError(str(exc)) from exc


def _until(value: str | None, now: datetime) -> datetime:
    if value is None:
        return now
    until = query._caller_time(value, "until")
    if not now - WEEK <= until <= now:
        raise query.QueryError("until must be within the last 7 days (last week must stay in the event log window)")
    return until


def build(read: query._Read, *, until: str | None = None, junit: Path | None = None,
          rows: Callable[[], Rows] | None = None,
          first_pass: Callable[[datetime], dict[str, Any]] | None = None,
          model_stats: Callable[[], FirstPassInputs] | None = None,
          pool_pace: Callable[[], Mapping[str, Any]] | None = None,
          coordinator_day: date | str | None = None,
          coordinator_tasks_dir: Path | None = None,
          coordinator_expected_streams: Sequence[Any] | None = None,
          coordinator_reports: Callable[..., Any] | None = None,
          coordinator_owner_corrections: Callable[..., Any] | None = None,
          settings: ReportSettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """The weekly report for ``read``'s caller. A trusted caller may supply precomputed model-stats inputs."""
    now = query._now()
    end = _until(until, now)
    resolved_coordinator_day = _coordinator_day(coordinator_day, end)
    windows = {"this_week": (end - WEEK, end), "last_week": (end - 2 * WEEK, end - WEEK)}
    kept_from = retained_since(read, now)
    shares = {week: _retained_share(window, kept_from) for week, window in windows.items()}
    # Equal spans the log holds in full: last week's retained part, and the same part of this week.
    matched_from = max(windows["last_week"][0], kept_from)
    matched = ({"this_week": (matched_from + WEEK, end), "last_week": (matched_from, end - WEEK)}
               if matched_from < end - WEEK else None)
    trusted = read.caller is query.TRUSTED_CALLER and read.host_id is None
    withheld_reason = "trusted_scope_only" if read.caller is query.PUBLIC_CALLER else "server_scope_unavailable"
    log_missing = not any(emit.events_root(read.batch_state).joinpath(scope).is_dir() for scope in read.caller.scopes)
    junit_dir = junit if junit is not None else query.junit_root(read.batch_state)
    read_rows = rows or (lambda: _model_stats_rows(read.batch_state))
    inputs = None
    if trusted and first_pass is None:
        inputs = model_stats() if model_stats is not None else read_model_stats(read.batch_state, rows=read_rows)
        row_list, row_counts = inputs.rows
        first_pass = partial(_first_pass, read.batch_state, inputs)
    else:
        row_list, row_counts = read_rows() if trusted else ((), {})
    builders: dict[str, Callable[[_Window, float], dict[str, Any]]] = {
        "lead_time_p50_s": lambda window, share: _lead_time(read, window, share),
        "review_rounds_per_merged_pr": lambda window, share: _review_rounds(read, window, share),
        "first_pass_approval_rate": lambda window, _share: (first_pass(window[1]) if trusted and first_pass is not None
                                                            else _withheld(withheld_reason)),
        "ci_failure_rate": lambda window, share: _ci_failures(read, window, share, junit_dir, settings),
        "merge_queue_reentry_rate": lambda window, share: _reentries(read.events, window, share),
        "stage_data_complete_share": lambda window, share: _stage_complete(read, window, share),
        "worker_done_rate": lambda window, _share: (_worker_outcomes(row_list, row_counts, window) if trusted
                                                    else _withheld(withheld_reason)),
    }
    quality = _quality(read, inputs, end, withheld_reason if not trusted else
                       ("telemetry_log_missing" if log_missing else None), kept_from)
    metrics = []
    for spec in SPECS:
        if spec.id in quality:
            blocks = quality[spec.id]
            change = _change(spec, blocks, "full_weeks", settings)
            if any(block.get("retained_share", 1) < 1 for block in blocks.values()):
                change = _change(spec, None, "full_weeks", settings)
                change["reason"] = "incomplete_delivery_window"
        elif spec.source == TELEMETRY and log_missing:
            reason = "telemetry_log_missing"  # no log is unknown, never an empty week
            blocks = {week: _withheld(reason) for week in WEEKS}
            change = _change(spec, blocks, "full_weeks", settings)
        else:
            blocks = {week: builders[spec.id](windows[week], shares[week]) for week in WEEKS}
            if spec.source != TELEMETRY or all(shares[week] == 1.0 for week in WEEKS):
                change = _change(spec, blocks, "full_weeks", settings)
            else:
                compared = (None if matched is None
                            else {week: builders[spec.id](matched[week], 1.0) for week in WEEKS})
                change = _change(spec, compared, "matched_retained_window", settings)
        metrics.append({"id": spec.id, "title": spec.title, "unit": spec.unit, "better": spec.better,
                        "source": spec.source, "ranked": spec.ranked, "definition": spec.definition,
                        **blocks, "change": change})
    report_window = (windows["last_week"][0], end)
    report_events = read.in_window(report_window)
    result: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "weeks": {week: {"since": _iso(start), "until": _iso(stop), "retained_share": shares[week]}
                  for week, (start, stop) in windows.items()},
        "event_log_retained_since": _iso(kept_from),
        "matched_window": None if matched is None else {
            week: {"since": _iso(start), "until": _iso(stop)} for week, (start, stop) in matched.items()},
        "min_samples": settings.min_samples,
        "bottleneck": None,
        "gaps": dict(GAPS),
        "removed_metrics": dict(REMOVED_METRICS),
        "metrics": metrics,
        "events_by_host": query.event_counts_by_host(report_events),
        "daily_outcomes": _daily_outcomes(read, end) if trusted and not log_missing else None,
        "anomaly": _anomaly(read, trusted, inputs, end, withheld_reason, pool_pace),
        "coordinator_shifts": _coordinator_shifts(
            read,
            trusted,
            inputs,
            end,
            resolved_coordinator_day,
            withheld_reason,
            log_missing=log_missing,
            tasks_dir=coordinator_tasks_dir,
            expected_streams=coordinator_expected_streams,
            coordinator_reports=coordinator_reports,
            owner_corrections=coordinator_owner_corrections,
        ),
    }
    document = read.envelope("process-report", result, window=report_window, considered=len(report_events),
                             dataset_events=report_events)
    if inputs is not None:
        document["freshness"]["model_stats_read_at"] = _iso(inputs.read_at)
    result["bottleneck"] = _bottleneck(metrics, settings, log_complete=document["denominators"]["log_complete"])
    return document


# --- output --------------------------------------------------------------------------------------------------------


def _shown(value: float | None, unit: str) -> str:
    if value is None:
        return "unknown"
    if unit == "rate":
        return f"{value * 100:.1f}%"
    if unit == "seconds":
        return f"{value / 3600:.2f} h"
    return f"{value:.2f}"


def _counts(block: Mapping[str, Any]) -> str:
    if block["denominator"] is None:
        reason = block.get("reason") or "unknown"
        unclassified = block["detail"].get("legacy_unclassified_runs")
        return reason if unclassified is None else f"{reason}: {unclassified} unclassified runs"
    share = "n/a" if block["unknown_share"] is None else f"{block['unknown_share'] * 100:.0f}%"
    coverage = "" if block.get("retained_share") in (None, 1.0) else f", log holds {block['retained_share'] * 100:.0f}%"
    detail = block["detail"]
    if "numerator" in detail:
        coverage += f", count={detail['numerator']}"
        for key in ("findings", "prs_without_counts"):
            if key in detail:
                coverage += f", {key}={detail[key]}"
        if recent := detail.get("recent"):
            coverage += (f", recent merges so far {recent['detail']['numerator']}/{recent['denominator']}"
                         f" ({recent['unknown']} unknown)")
    return f"n={block['denominator']} known={block['known']} unknown={share}{coverage}"


def render_text(document: Mapping[str, Any]) -> str:
    """A plain rolling 7-day report for the daily improvement loop: one line per metric, then the details it needs."""
    report = document["result"]
    weeks = report["weeks"]
    bottleneck = report["bottleneck"]
    lines = [
        f"Weekly process report: this week {weeks['this_week']['since']} to {weeks['this_week']['until']}, "
        + f"last week from {weeks['last_week']['since']} (scope: {document['caller_scope']}).",
        f"Event log holds data from {report['event_log_retained_since']}; log complete: "
        + f"{document['denominators']['log_complete']}.",
    ]
    if document.get("host_id") is not None:
        lines.append(f"Server filter: {document['host_id']}.")
    server_counts = ", ".join(f"{host_id}: {count}" for host_id, count in report["events_by_host"].items())
    lines.append(f"Events by server: {server_counts or 'none in window'}.")
    if bottleneck["metric"] is None:
        lines.append(f"Top bottleneck: none ({bottleneck['reason']}).")
    else:
        unit = next(metric["unit"] for metric in report["metrics"] if metric["id"] == bottleneck["metric"])
        lines.append(f"Top bottleneck: {bottleneck['title']}: {_shown(bottleneck['last_week'], unit)} -> "
                     f"{_shown(bottleneck['this_week'], unit)} (adverse change {bottleneck['adverse_score']:+.2f}"
                     f"{', on matched retained windows' if bottleneck['basis'] != 'full_weeks' else ''}).")
    lines.append("")
    for metric in report["metrics"]:
        this, last, change = metric["this_week"], metric["last_week"], metric["change"]
        moved = change["state"] if change["delta"] is None else f"{change['state']} ({change['adverse_score']:+.2f})"
        if change["basis"] != "full_weeks" and change["values"] is not None:
            moved += (f" on matched retained windows: {_shown(change['values']['last_week'], metric['unit'])} -> "
                      f"{_shown(change['values']['this_week'], metric['unit'])}")
        lines.append(f"- {metric['title']}: {_shown(this['value'], metric['unit'])} this week "
                     f"[{_counts(this)}]; {_shown(last['value'], metric['unit'])} last week [{_counts(last)}]; "
                     f"{moved}.")
    details = {metric["id"]: metric for metric in report["metrics"]}
    ci = details["ci_failure_rate"]["this_week"]["detail"]
    if ci:
        lines += ["", f"PR CI failures this week by kind: {ci['failed_by_kind']}."]
        if "unknown_failures" in ci:
            unknown = ci["unknown_failures"]
            lines.append(f"Unknown PR CI failures this week (showing {len(unknown)} of {ci['failed_by_kind']['unknown']}):")
            lines.extend(f"  {row['repo']} run {row['run_id']} attempt {row['run_attempt']}: {row['evidence_gap']}"
                         for row in unknown)
    workers = details["worker_done_rate"]["this_week"]["detail"]
    if workers:
        lines.append(f"Worker outcomes this week: {workers}.")
    first_pass = details["first_pass_approval_rate"]["this_week"]["detail"]
    if first_pass:
        lines.append("First-pass approval this week by task family and risk tier:")
        lines += [f"  {cell['task_family']}/{cell['risk_tier']}: {cell['approved']}/{cell['prs']}"
                  + (" (low sample)" if cell["low_sample"] else "") for cell in first_pass["by_task_family_and_risk"]]
    stages = details["stage_data_complete_share"]["this_week"]["detail"]
    if stages:
        lines.append(f"Stage data this week: {stages['complete_splits']} of {stages['classified_tasks']} classified "
                     f"delivered tasks complete, {stages['legacy_unclassified_runs']} runs unclassified; p50 seconds "
                     f"(complete splits only): {stages['stage_p50_s']}.")
    daily = report["daily_outcomes"]
    lines.append("False failures and refused starts per UTC day"
                 + (": unknown (no telemetry log, or not a trusted caller)." if daily is None else ":"))
    for row in daily or ():
        lines.append(f"  {row['day']}: {row['false_failures']} false failures of {row['not_done']} not done "
                     f"({row['write_runs']} write runs; {row['merged_part_or_later']} more merged in part or later); "
                     f"{row['refused_starts']} refused starts of {row['refused_jobs']} jobs {row['refused_by_reason']}"
                     + ("" if row["complete"] else " (at least: incomplete event data)"))
    lines.append("Gaps (no denominator or no recorded source): "
                 + (", ".join(f"{name} ({reason})" for name, reason in report["gaps"].items()) or "none") + ".")
    removed = report.get("removed_metrics")
    if isinstance(removed, Mapping) and removed:
        lines.append("Removed metrics: "
                     + "; ".join(f"{name} ({reason})" for name, reason in removed.items()) + ".")
    anomaly = report.get("anomaly")
    if isinstance(anomaly, Mapping):
        from lu_machinery.telemetry.anomaly_report import render_anomaly  # lazy-ok: text only

        lines.extend(render_anomaly(anomaly))
    coordinator_shifts = report.get("coordinator_shifts")
    if isinstance(coordinator_shifts, Mapping):
        from lu_machinery.telemetry.coordinator_shift_report import render_coordinator_shifts  # lazy-ok: text only

        lines.extend(render_coordinator_shifts(coordinator_shifts))
    return "\n".join(lines)


def render_prometheus(document: Mapping[str, Any]) -> str:
    """Prometheus text 0.0.4 gauges for a host textfile collector. An unknown value is omitted, never written as 0."""
    report = document["result"]
    families = {
        "lu_process_metric_value": "Weekly process report value per metric and week (unknown values are omitted).",
        "lu_process_metric_denominator": "Items the weekly metric covers.",
        "lu_process_metric_unknown_share": "Share of the weekly metric's items whose value is unknown.",
    }
    keys = {"lu_process_metric_value": "value", "lu_process_metric_denominator": "denominator",
            "lu_process_metric_unknown_share": "unknown_share"}
    lines: list[str] = []
    for name, help_text in families.items():
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
        for metric in report["metrics"]:
            for week in WEEKS:
                value = metric[week][keys[name]]
                if value is not None:
                    lines.append(f'{name}{{metric="{metric["id"]}",week="{week}"}} {value}')
    lines += ["# HELP lu_process_bottleneck The weekly report's top bottleneck metric (1 for the named metric).",
              "# TYPE lu_process_bottleneck gauge"]
    if report["bottleneck"]["metric"] is not None:
        lines.append(f'lu_process_bottleneck{{metric="{report["bottleneck"]["metric"]}"}} 1')
    until = datetime.fromisoformat(report["weeks"]["this_week"]["until"])
    lines += ["# HELP lu_process_report_until_seconds End of the report's this-week window (Unix seconds).",
              "# TYPE lu_process_report_until_seconds gauge", f"lu_process_report_until_seconds {until.timestamp():.0f}"]
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=".venv/bin/python -m lu_machinery.telemetry.process_report",
        description="Rolling 7-day process report for the daily improvement loop (#1880, #1938): flow metrics this "
                    "week against last week, each with its denominator and unknown share, the top bottleneck, and, "
                    "for a trusted all-server run, the reviewer and pool anomaly scan.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.telemetry.process_report --scope all\n"
            "  .venv/bin/python -m lu_machinery.telemetry.process_report --scope all --json\n"
            "  .venv/bin/python -m lu_machinery.telemetry.process_report --scope all --prom-out <textfile dir>/process.prom\n"
            "Scope: 'public' (default) reads confirmed-public telemetry only and withholds the model-stats metrics; "
            "'all' needs read access to the state root. Never paste private results into a public repository.\n"
            "Outputs: the plain report (or the JSON document with --json) on stdout; --prom-out also writes "
            "Prometheus gauges atomically.\n"
            "Exit codes: 0 report written; 2 malformed arguments; 4 telemetry or a ledger unreadable, or --prom-out "
            "not written.\n"
            "Related: docs/runbooks/agent-telemetry.md; Monitor GET /api/telemetry/v1/process-report and /telemetry."
        ),
    )
    parser.add_argument("--scope", choices=("public", "all"), default="public",
                        help="Scopes to read (default public); 'all' needs read access to the state root")
    parser.add_argument("--batch-state", type=Path, default=None,
                        help="Batch state directory (default: the configured task store's parent)")
    parser.add_argument("--host-id", help="Filter by opaque server ID or 'unknown' (default: all servers)")
    parser.add_argument("--until", default=None,
                        help="End of this week's window, ISO 8601 with offset, within the last 7 days (default now)")
    parser.add_argument("--coordinator-day", default=None,
                        help="UTC reporting day (YYYY-MM-DD) for coordinator shift token and output metrics "
                             "(default: latest completed UTC day before --until)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print the JSON document instead of text")
    parser.add_argument("--prom-out", type=Path, default=None, help="Also write all-server Prometheus gauges to this file")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.host_id is not None and args.prom_out is not None:
        parser.error("--prom-out requires a report for all servers")
    batch_state = args.batch_state or query._default_batch_state()
    try:
        read = query.open_read(batch_state, query.TRUSTED_CALLER if args.scope == "all" else query.PUBLIC_CALLER,
                               host_id=args.host_id)
        pool_pace = None
        if args.scope == "all" and args.host_id is None:
            from lu_machinery.telemetry.anomaly_report import read_pool_pace  # lazy-ok: production delivery only

            pool_pace = read_pool_pace
        document = build(read, until=args.until, pool_pace=pool_pace, coordinator_day=args.coordinator_day)
        if args.prom_out is not None:
            from lu_machinery.cli_health.check import write_atomic_text  # lazy-ok: only --prom-out writes

            write_atomic_text(args.prom_out, render_prometheus(document), mode=0o644)
    except query.QueryError as exc:
        print(json.dumps({"detail": "invalid_query", "reason": str(exc)}))
        return 2
    except query.Unavailable as exc:
        print(json.dumps({"detail": "report_unavailable", "reason": str(exc)}))
        return 4
    except OSError as exc:
        print(json.dumps({"detail": "prom_out_unwritable", "reason": type(exc).__name__}))
        return 4
    if args.as_json:
        print(json.dumps(document, indent=2, sort_keys=True))
        return 0
    if args.scope == "all" and args.host_id is None:
        from lu_machinery.ops import health_round  # lazy-ok: production delivery only
        from lu_machinery.tools.failure_causes import review_safety_line  # lazy-ok: trusted text only

        print(health_round.section() + "\n")
        end = datetime.fromisoformat(document["result"]["weeks"]["this_week"]["until"])
        try:
            line = review_safety_line(batch_state / "tasks", until=end)
        except (OSError, ValueError):
            line = "Review safety filter counts unavailable because task records could not be read."
        if line:
            print(line)
    print(render_text(document))
    return 0


if __name__ == "__main__":
    sys.exit(main())
