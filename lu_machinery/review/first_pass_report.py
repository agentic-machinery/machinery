#!/usr/bin/env python3
"""Read-only first-pass review approval report by task family and risk tier (#1704).

Reads the durable local model-stats ledgers (``rows.jsonl``, ``publications.jsonl``,
``finding-outcomes.jsonl``) without touching GitHub or modifying any store. Groups every
published pull request whose first review of record landed in the last ``--days`` days
(default 30) by its review task family (``review_profile``) and risk tier, plus optional
per-reviewer and write-task-family breakdowns so reviewer routing can be judged on data.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.api import model_stats_rows as msr
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.orchestration.fleet_repos import FleetRepoError
from lu_machinery.orchestration.integration_sweep import REJECTED, model_family
from lu_machinery.review.findings import (
    DISMISSED_OUTCOME_LABELS,
    REAL_OUTCOME_LABELS,
    REFUTED_OUTCOME_LABELS,
    outcome_disposition,
)

REPORT_SCHEMA = "first-pass-report.v1"
LOW_SAMPLE = 10
_RISK_ORDER = ("critical", "high", "medium", "low", "unknown")
Rows = tuple[Sequence[Mapping[str, Any]], Mapping[str, int]]


@dataclass(frozen=True)
class FirstPassInputs:
    """One read of the ledgers, reusable for multiple report windows."""

    read_at: datetime
    rows: Rows
    publications: dict[str, list[dict[str, Any]]]
    publication_counts: Counter[str]
    repo_keys: dict[str, str]
    labels: dict[msr.OutcomeFindingKey, tuple[str, str, datetime]]
    contests: dict[msr.OutcomeFindingKey, datetime]
    outcome_counts: Counter[str]
    resolutions: dict[msr.OutcomeFindingKey, dict[str, Any]]
    resolution_counts: Counter[str]
    outcome_requirements: dict[msr.OutcomeVerdictKey, tuple[str, ...]]
    verdict_labels: dict[msr.OutcomeVerdictKey, tuple[str, datetime]]
    finding_class_entries: tuple[dict[str, Any], ...] = ()


def read_first_pass_inputs(
    batch_state_dir: Path, *, rows: Callable[[], Rows] | None = None,
) -> FirstPassInputs:
    read_at = datetime.now(UTC)
    msr.refresh_readings()
    row_data = rows() if rows is not None else msr.read_rows(batch_state_dir)
    publications, pub_counts = msr.read_publications(batch_state_dir)
    repo_keys = msr.repository_keys(msr.fleet_catalog())
    try:
        labels, contests, outcome_counts = msr.read_finding_outcomes(batch_state_dir)
        resolutions, resolution_counts = msr.read_finding_resolutions(batch_state_dir)
        outcome_requirements, verdict_labels = msr.read_verdict_outcomes(batch_state_dir)
        finding_class_entries, _ = msr.read_finding_class_entries(batch_state_dir)
    except FleetRepoError:
        labels, contests, outcome_counts = {}, {}, Counter({"registry_unreadable": 1})
        resolutions, resolution_counts = {}, Counter({"registry_unreadable": 1})
        outcome_requirements, verdict_labels = {}, {}
        finding_class_entries = []
    return FirstPassInputs(
        read_at, row_data, publications, pub_counts, repo_keys, labels, contests,
        outcome_counts, resolutions, resolution_counts, outcome_requirements, verdict_labels,
        tuple(finding_class_entries),
    )


def _risk_sort_key(risk: str) -> tuple[int, str]:
    return (_RISK_ORDER.index(risk) if risk in _RISK_ORDER else len(_RISK_ORDER), risk)


def _wilson(successes: int, total: int) -> list[float] | None:
    if total <= 0:
        return None
    z = 1.96
    proportion = successes / total
    z2 = z * z
    denom = 1 + z2 / total
    center = (proportion + z2 / (2 * total)) / denom
    margin = z * math.sqrt(proportion * (1 - proportion) / total + z2 / (4 * total * total)) / denom
    return [round(max(0.0, center - margin), 3), round(min(1.0, center + margin), 3)]


def _rate_block(approved: int, total: int) -> dict[str, Any]:
    return {
        "approved": approved,
        "prs": total,
        "rate": round(approved / total, 3) if total else None,
        "ci_95": _wilson(approved, total),
        "low_sample": total < LOW_SAMPLE,
    }


def _split_review_class(review_class: str) -> tuple[str, str]:
    if "/" in review_class:
        family, risk = review_class.split("/", 1)
        return (family or "unknown", risk or "unknown")
    return (review_class or "unknown", "unknown")


def _match_row(
    pub: Mapping[str, Any],
    review_rows_by_task: Mapping[str, Mapping[str, Any]],
    repo_key: str | None,
) -> Mapping[str, Any] | None:
    if repo_key is None:
        return None
    raw = review_rows_by_task.get(str(pub["task_id"]))
    if raw is None:
        return None
    if (
        pub.get("head") == raw.get("pinned_head")
        and (raw.get("repo") or "public") == repo_key
        and raw.get("pr") in (None, pub.get("pr"))
    ):
        return raw
    return None


def _row_started(row: Mapping[str, Any] | None, pub_at: datetime) -> datetime:
    if row is None:
        return pub_at
    return msr.timestamp(row.get("started_at")) or msr.timestamp(row.get("finished_at")) or pub_at


_FINDING_BUCKETS = ("fixed", "dismissed", "refuted", "contested", "unknown")


def _family(model: str, cache: dict[str, str]) -> str:
    """Catalog family of one model. Unknown, empty and uncatalogued models stay ``unknown``."""
    if not model or model == "unknown":
        return "unknown"
    found = cache.get(model)
    if found is None:
        found = model_family(model) or "unknown"
        cache[model] = found
    return found


def _label_bucket(label: object, *, contested: bool) -> str:
    if contested:
        return "contested"
    if label in REAL_OUTCOME_LABELS:
        return "fixed"
    if label in DISMISSED_OUTCOME_LABELS:
        return "dismissed"
    if label in REFUTED_OUTCOME_LABELS:
        return "refuted"
    return "unknown"


def _resolution_bucket(outcome: object) -> str:
    if outcome == "confirmed":
        return "fixed"
    if outcome == "refuted":
        return "refuted"
    return "unknown"


def _note_finding(
    reviewer: str, author_family: str, bucket: str,
    finding_counts: dict[str, Counter[str]], pair_findings: dict[tuple[str, str], Counter[str]],
    family_cache: dict[str, str],
) -> None:
    reviewer = reviewer or "unknown"
    finding_counts[reviewer][bucket] += 1
    pair_findings[(author_family, _family(reviewer, family_cache))][bucket] += 1


def _author_model(
    matched: Mapping[str, Any] | None, repo_key: str | None, pr_num: int,
    write_models: Mapping[tuple[str, int], set[str]],
) -> str:
    author = str(matched.get("author_model") or "") if matched is not None else ""
    if author:
        return author
    key_repo = str(matched.get("repo") or "public") if matched is not None else repo_key
    if key_repo is None:
        return ""
    writers = write_models.get((key_repo, pr_num), ())
    return next(iter(writers)) if len(writers) == 1 else ""


def _tally_blocking_findings(
    entry: Mapping[str, Any],
    key: tuple[Any, ...],
    *,
    run_start: datetime | None,
    has_label: bool,
    has_res: bool,
    until: datetime,
    inputs: FirstPassInputs,
    review_rows: Mapping[str, Mapping[str, Any]],
    write_models: Mapping[tuple[str, int], set[str]],
    family_cache: dict[str, str],
    finding_counts: dict[str, Counter[str]],
    pair_findings: dict[tuple[str, str], Counter[str]],
) -> None:
    """Count one blocking verdict's findings without changing the verdict-level outcome counters.

    A tracked verdict with finding ids counts each finding: a label recorded before ``until`` (contested
    stays contested), else a diff resolution recorded before ``until``, else unknown. A tracked verdict
    with no finding ids counts its verdict label, or one unknown. An untracked verdict counts one unknown
    only when it has neither a loose label nor a resolution: a label that cannot be joined to a finding
    is not guessed.
    """
    repository = entry.get("repository")
    repo_key = inputs.repo_keys.get(repository.lower()) if isinstance(repository, str) and repository.isascii() else None
    matched = _match_row(entry, review_rows, repo_key)
    row_reviewer = str(matched.get("model") or "unknown") if matched is not None else "unknown"
    author_family = _family(_author_model(matched, repo_key, int(entry["pr"]), write_models), family_cache)

    def note(reviewer: str, bucket: str) -> None:
        _note_finding(reviewer, author_family, bucket, finding_counts, pair_findings, family_cache)

    if run_start is None:
        if not has_label and not has_res:
            note(row_reviewer, "unknown")
        return
    tracked_key = (*key[:4], run_start)
    finding_ids = inputs.outcome_requirements[tracked_key]
    if not finding_ids:
        label = inputs.verdict_labels.get(tracked_key)
        bucket = _label_bucket(label[0], contested=False) if label is not None and label[1] < until else "unknown"
        note(row_reviewer, bucket)
        return
    verdict_task, verdict_repo, verdict_pr, verdict_head, _verdict = key
    for finding_id in finding_ids:
        finding_key = (verdict_task, verdict_repo, verdict_pr, finding_id, verdict_head, run_start)
        item = inputs.labels.get(finding_key)
        if item is not None and item[2] < until:
            contested_at = inputs.contests.get(finding_key)
            note(str(item[0] or row_reviewer), _label_bucket(
                item[1], contested=contested_at is not None and contested_at < until))
            continue
        resolution = inputs.resolutions.get(finding_key)
        recorded = resolution["recorded_at"] if resolution is not None else None
        if resolution is not None and recorded is not None and recorded < until:
            note(str(resolution.get("reviewer_model") or row_reviewer), _resolution_bucket(resolution.get("outcome")))
        else:
            note(row_reviewer, "unknown")


def delivered_findings(inputs: FirstPassInputs, merged: Mapping[tuple[str, int], datetime],
                       until: datetime) -> Counter[str]:
    """Published findings on the week's deliveries. A round is a distinct reviewed head.

    Count structured findings including nonblocking ones. Only a run-bound requirement identifies
    an individual finding for precision. A verdict label or a changed file cannot stand in for one.
    """
    rows = {str(r["task_id"]): r for r in inputs.rows[0] if r.get("role") == "review"}
    starts: dict[tuple[str, int | str, int, str], list[datetime]] = defaultdict(list)
    for task, identity, number, head, started in inputs.outcome_requirements:
        starts[task, identity, number, head].append(started)
    by_pr: dict[tuple[str, int], list[tuple[datetime, dict[str, Any]]]] = defaultdict(list)
    for entries in inputs.publications.values():
        for pub in entries:
            repo = inputs.repo_keys.get(pub["repository"].lower())
            if repo is None:
                continue
            pr = (repo, pub["pr"])
            at = msr.timestamp(pub["published_at"])
            if pr in merged and at is not None and at <= merged[pr]:
                by_pr[pr].append((at, pub))

    counts: Counter[str] = Counter()
    identify = msr._identity_per_read()
    for pr in merged:
        ordered = sorted(
            by_pr[pr],
            key=lambda pair: (pair[0], _match_row(pair[1], rows, pr[0]) is None, pair[1]["task_id"], pair[1]["verdict"]),
        )
        seen: set[tuple[str, str]] = set()
        seen_approved: set[str] = set()
        missing = missing_later = not ordered
        later = 0
        for at, pub in ordered:
            task, identity, number, head, verdict = msr.publication_key(pub, identity=identify)
            if (task, head) in seen or (verdict == "APPROVED" and task in seen_approved):
                continue
            seen.add((task, head))
            if verdict == "APPROVED":
                seen_approved.add(task)
            is_later = head != ordered[0][1]["head"]
            row = _match_row(pub, rows, pr[0])
            priorities = ((row or {}).get("review") or {}).get("priorities")
            run = max((s for s in starts[task, identity, number, head]
                       if s.replace(microsecond=0) <= at), default=None)
            ids = (inputs.outcome_requirements[task, identity, number, head, run]
                   if verdict in REJECTED and run is not None else ())
            if priorities is None and not ids:
                missing = True
                missing_later |= is_later
                continue
            total = max(len(ids), sum((priorities or {}).values()))
            counts["findings"] += total
            if is_later:
                later += total
            if run is None:
                continue
            for fid in ids:
                key = (task, identity, number, fid, head, run)
                label = inputs.labels.get(key)
                if label and at <= label[2] < until and inputs.contests.get(key, until) >= until:
                    counts[_label_bucket(label[1], contested=False)] += 1
        counts["prs_without_counts"] += missing
        counts["known_prs"] += bool(later) or not missing_later
        counts["later_prs"] += bool(later)
        counts["later_findings"] += later
    return counts


def _recurring_finding_classes(
    entries: Sequence[Mapping[str, Any]],
    *,
    since: datetime,
    until: datetime,
    min_prs: int,
) -> list[dict[str, Any]]:
    """Aggregate confirmed (``label == 'fixed'``) findings carrying ``finding_class`` across distinct PRs.

    PRs are deduplicated by ``(repo_id, pr)`` so multiple findings on the same PR or across a repository
    rename count once. Excludes non-``fixed`` labels and rows outside ``[since, until)``.
    """
    finding_counts: dict[str, int] = defaultdict(int)
    prs_by_class: dict[str, dict[tuple[int | str, int], str]] = defaultdict(dict)
    for entry in entries:
        if entry.get("label") != "fixed":
            continue
        finding_class = entry.get("finding_class")
        if not finding_class:
            continue
        recorded_at = entry.get("recorded_at")
        if not isinstance(recorded_at, datetime) or recorded_at < since or recorded_at >= until:
            continue
        repo_id = entry["repo_id"]
        pr_num = entry["pr"]
        repo_slug = entry["repository"]
        finding_counts[finding_class] += 1
        pr_key = (repo_id, pr_num)
        if pr_key not in prs_by_class[finding_class]:
            prs_by_class[finding_class][pr_key] = f"{repo_slug}#{pr_num}"
    items: list[dict[str, Any]] = [
        {
            "finding_class": finding_class,
            "distinct_prs": len(pr_map),
            "finding_count": finding_counts[finding_class],
            "prs": sorted(pr_map.values()),
        }
        for finding_class, pr_map in prs_by_class.items()
        if len(pr_map) >= min_prs
    ]
    items.sort(key=lambda item: (-item["distinct_prs"], -item["finding_count"], item["finding_class"]))
    return items


def build_first_pass_report(
    batch_state_dir: Path,
    *,
    days: int = 30,
    min_prs: int = 2,
    now: datetime | None = None,
    inputs: FirstPassInputs | None = None,
) -> dict[str, Any]:
    """Compute first-pass approval by task family and risk tier over the last ``days`` days of published verdicts."""
    if type(days) is not int or days < 1:
        raise ValueError("--days must be a positive integer")
    if type(min_prs) is not int or min_prs < 1:
        raise ValueError("--min-prs must be a positive integer")
    until = (now or datetime.now(UTC)).astimezone(UTC)
    since = until - timedelta(days=days)

    inputs = inputs if inputs is not None else read_first_pass_inputs(batch_state_dir)
    raw_rows, row_counts = inputs.rows
    labels, contests, resolutions = inputs.labels, inputs.contests, inputs.resolutions

    write_families_by_pr: dict[tuple[str, int], set[str]] = defaultdict(set)
    write_models_by_pr: dict[tuple[str, int], set[str]] = defaultdict(set)
    review_rows_by_task: dict[str, Mapping[str, Any]] = {}
    for raw in raw_rows:
        role = raw.get("role")
        if role == "review":
            review_rows_by_task[str(raw["task_id"])] = raw
            continue
        if role != "write":
            continue
        task_class = str(raw.get("class") or "unclassified")
        if task_class == "unclassified":
            continue
        landing = raw.get("landing")
        if isinstance(landing, Mapping) and isinstance(landing.get("pr"), int):
            pr_key = (str(raw.get("repo") or "public"), landing["pr"])
            write_families_by_pr[pr_key].add(task_class)
            model_name = raw.get("model")
            if isinstance(model_name, str) and model_name:
                write_models_by_pr[pr_key].add(model_name)

    # Deduplicate publications by key (keeping earliest published_at when duplicates exist) and build each PR's
    # complete publication history before joining task metadata, so missing/superseded/retired task rows never
    # erase an earlier rejection and promote a later approval to first-pass.
    unique_pubs: dict[tuple[str, str, int, str, str], tuple[datetime, dict[str, Any]]] = {}
    for entries in inputs.publications.values():
        for entry in entries:
            pub_at = msr.timestamp(entry.get("published_at"))
            if pub_at is None or pub_at >= until:
                continue
            pub_key = (
                str(entry["task_id"]),
                str(entry["repository"]).lower(),
                int(entry["pr"]),
                str(entry["head"]),
                str(entry["verdict"]),
            )
            previous = unique_pubs.get(pub_key)
            if previous is None or pub_at < previous[0]:
                unique_pubs[pub_key] = (pub_at, entry)

    unjoined_in_window = 0
    blocked_pubs_in_window: list[tuple[datetime, dict[str, Any]]] = []
    by_pr: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for pub_at, pub in unique_pubs.values():
        repository = str(pub["repository"])
        repo_key = inputs.repo_keys.get(repository.lower()) if repository.isascii() else None
        pr_group_repo = repo_key if repo_key is not None else repository.lower()
        pr_num = int(pub["pr"])
        matched_row = _match_row(pub, review_rows_by_task, repo_key)
        if matched_row is None:
            model = "unknown"
            effort = msr.comparison_effort(pub.get("effort"))
            review_class = "unknown/unknown"
            if since <= pub_at < until:
                unjoined_in_window += 1
        else:
            model = str(matched_row.get("model") or "unknown")
            effort = msr.comparison_effort(matched_row.get("effort"))
            if effort == msr.UNKNOWN_EFFORT:
                effort = msr.comparison_effort(pub.get("effort"))
            review_class = str(matched_row.get("class") or "code/unknown")
        if since <= pub_at < until and pub["verdict"] in REJECTED:
            blocked_pubs_in_window.append((pub_at, pub))
        by_pr[(pr_group_repo, pr_num)].append({
            "published_at": pub_at,
            "started": _row_started(matched_row, pub_at),
            "task_id": str(pub["task_id"]),
            "verdict": str(pub["verdict"]),
            "model": model,
            "effort": effort,
            "class": review_class,
            "author_model": str(matched_row.get("author_model") or "") if matched_row else "",
        })

    # First-pass PR outcomes whose first published review of record falls in [since, until).
    overall_approved = 0
    overall_prs = 0
    unknown_effort_prs = 0
    family_risk_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    family_risk_reviewers: dict[tuple[str, str], dict[str, list[Any]]] = defaultdict(
        lambda: defaultdict(lambda: [0, 0, set(), 0, 0])
    )
    write_family_risk_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    pair_counts: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    family_cache: dict[str, str] = {}

    for (repo, pr_num), reviews in by_pr.items():
        ordered = sorted(
            reviews,
            key=lambda item: (item["published_at"], item["started"], item["task_id"], item["verdict"]),
        )
        first = ordered[0]
        if first["published_at"] < since or first["published_at"] >= until:
            continue
        approved = first["verdict"] == "APPROVED"
        overall_prs += 1
        overall_approved += int(approved)
        if any(item["effort"] == msr.UNKNOWN_EFFORT for item in ordered):
            unknown_effort_prs += 1
        task_family, risk_tier = _split_review_class(first["class"])
        cell = family_risk_totals[(task_family, risk_tier)]
        cell[0] += int(approved)
        cell[1] += 1
        rev_cell = family_risk_reviewers[(task_family, risk_tier)][first["model"]]
        rev_cell[0] += int(approved)
        rev_cell[1] += 1
        rev_cell[2].add(first["effort"])
        extra_rounds = len(ordered) - 1
        rev_cell[3] += int(extra_rounds > 0)
        rev_cell[4] += extra_rounds
        author_model = first["author_model"]
        if not author_model:
            writers = write_models_by_pr.get((repo, pr_num), ())
            author_model = next(iter(writers)) if len(writers) == 1 else ""
        pair = pair_counts[(_family(author_model, family_cache), _family(first["model"], family_cache))]
        pair[0] += int(approved)
        pair[1] += 1
        pair[2] += int(extra_rounds > 0)
        pair[3] += extra_rounds

        write_fams = write_families_by_pr.get((repo, pr_num), set())
        write_family = next(iter(write_fams)) if len(write_fams) == 1 else ("mixed" if write_fams else "unclassified")
        wcell = write_family_risk_totals[(write_family, risk_tier)]
        wcell[0] += int(approved)
        wcell[1] += 1

    # Join through repository identity and the verdict's task, PR, and head. A report snapshot
    # cannot count an outcome that was recorded after the snapshot.
    labelled: dict[tuple[str, int | str, int, str], list[tuple[datetime, datetime]]] = defaultdict(list)
    resolved: dict[tuple[str, int | str, int, str], list[tuple[datetime, datetime]]] = defaultdict(list)
    required: dict[tuple[str, int | str, int, str], list[datetime]] = defaultdict(list)
    verdict_labels = inputs.verdict_labels
    for task, repo_id, pr, head, started in inputs.outcome_requirements:
        required[task, repo_id, pr, head].append(started)
    for (task, repo_id, pr, _, head, started), (_, _, recorded_at) in labels.items():
        if recorded_at < until:
            labelled[task, repo_id, pr, head].append((started, recorded_at))
    for (task, repo_id, pr, _, head, started), resolution in resolutions.items():
        if (recorded_at := resolution["recorded_at"]) < until:
            resolved[task, repo_id, pr, head].append((started, recorded_at))
    verdicts_with_label = 0
    verdicts_with_resolution = 0
    verdicts_without_outcome = 0
    tracked_verdicts = 0
    tracked_without_outcome = 0
    verdict_label_counts: Counter[str] = Counter()
    seen_blocking: set[tuple[str, int | str, int, str, str]] = set()
    finding_counts: dict[str, Counter[str]] = defaultdict(Counter)
    pair_findings: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    identify = msr._identity_per_read()
    for published_at, entry in blocked_pubs_in_window:
        key = msr.publication_key(entry, identity=identify)
        if key in seen_blocking:
            continue
        seen_blocking.add(key)
        # GitHub truncates the publication timestamp to seconds.
        run_start = max((candidate for candidate in required.get(key[:4], ())
                         if candidate.replace(microsecond=0) <= published_at), default=None)
        if run_start is None:
            has_label = any(run.replace(microsecond=0) <= published_at <= recorded
                            for run, recorded in labelled.get(key[:4], ()))
            has_res = any(run.replace(microsecond=0) <= published_at <= recorded
                          for run, recorded in resolved.get(key[:4], ()))
        else:
            tracked_verdicts += 1
            tracked_key = (*key[:4], run_start)
            finding_ids = inputs.outcome_requirements[tracked_key]
            if finding_ids:
                verdict_task, verdict_repo, verdict_pr, verdict_head, _ = key
                found = (labels.get((verdict_task, verdict_repo, verdict_pr, fid, verdict_head, run_start))
                         for fid in finding_ids)
                has_label = all(item is not None and item[2] < until for item in found)
            else:
                label = verdict_labels.get(tracked_key)
                has_label = label is not None and label[1] < until
                if label is not None and has_label:
                    verdict_label_counts[label[0]] += 1
            # A diff changes a file, but cannot supply an author's disposition of its findings.
            has_res = False
            tracked_without_outcome += int(not has_label)
        if has_label:
            verdicts_with_label += 1
        elif has_res:
            verdicts_with_resolution += 1
        else:
            verdicts_without_outcome += 1
        _tally_blocking_findings(
            entry, key, run_start=run_start, has_label=has_label, has_res=has_res, until=until,
            inputs=inputs, review_rows=review_rows_by_task, write_models=write_models_by_pr,
            family_cache=family_cache, finding_counts=finding_counts, pair_findings=pair_findings,
        )

    dispositions: Counter[str] = Counter()
    for finding_key, (_model, raw_label, recorded_at) in labels.items():
        if recorded_at < since or recorded_at >= until:
            continue
        contested_at = contests.get(finding_key)
        dispositions[outcome_disposition(raw_label, contested=contested_at is not None and contested_at < until)] += 1
    for res_key, res in resolutions.items():
        if res_key in labels:
            continue
        recorded_at = res["recorded_at"]
        if recorded_at < since or recorded_at >= until:
            continue
        dispositions[str(res["outcome"])] += 1

    by_family_risk = []
    for (task_family, risk_tier), (approved_n, total_n) in sorted(
        family_risk_totals.items(), key=lambda item: (item[0][0], _risk_sort_key(item[0][1]))
    ):
        reviewers = [
            {
                "reviewer": reviewer,
                "efforts": sorted(efforts),
                "extra_round_prs": extra_prs,
                "extra_rounds": extra_rounds,
                **_rate_block(r_approved, r_total),
            }
            for reviewer, (r_approved, r_total, efforts, extra_prs, extra_rounds) in sorted(
                family_risk_reviewers[(task_family, risk_tier)].items(),
                key=lambda item: (-item[1][1], item[0]),
            )
        ]
        by_family_risk.append({
            "task_family": task_family,
            "risk_tier": risk_tier,
            **_rate_block(approved_n, total_n),
            "by_reviewer": reviewers,
        })

    by_write_family_risk = [
        {
            "write_task_family": write_family,
            "risk_tier": risk_tier,
            **_rate_block(approved_n, total_n),
        }
        for (write_family, risk_tier), (approved_n, total_n) in sorted(
            write_family_risk_totals.items(), key=lambda item: (-item[1][1], item[0][0], _risk_sort_key(item[0][1]))
        )
    ]

    return {
        "schema_version": REPORT_SCHEMA,
        "window": {
            "days": days,
            "since": since.isoformat(),
            "until": until.isoformat(),
            "cohort": "PRs whose first published review of record falls in [since, until)",
        },
        "overall": _rate_block(overall_approved, overall_prs),
        "by_task_family_and_risk": by_family_risk,
        "by_write_family_and_risk": by_write_family_risk,
        "finding_outcomes": {
            "blocking_verdicts": len(seen_blocking),
            "verdicts_with_author_label": verdicts_with_label,
            "verdicts_with_resolution_only": verdicts_with_resolution,
            "verdicts_without_outcome": verdicts_without_outcome,
            "no_outcome_share": verdicts_without_outcome / len(seen_blocking) if seen_blocking else None,
            "capture_required": {
                "blocking_verdicts": tracked_verdicts,
                "verdicts_without_outcome": tracked_without_outcome,
                "no_outcome_share": tracked_without_outcome / tracked_verdicts if tracked_verdicts else None,
                "verdict_labels_by_outcome": dict(sorted(verdict_label_counts.items())),
            },
            "findings_by_disposition": {
                name: dispositions[name] for name in ("confirmed", "refuted", "dismissed", "contested")
            },
        },
        "coverage": {
            "rows": dict(sorted(row_counts.items())),
            "publications": dict(sorted(inputs.publication_counts.items())),
            "finding_outcomes": dict(sorted(inputs.outcome_counts.items())),
            "finding_resolutions": dict(sorted(inputs.resolution_counts.items())),
            "unjoined_publications_in_window": unjoined_in_window,
            "unknown_effort_prs": unknown_effort_prs,
        },
        "reviewer_findings": [
            {"reviewer": name, **{bucket: counts[bucket] for bucket in _FINDING_BUCKETS}}
            for name, counts in sorted(finding_counts.items())
        ],
        "family_pairs": [
            {
                "author_family": author, "reviewer_family": reviewer, "approved": approved, "prs": prs,
                "extra_round_prs": extra_prs, "extra_rounds": extra_rounds,
            }
            for (author, reviewer), (approved, prs, extra_prs, extra_rounds) in sorted(pair_counts.items())
        ],
        "family_pair_findings": [
            {"author_family": author, "reviewer_family": reviewer,
             **{bucket: counts[bucket] for bucket in _FINDING_BUCKETS}}
            for (author, reviewer), counts in sorted(pair_findings.items())
        ],
        "recurring_finding_classes": _recurring_finding_classes(
            inputs.finding_class_entries, since=since, until=until, min_prs=min_prs,
        ),
    }


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:5.1f}%"


def _fmt_ci(ci: list[float] | None) -> str:
    if not ci:
        return "n/a"
    return f"[{ci[0] * 100:4.1f}%, {ci[1] * 100:4.1f}%]"


def format_first_pass_report(
    report: Mapping[str, Any],
    *,
    by_reviewer: bool = False,
    include_write_family: bool = False,
    recurring_classes: bool = False,
    min_prs: int = 2,
) -> str:
    """Render a compact, readable text report."""
    window = report["window"]
    overall = report["overall"]
    outcomes = report["finding_outcomes"]
    coverage = report["coverage"]
    overall_line = (
        f"Overall: {overall['approved']}/{overall['prs']} ({_fmt_pct(overall['rate'])}, "
        f"95% CI {_fmt_ci(overall['ci_95'])})"
    )
    if coverage["unknown_effort_prs"]:
        overall_line += f" | unknown-effort PRs: {coverage['unknown_effort_prs']}"
    if coverage["unjoined_publications_in_window"]:
        overall_line += f" | unjoined publications in window: {coverage['unjoined_publications_in_window']}"
    blocking_line = (
        f"Blocking verdicts in window: {outcomes['blocking_verdicts']} "
        f"(author-labelled: {outcomes['verdicts_with_author_label']}, "
        f"diff-resolved: {outcomes['verdicts_with_resolution_only']}, "
        f"no outcome: {outcomes['verdicts_without_outcome']} "
        f"[{_fmt_pct(outcomes['no_outcome_share'])}])"
    )
    tracked = outcomes["capture_required"]
    tracked_line = (
        f"Blocking verdicts recorded with required outcomes: {tracked['blocking_verdicts']} "
        f"(no outcome: {tracked['verdicts_without_outcome']} [{_fmt_pct(tracked['no_outcome_share'])}])"
    )
    lines = [
        f"First-pass review approval ({window['days']}d: {window['since'][:10]} to {window['until'][:10]} UTC)",
        overall_line,
        blocking_line,
        tracked_line,
        "",
        "By task family (review profile) and risk tier:",
        f"{'Task family':<14} {'Risk tier':<10} {'Approved':>8} {'PRs':>6} {'Rate':>7} {'95% CI':>16}  Note",
        f"{'-' * 14} {'-' * 10} {'-' * 8} {'-' * 6} {'-' * 7} {'-' * 16}  {'-' * 10}",
    ]
    rows = report["by_task_family_and_risk"]
    if not rows:
        lines.append("(no published PRs in window)")
    for row in rows:
        note = "low sample" if row["low_sample"] else ""
        lines.append(
            f"{row['task_family']:<14} {row['risk_tier']:<10} {row['approved']:>8} {row['prs']:>6} "
            f"{_fmt_pct(row['rate']):>7} {_fmt_ci(row['ci_95']):>16}  {note}".rstrip()
        )
        if by_reviewer:
            for rev in row.get("by_reviewer", ()):
                efforts = ",".join(rev["efforts"]) if rev["efforts"] else "unknown"
                rev_note = "low sample" if rev["low_sample"] else ""
                lines.append(
                    f"  -> {rev['reviewer']} [{efforts}]: {rev['approved']}/{rev['prs']} "
                    f"({_fmt_pct(rev['rate']).strip()})" + (f" ({rev_note})" if rev_note else "")
                )
    if include_write_family:
        lines.extend([
            "",
            "By write task family (research_task_family) and risk tier:",
            f"{'Write family':<28} {'Risk tier':<10} {'Approved':>8} {'PRs':>6} {'Rate':>7} {'95% CI':>16}  Note",
            f"{'-' * 28} {'-' * 10} {'-' * 8} {'-' * 6} {'-' * 7} {'-' * 16}  {'-' * 10}",
        ])
        for row in report["by_write_family_and_risk"]:
            note = "low sample" if row["low_sample"] else ""
            lines.append(
                f"{row['write_task_family']:<28} {row['risk_tier']:<10} {row['approved']:>8} {row['prs']:>6} "
                f"{_fmt_pct(row['rate']):>7} {_fmt_ci(row['ci_95']):>16}  {note}".rstrip()
            )
    if recurring_classes:
        lines.extend([
            "",
            f"Recurring confirmed finding classes (>= {min_prs} distinct PRs):",
            f"{'Finding class':<28} {'PRs':>5} {'Findings':>8}  PR list",
            f"{'-' * 28} {'-' * 5} {'-' * 8}  {'-' * 20}",
        ])
        recurring = report.get("recurring_finding_classes", ())
        if not recurring:
            lines.append("(no confirmed finding classes met the threshold in window)")
        for item in recurring:
            prs_text = ", ".join(item["prs"])
            lines.append(
                f"{item['finding_class']:<28} {item['distinct_prs']:>5} {item['finding_count']:>8}  {prs_text}"
            )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.review.first_pass_report",
        description=(
            "Report first-pass review approval by task family and risk tier over the last N days of published "
            "verdicts (#1704).\n"
            "Reads local batch_state/model-stats ledgers read-only and makes no GitHub requests."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.review.first_pass_report\n"
            "  .venv/bin/python -m lu_machinery.review.first_pass_report --days 30 --by-reviewer\n"
            "  .venv/bin/python -m lu_machinery.review.first_pass_report --days 30 --recurring-classes\n"
            "  .venv/bin/python -m lu_machinery.review.first_pass_report --days 30 --json\n\n"
            "Outputs: formatted table (or JSON object with --json) showing overall first-pass approval, "
            "per-(task_family, risk_tier) rates and 95% Wilson intervals, blocking-verdict outcome coverage, "
            "recurring confirmed finding classes, and ledger coverage counts.\n"
            "Exit codes: 0 report written; 1 invalid arguments or unreadable ledger.\n"
            "Related: lu_machinery/review/record_cf_verdict.py, lu_machinery/api/model_stats_rows.py, "
            "docs/runbooks/review-verdicts.md, docs/runbooks/review-to-lint.md"
        ),
    )
    parser.add_argument("--days", type=int, default=30, help="Trailing UTC window in days (default: 30)")
    parser.add_argument(
        "--batch-state-dir",
        type=Path,
        default=None,
        help="Path to batch_state directory (default: configured durable state root)",
    )
    parser.add_argument("--by-reviewer", action="store_true", help="Include per-reviewer breakdown under each cell")
    parser.add_argument(
        "--include-write-family",
        action="store_true",
        help="Also print breakdown by write task research_task_family and risk tier",
    )
    parser.add_argument(
        "--recurring-classes",
        action="store_true",
        help="Print confirmed (label='fixed') finding classes appearing across >= --min-prs distinct PRs",
    )
    parser.add_argument(
        "--min-prs",
        type=int,
        default=2,
        help="Minimum distinct PRs for recurring finding classes (default: 2, must be >= 1)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full JSON report instead of text")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    batch_state_dir = args.batch_state_dir if args.batch_state_dir is not None else tasks_dir().parent
    try:
        report = build_first_pass_report(batch_state_dir, days=args.days, min_prs=args.min_prs)
    except (OSError, ValueError) as exc:
        print(f"first-pass report refused: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(report, sort_keys=True, indent=2))
    else:
        print(
            format_first_pass_report(
                report,
                by_reviewer=args.by_reviewer,
                include_write_family=args.include_write_family,
                recurring_classes=args.recurring_classes,
                min_prs=args.min_prs,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
