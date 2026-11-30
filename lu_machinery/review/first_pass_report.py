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
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.api import model_stats_rows as msr
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.orchestration.fleet_repos import FleetRepoError
from lu_machinery.review.findings import outcome_disposition

REPORT_SCHEMA = "first-pass-report.v1"
LOW_SAMPLE = 10
_RISK_ORDER = ("critical", "high", "medium", "low", "unknown")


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


def _match_publication(
    row: Mapping[str, Any],
    publications: Mapping[str, list[dict[str, Any]]],
    repo_keys: Mapping[str, str],
) -> dict[str, Any] | None:
    if row.get("role") != "review":
        return None
    row_repo = row.get("repo") or "public"
    for entry in publications.get(str(row["task_id"]), ()):
        repository = entry.get("repository")
        if (
            entry.get("head") == row.get("pinned_head")
            and isinstance(repository, str)
            and repository.isascii()
            and repo_keys.get(repository.lower()) == row_repo
            and row.get("pr") in (None, entry.get("pr"))
        ):
            return entry
    return None


def _row_moment(row: Mapping[str, Any], pub: Mapping[str, Any]) -> datetime | None:
    return (
        msr.timestamp(row.get("finished_at"))
        or msr.timestamp(row.get("started_at"))
        or msr.timestamp(pub.get("published_at"))
    )


def _row_started(row: Mapping[str, Any], pub: Mapping[str, Any]) -> datetime:
    return (
        msr.timestamp(row.get("started_at"))
        or msr.timestamp(row.get("finished_at"))
        or msr.timestamp(pub.get("published_at"))
        or datetime.max.replace(tzinfo=UTC)
    )


def build_first_pass_report(
    batch_state_dir: Path,
    *,
    days: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute first-pass approval by task family and risk tier over the last ``days`` days of published verdicts."""
    if type(days) is not int or days < 1:
        raise ValueError("--days must be a positive integer")
    msr.refresh_readings()
    until = (now or datetime.now(UTC)).astimezone(UTC)
    since = until - timedelta(days=days)

    raw_rows, row_counts = msr.read_rows(batch_state_dir)
    publications, pub_counts = msr.read_publications(batch_state_dir)
    catalog = msr.fleet_catalog()
    repo_keys = msr.repository_keys(catalog)
    try:
        labels, contests, outcome_counts = msr.read_finding_outcomes(batch_state_dir)
        resolutions, resolution_counts = msr.read_finding_resolutions(batch_state_dir)
    except FleetRepoError:
        labels, contests, outcome_counts = {}, {}, Counter({"registry_unreadable": 1})
        resolutions, resolution_counts = {}, Counter({"registry_unreadable": 1})

    write_families_by_pr: dict[tuple[str, int], set[str]] = defaultdict(set)
    for raw in raw_rows:
        if raw.get("role") != "write":
            continue
        task_class = str(raw.get("class") or "unclassified")
        if task_class == "unclassified":
            continue
        landing = raw.get("landing")
        if isinstance(landing, Mapping) and isinstance(landing.get("pr"), int):
            write_families_by_pr[(str(raw.get("repo") or "public"), landing["pr"])].add(task_class)

    joined_pub_ids: set[tuple[str, str, int, str, str]] = set()
    by_pr: dict[tuple[str, int], dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for raw in raw_rows:
        pub = _match_publication(raw, publications, repo_keys)
        if pub is None:
            continue
        moment = _row_moment(raw, pub)
        if moment is None or moment >= until:
            continue
        model = str(raw.get("model") or "unknown")
        if msr.retired_subscription_model(model):
            continue
        effort = msr.comparison_effort(raw.get("effort"))
        if effort == msr.UNKNOWN_EFFORT:
            effort = msr.comparison_effort(pub.get("effort"))
        repo = str(raw.get("repo") or "public")
        pr_num = int(pub["pr"])
        head = str(raw.get("pinned_head") or raw["task_id"])
        joined_pub_ids.add((str(pub["task_id"]), str(pub["repository"]).lower(), pr_num, str(pub["head"]), str(pub["verdict"])))
        by_pr[(repo, pr_num)][head].append({
            "started": _row_started(raw, pub),
            "moment": moment,
            "task_id": str(raw["task_id"]),
            "verdict": str(pub["verdict"]),
            "model": model,
            "effort": effort,
            "class": str(raw.get("class") or "code/unknown"),
        })

    unjoined_in_window = 0
    cr_pubs_in_window: list[dict[str, Any]] = []
    for entries in publications.values():
        for entry in entries:
            pub_at = msr.timestamp(entry.get("published_at"))
            if pub_at is None or pub_at < since or pub_at >= until:
                continue
            key = (
                str(entry["task_id"]),
                str(entry["repository"]).lower(),
                int(entry["pr"]),
                str(entry["head"]),
                str(entry["verdict"]),
            )
            if key not in joined_pub_ids:
                unjoined_in_window += 1
            if entry.get("verdict") == "CHANGES_REQUESTED":
                cr_pubs_in_window.append(entry)

    # First-pass PR outcomes whose first published review falls in [since, until).
    overall_approved = 0
    overall_prs = 0
    unknown_effort_prs = 0
    family_risk_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    family_risk_reviewers: dict[tuple[str, str], dict[str, list[Any]]] = defaultdict(
        lambda: defaultdict(lambda: [0, 0, set()])
    )
    write_family_risk_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])

    for (repo, pr_num), heads_map in by_pr.items():
        ordered_heads = sorted(
            (sorted(reviews, key=lambda item: (item["started"], item["task_id"])) for reviews in heads_map.values()),
            key=lambda reviews: (reviews[0]["started"], reviews[0]["task_id"]),
        )
        first = ordered_heads[0][0]
        if first["moment"] < since or first["moment"] >= until:
            continue
        approved = first["verdict"] == "APPROVED"
        overall_prs += 1
        overall_approved += int(approved)
        if any(item["effort"] == msr.UNKNOWN_EFFORT for head_reviews in ordered_heads for item in head_reviews):
            unknown_effort_prs += 1
        task_family, risk_tier = _split_review_class(first["class"])
        cell = family_risk_totals[(task_family, risk_tier)]
        cell[0] += int(approved)
        cell[1] += 1
        rev_cell = family_risk_reviewers[(task_family, risk_tier)][first["model"]]
        rev_cell[0] += int(approved)
        rev_cell[1] += 1
        rev_cell[2].add(first["effort"])

        write_fams = write_families_by_pr.get((repo, pr_num), set())
        write_family = next(iter(write_fams)) if len(write_fams) == 1 else ("mixed" if write_fams else "unclassified")
        wcell = write_family_risk_totals[(write_family, risk_tier)]
        wcell[0] += int(approved)
        wcell[1] += 1

    # Finding-outcome coverage over blocking verdicts published in [since, until).
    labelled_by_task_pr: set[tuple[str, int, str]] = {(k[0], k[2], k[4]) for k in labels}
    resolved_by_task_pr: set[tuple[str, int, str]] = {(k[0], k[2], k[4]) for k in resolutions}
    verdicts_with_label = 0
    verdicts_with_resolution = 0
    verdicts_without_outcome = 0
    seen_cr: set[tuple[str, int, str]] = set()
    for entry in cr_pubs_in_window:
        cr_key = (str(entry["task_id"]), int(entry["pr"]), str(entry["head"]))
        if cr_key in seen_cr:
            continue
        seen_cr.add(cr_key)
        has_label = cr_key in labelled_by_task_pr
        has_res = cr_key in resolved_by_task_pr
        if has_label:
            verdicts_with_label += 1
        elif has_res:
            verdicts_with_resolution += 1
        else:
            verdicts_without_outcome += 1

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
                **_rate_block(r_approved, r_total),
            }
            for reviewer, (r_approved, r_total, efforts) in sorted(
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
            "blocking_verdicts": len(seen_cr),
            "verdicts_with_author_label": verdicts_with_label,
            "verdicts_with_resolution_only": verdicts_with_resolution,
            "verdicts_without_outcome": verdicts_without_outcome,
            "findings_by_disposition": {
                name: dispositions[name] for name in ("confirmed", "refuted", "dismissed", "contested")
            },
        },
        "coverage": {
            "rows": dict(sorted(row_counts.items())),
            "publications": dict(sorted(pub_counts.items())),
            "finding_outcomes": dict(sorted(outcome_counts.items())),
            "finding_resolutions": dict(sorted(resolution_counts.items())),
            "unjoined_publications_in_window": unjoined_in_window,
            "unknown_effort_prs": unknown_effort_prs,
        },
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
) -> str:
    """Render a compact, readable text report."""
    window = report["window"]
    overall = report["overall"]
    outcomes = report["finding_outcomes"]
    coverage = report["coverage"]
    lines = [
        f"First-pass review approval ({window['days']}d: {window['since'][:10]} to {window['until'][:10]} UTC)",
        (
            f"Overall: {overall['approved']}/{overall['prs']} ({_fmt_pct(overall['rate'])}, "
            f"95% CI {_fmt_ci(overall['ci_95'])})"
            + (f" | unknown-effort PRs: {coverage['unknown_effort_prs']}" if coverage["unknown_effort_prs"] else "")
            + (
                f" | unjoined publications in window: {coverage['unjoined_publications_in_window']}"
                if coverage["unjoined_publications_in_window"]
                else ""
            )
        ),
        (
            f"Blocking verdicts in window: {outcomes['blocking_verdicts']} "
            f"(author-labelled: {outcomes['verdicts_with_author_label']}, "
            f"diff-resolved: {outcomes['verdicts_with_resolution_only']}, "
            f"no outcome: {outcomes['verdicts_without_outcome']})"
        ),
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
            "  .venv/bin/python -m lu_machinery.review.first_pass_report --days 30 --json\n\n"
            "Outputs: formatted table (or JSON object with --json) showing overall first-pass approval, "
            "per-(task_family, risk_tier) rates and 95% Wilson intervals, blocking-verdict outcome coverage, "
            "and ledger coverage counts.\n"
            "Exit codes: 0 report written; 1 invalid arguments or unreadable ledger.\n"
            "Related: lu_machinery/review/record_cf_verdict.py, lu_machinery/api/model_stats_rows.py, "
            "docs/runbooks/review-verdicts.md"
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
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full JSON report instead of text")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    batch_state_dir = args.batch_state_dir if args.batch_state_dir is not None else tasks_dir().parent
    try:
        report = build_first_pass_report(batch_state_dir, days=args.days)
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
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
