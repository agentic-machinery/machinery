"""Reviewer and pool anomalies for the daily process report (#2361).

The existing process report is the delivery path: its text already goes to claude-cto.
This module does not parse ledgers or recompute pace. It reads a first-pass report and,
when the caller supplies one, the routing-budget ``pools`` snapshot.

A rate is an outlier only when it is the unique strict extreme among peers with at least
``min_sample`` observations and a two-proportion z-test against the nearest of those peers
is significant in that direction (NIST/SEMATECH e-Handbook 7.3.3). Testing a group against
the pooled rest is not used: one extreme pulls the pool, and that test then flags the peers
as well. A sample below the minimum, or one that fails the normal approximation, is not a flag.
"""

from __future__ import annotations

import math
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.review.first_pass_report import LOW_SAMPLE

REPORT_SCHEMA = "anomaly-report.v1"
# Two-sided normal critical value at alpha 0.05. Paired with alpha below; not an inverse-normal routine.
_ALPHA = 0.05
_Z_CRITICAL = 1.959963984540054
_CITATION = "https://www.itl.nist.gov/div898/handbook/prc/section3/prc33.htm"
_EARLY_REASONS = frozenset({"runs_out_before_reset", "runs_out_before_target"})
# subscriptions.POOL_STATUSES except ``unknown``. A missing or other status is not a decided pace.
_DECIDED_PACE_STATUSES = frozenset({"cool", "near_cap"})
_POOL_PATH = "/api/state/routing-budget"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_JSON_MAX_DEPTH = 128
_POOL_FIELDS = ("pace_reason", "status", "runs_out_at", "resets_at", "weekly_resets_at", "stale")
_POOL_FAILURES = frozenset({"source_unavailable", "pool_pace_not_requested"})
_FINDING_BUCKETS = ("fixed", "dismissed", "refuted", "contested", "unknown")
Group = tuple[str, int, int]


@dataclass(frozen=True)
class OutlierSettings:
    """The one rate test. ``z_critical`` is the gate for the stated ``alpha``; changing either means changing both."""

    min_sample: int = LOW_SAMPLE
    alpha: float = _ALPHA
    z_critical: float = _Z_CRITICAL


DEFAULT_OUTLIER_SETTINGS = OutlierSettings()


def two_proportion_z(success_a: int, n_a: int, success_b: int, n_b: int) -> float | None:
    """NIST/SEMATECH 7.3.3 z for two independent proportions. None when the normal approximation does not hold."""
    if type(success_a) is not int or type(n_a) is not int or type(success_b) is not int or type(n_b) is not int:
        return None
    if n_a < 1 or n_b < 1 or not 0 <= success_a <= n_a or not 0 <= success_b <= n_b:
        return None
    pooled = (success_a + success_b) / (n_a + n_b)
    if pooled <= 0.0 or pooled >= 1.0:
        return None
    if min(n_a, n_b) * min(pooled, 1.0 - pooled) < 5:
        return None
    error = math.sqrt(pooled * (1.0 - pooled) * (1.0 / n_a + 1.0 / n_b))
    if error == 0.0:
        return None
    score = (success_a / n_a - success_b / n_b) / error
    return score if math.isfinite(score) else None


def _rate_cmp(left: Group, right: Group) -> int:
    span = left[1] * right[2] - right[1] * left[2]
    return (span > 0) - (span < 0)


def _nearer(subject: Group, left: Group, right: Group) -> bool:
    """True when ``left`` is closer to ``subject`` than ``right`` is. A larger sample, then the name, breaks a tie."""
    left_span = abs(subject[1] * left[2] - left[1] * subject[2]) * right[2]
    right_span = abs(subject[1] * right[2] - right[1] * subject[2]) * left[2]
    if left_span != right_span:
        return left_span < right_span
    if left[2] != right[2]:
        return left[2] > right[2]
    return left[0] < right[0]


def _unique_extreme(eligible: Sequence[Group], *, higher: bool) -> Group | None:
    best = eligible[0]
    tied = 1
    for group in eligible[1:]:
        compared = _rate_cmp(group, best)
        if (higher and compared > 0) or (not higher and compared < 0):
            best = group
            tied = 1
        elif compared == 0:
            tied += 1
    return best if tied == 1 else None


def _flag(subject: Group, nearest: Group, direction: str, score: float) -> dict[str, Any]:
    return {
        "name": subject[0], "direction": direction, "successes": subject[1], "n": subject[2],
        "rate": round(subject[1] / subject[2], 4), "nearest": nearest[0],
        "nearest_successes": nearest[1], "nearest_n": nearest[2],
        "nearest_rate": round(nearest[1] / nearest[2], 4), "z": round(score, 4),
    }


def rate_outliers(groups: Sequence[tuple[str, int, int]],
                  settings: OutlierSettings = DEFAULT_OUTLIER_SETTINGS) -> list[dict[str, Any]]:
    """Flag the unique lowest and unique highest rate, each against its nearest eligible peer.

    Peers with ``n < min_sample`` are not eligible. Fewer than two eligible peers, a tie at the
    extreme, or a z that is missing or not significant in that direction: no flag.
    """
    eligible: list[Group] = []
    for name, successes, total in groups:
        if not isinstance(name, str) or type(successes) is not int or type(total) is not int:
            continue
        if total < settings.min_sample or successes < 0 or successes > total:
            continue
        eligible.append((name, successes, total))
    if len(eligible) < 2:
        return []
    flags = []
    for direction, higher, bound in (("lower", False, -settings.z_critical), ("higher", True, settings.z_critical)):
        subject = _unique_extreme(eligible, higher=higher)
        if subject is None:
            continue
        others = [group for group in eligible if group is not subject]
        nearest = others[0]
        for candidate in others[1:]:
            if _nearer(subject, candidate, nearest):
                nearest = candidate
        score = two_proportion_z(subject[1], subject[2], nearest[1], nearest[2])
        if score is None:
            continue
        if higher and score <= bound:
            continue
        if not higher and score >= bound:
            continue
        flags.append(_flag(subject, nearest, direction, score))
    return flags


def withheld(reason: str) -> dict[str, Any]:
    """An anomaly section that states why it has no flags. The reason is a fixed code."""
    return {
        "schema_version": REPORT_SCHEMA, "withheld": True, "reason": reason,
        "approval_outliers": [], "finding_outcome_outliers": [], "rounds_outliers": [],
        "family_pair_outliers": [],
        "pools": {"status": "not_read", "available": False, "reason": reason, "flagged": [], "rows": [],
                  "unknown": None, "denominator": None, "unknown_share": None},
    }


def _share(unknown: int | None, denominator: int | None) -> dict[str, Any]:
    share = None if denominator is None or unknown is None or denominator <= 0 else round(unknown / denominator, 4)
    return {"unknown": unknown, "denominator": denominator, "share": share}


def _mapping(value: object) -> Mapping[str, Any]:
    """A mapping, or an empty one. A missing block is never read as None."""
    if isinstance(value, Mapping):
        return value
    return {}


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit or any(mark in value for mark in "\r\n\t"):
        return None
    return value


def _pool_id(value: object) -> str | None:
    text = _text(value, 64)
    if text is None or not all(character.isalnum() or character in "._:-" for character in text):
        return None
    return text


def _shown_time(value: object) -> str | None:
    moment = _moment(value)
    if moment is None:
        return None
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _moment(value: object) -> datetime | None:
    text = _text(value, 40)
    if text is None:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC)


def _copied_pool(row: Mapping[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = {}
    for field in _POOL_FIELDS:
        value = row.get(field)
        if field == "stale":
            copied[field] = value if type(value) is bool else None
        else:
            copied[field] = _text(value, 64)
    return copied


def _pool_url(base_url: str) -> str | None:
    """An http(s) origin plus the fixed routing-budget path. A userinfo, path, query or fragment is refused."""
    text = _text(base_url, 200)
    if text is None:
        return None
    parts = urllib.parse.urlsplit(text.rstrip("/"))
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return None
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        return None
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, _POOL_PATH, "", ""))


def read_pool_pace(base_url: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """The routing-budget subscription pools, allowlisted. Unreachable or unusable: ``source_unavailable``.

    Never raises and never returns exception text. Does not request ``include_subscriptions``.
    """
    try:
        if base_url is None:
            from lu_machinery.agent_runtime.model_pause import _monitor_base  # lazy-ok: production monitor only

            base_url = _monitor_base()
        url = _pool_url(base_url)
        if url is None:
            return {"available": False, "reason": "source_unavailable"}
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected (http(s) origin plus the fixed routing-budget path)
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            return {"available": False, "reason": "source_unavailable"}
        payload = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
        pools = payload.get("pools") if isinstance(payload, dict) else None
        if not isinstance(pools, dict):
            return {"available": False, "reason": "source_unavailable"}
        copied = {}
        for pool_id, row in pools.items():
            safe_id = _pool_id(pool_id)
            if safe_id is None or not isinstance(row, Mapping):
                continue
            copied[safe_id] = _copied_pool(row)
        return {"available": True, "pools": copied}
    except Exception:
        return {"available": False, "reason": "source_unavailable"}


def _pool_class(row: Mapping[str, Any], known_reasons: frozenset[str]) -> str:
    """``flag`` only for an early run-out whose timestamps are present and ordered.

    The producer (``subscriptions.pool_status``) marks a pace it could not judge with
    ``status`` ``unknown``, including reasons that also sit in the pace-reason set
    (``no_account_row``, ``no_reading``, ``provider_error``, and the rest). Those rows
    are unknown, not known readings. A missing status is unknown too. Stale is unknown.
    """
    if row.get("stale") is True or row.get("status") not in _DECIDED_PACE_STATUSES:
        return "unknown"
    reason = row.get("pace_reason")
    if not isinstance(reason, str) or reason not in known_reasons:
        return "unknown"
    if reason not in _EARLY_REASONS:
        return "known"
    runout = _moment(row.get("runs_out_at"))
    reset = _moment(row.get("resets_at")) or _moment(row.get("weekly_resets_at"))
    if runout is None or reset is None or not runout < reset:
        return "unknown"
    return "flag"


def _pools(pace: Mapping[str, Any] | None) -> dict[str, Any]:
    if pace is None:
        return {"status": "not_read", "available": False, "reason": "pool_pace_not_requested", "flagged": [],
                "rows": [], "unknown": None, "denominator": None, "unknown_share": None,
                "reading": "not_requested"}
    if not pace.get("available") or not isinstance(pace.get("pools"), Mapping):
        reason = pace.get("reason")
        return {"status": "unknown", "available": False,
                "reason": reason if reason in _POOL_FAILURES else "source_unavailable",
                "flagged": [], "rows": [], "unknown": None, "denominator": None, "unknown_share": 1.0,
                "reading": "unavailable"}
    from lu_machinery.api.subscriptions import POOL_PACE_REASONS  # lazy-ok: reason codes live with the verdict

    rows = []
    flagged = []
    for pool_id, row in sorted(pace["pools"].items()):
        if not isinstance(row, Mapping):
            continue
        kind = _pool_class(row, POOL_PACE_REASONS)
        reason = row.get("pace_reason")
        record = {
            "pool": pool_id, "verdict": kind,
            "pace_reason": reason if reason in POOL_PACE_REASONS else None,
            "runs_out_at": _shown_time(row.get("runs_out_at")),
            "reset_at": _shown_time(row.get("resets_at")) or _shown_time(row.get("weekly_resets_at")),
            "stale": row.get("stale") is True,
        }
        rows.append(record)
        if kind == "flag":
            flagged.append(record)
    unknown = sum(1 for row in rows if row["verdict"] == "unknown")
    block = _share(unknown, len(rows))
    return {"status": "read", "available": True, "reason": None, "flagged": flagged, "rows": rows,
            "unknown": block["unknown"], "denominator": block["denominator"], "unknown_share": block["share"],
            "reading": "current"}


def _cells(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    cells = report.get("by_task_family_and_risk")
    return [cell for cell in cells if isinstance(cell, Mapping)] if isinstance(cells, list) else []


def _stamp(flag: dict[str, Any], metric: str, **where: str) -> dict[str, Any]:
    return {**flag, "metric": metric, **where}


def _approval_and_rounds(report: Mapping[str, Any], settings: OutlierSettings) -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], dict[str, list[int]],
]:
    approval: list[dict[str, Any]] = []
    rounds: list[dict[str, Any]] = []
    overall: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    # A missing extra-round count is unknown, not zero, so that reviewer is left out of the rounds test.
    rounds_incomplete: set[str] = set()
    rounds_seen: set[str] = set()
    for cell in _cells(report):
        family, risk = str(cell.get("task_family") or "unknown"), str(cell.get("risk_tier") or "unknown")
        approval_groups: list[Group] = []
        round_groups: list[Group] = []
        for reviewer in cell.get("by_reviewer") or []:
            if not isinstance(reviewer, Mapping) or not isinstance(reviewer.get("reviewer"), str):
                continue
            name = reviewer["reviewer"]
            approved, total = reviewer.get("approved"), reviewer.get("prs")
            if type(approved) is int and type(total) is int:
                approval_groups.append((name, approved, total))
                overall[name][0] += approved
                overall[name][1] += total
            extra_prs, extra = reviewer.get("extra_round_prs"), reviewer.get("extra_rounds")
            if type(extra_prs) is int and type(total) is int and type(extra) is int:
                round_groups.append((name, extra_prs, total))
                overall[name][2] += extra_prs
                overall[name][3] += extra
                rounds_seen.add(name)
            elif type(total) is int:
                rounds_incomplete.add(name)
        approval.extend(_stamp(flag, "approval", task_family=family, risk_tier=risk)
                        for flag in rate_outliers(approval_groups, settings))
        rounds.extend(_stamp(flag, "extra_rounds", task_family=family, risk_tier=risk)
                      for flag in rate_outliers(round_groups, settings))
    overall_groups = [(name, counts[2], counts[1]) for name, counts in overall.items()
                      if name in rounds_seen and name not in rounds_incomplete and counts[1] > 0]
    rounds.extend(_stamp(flag, "extra_rounds", scope="overall")
                  for flag in rate_outliers(overall_groups, settings))
    return approval, rounds, overall


def _finding_groups(rows: Sequence[Mapping[str, Any]], name_key: str) -> list[Group]:
    groups: list[Group] = []
    for row in rows:
        name = row.get(name_key)
        fixed, dismissed = row.get("fixed"), row.get("dismissed")
        if isinstance(name, str) and type(fixed) is int and type(dismissed) is int and fixed + dismissed > 0:
            groups.append((name, dismissed, fixed + dismissed))
    return groups


def _family_flags(report: Mapping[str, Any], settings: OutlierSettings) -> list[dict[str, Any]]:
    pairs = [row for row in report.get("family_pairs") or [] if isinstance(row, Mapping)]
    findings = [row for row in report.get("family_pair_findings") or [] if isinstance(row, Mapping)]
    by_author: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    findings_by_author: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in pairs:
        author, reviewer = row.get("author_family"), row.get("reviewer_family")
        if author in (None, "unknown") or reviewer in (None, "unknown"):
            continue
        by_author[str(author)].append(row)
    for row in findings:
        author, reviewer = row.get("author_family"), row.get("reviewer_family")
        if author in (None, "unknown") or reviewer in (None, "unknown"):
            continue
        findings_by_author[str(author)].append(row)
    flags: list[dict[str, Any]] = []
    for author, rows in sorted(by_author.items()):
        approval = [(str(row["reviewer_family"]), row["approved"], row["prs"])
                    for row in rows if type(row.get("approved")) is int and type(row.get("prs")) is int]
        extra = [(str(row["reviewer_family"]), row["extra_round_prs"], row["prs"])
                 for row in rows if type(row.get("extra_round_prs")) is int and type(row.get("prs")) is int]
        flags.extend(_stamp(flag, "approval", author_family=author) for flag in rate_outliers(approval, settings))
        flags.extend(_stamp(flag, "extra_rounds", author_family=author) for flag in rate_outliers(extra, settings))
    for author, rows in sorted(findings_by_author.items()):
        flags.extend(_stamp(flag, "dismissed", author_family=author)
                     for flag in rate_outliers(_finding_groups(rows, "reviewer_family"), settings))
    return flags


def _reviewer_evidence(overall: Mapping[str, Sequence[int]], report: Mapping[str, Any]) -> list[dict[str, Any]]:
    findings: dict[str, Mapping[str, Any]] = {}
    for row in report.get("reviewer_findings") or []:
        if not isinstance(row, Mapping):
            continue
        name = row.get("reviewer")
        if isinstance(name, str):
            findings[name] = row
    rows = []
    for name in sorted(set(overall) | set(findings)):
        counts = overall.get(name, (0, 0, 0, 0))
        finding = findings.get(name, {})
        rows.append({
            "reviewer": name, "approved": counts[0], "prs": counts[1],
            "extra_round_prs": counts[2], "extra_rounds": counts[3],
            "findings": {bucket: int(finding.get(bucket) or 0) for bucket in _FINDING_BUCKETS},
        })
    return rows


def _unknown_shares(report: Mapping[str, Any], reviewers: Sequence[Mapping[str, Any]],
                    pools: Mapping[str, Any]) -> dict[str, Any]:
    overall = _mapping(report.get("overall"))
    prs = overall.get("prs")
    approval_unknown = sum(row["prs"] for row in reviewers if row["reviewer"] == "unknown") if type(prs) is int else None
    finding_unknown = finding_total = 0
    for row in reviewers:
        counts = row["findings"]
        finding_unknown += counts["unknown"]
        finding_total += sum(counts.values())
    pair_unknown = pair_total = 0
    for row in report.get("family_pairs") or []:
        if not isinstance(row, Mapping) or type(row.get("prs")) is not int:
            continue
        pair_total += row["prs"]
        if row.get("author_family") == "unknown" or row.get("reviewer_family") == "unknown":
            pair_unknown += row["prs"]
    return {
        "approval": _share(approval_unknown, prs if type(prs) is int else None),
        "findings": _share(finding_unknown, finding_total),
        "family_pairs": _share(pair_unknown, pair_total),
        "pools": _pool_share(pools),
    }


def _pool_share(pools: Mapping[str, Any]) -> dict[str, Any]:
    """A source that was not read has no share. A source that failed is entirely unknown."""
    if pools.get("denominator"):
        return _share(pools.get("unknown"), pools.get("denominator"))
    if pools.get("unknown_share") == 1.0:
        return {"unknown": None, "denominator": None, "share": 1.0}
    return _share(None, None)


def build_anomaly(report: Mapping[str, Any], pool_pace: Mapping[str, Any] | None,
                  settings: OutlierSettings = DEFAULT_OUTLIER_SETTINGS) -> dict[str, Any]:
    """Outliers for one first-pass window, plus the current pool-pace reading when ``pool_pace`` is supplied."""
    coverage = _mapping(report.get("coverage"))
    ledger = coverage.get("publications")
    if isinstance(ledger, Mapping) and ledger.get("missing"):
        return withheld("model_stats_publications_missing")
    pools = _pools(pool_pace)
    approval, rounds, overall = _approval_and_rounds(report, settings)
    finding_rows = [row for row in report.get("reviewer_findings") or [] if isinstance(row, Mapping)]
    finding_flags = [_stamp(flag, "dismissed") for flag in rate_outliers(_finding_groups(finding_rows, "reviewer"), settings)]
    reviewers = _reviewer_evidence(overall, report)
    window = _mapping(report.get("window"))
    return {
        "schema_version": REPORT_SCHEMA,
        "withheld": False,
        "test": {
            "name": "two_proportion_z",
            "citation": _CITATION,
            "handbook": "NIST/SEMATECH e-Handbook 7.3.3",
            "alpha": settings.alpha,
            "z_critical": settings.z_critical,
            "min_sample": settings.min_sample,
            "normal_approximation": "min(n) * min(p_hat, 1 - p_hat) >= 5",
            "rule": "unique strict extreme versus nearest eligible peer",
        },
        "window": {"since": window.get("since"), "until": window.get("until"), "days": window.get("days")},
        "unknown_shares": _unknown_shares(report, reviewers, pools),
        "approval_outliers": approval,
        "finding_outcome_outliers": finding_flags,
        "rounds_outliers": rounds,
        "family_pair_outliers": _family_flags(report, settings),
        "reviewers": reviewers,
        "family_pairs": [row for row in report.get("family_pairs") or [] if isinstance(row, Mapping)],
        "family_pair_findings": [row for row in report.get("family_pair_findings") or [] if isinstance(row, Mapping)],
        "pools": pools,
    }


def _pct(rate: object) -> str:
    return "n/a" if not isinstance(rate, (int, float)) else f"{rate * 100:.1f}%"


def _share_text(block: Mapping[str, Any]) -> str:
    share = block.get("share")
    if share is None:
        return "n/a"
    unknown, denominator = block.get("unknown"), block.get("denominator")
    if type(unknown) is int and type(denominator) is int:
        return f"{share * 100:.1f}% ({unknown}/{denominator})"
    return f"{share * 100:.1f}%"


def _flag_line(row: Mapping[str, Any]) -> str:
    where = ""
    if row.get("task_family"):
        where = f"{row['task_family']}/{row['risk_tier']} "
    elif row.get("author_family"):
        where = f"author {row['author_family']} "
    elif row.get("scope"):
        where = f"{row['scope']} "
    return (f"  {row.get('metric')}: {where}{row['name']} {row['direction']} "
            f"{row['successes']}/{row['n']} ({_pct(row['rate'])}) vs {row['nearest']} "
            f"{row['nearest_successes']}/{row['nearest_n']} ({_pct(row['nearest_rate'])}), z={row['z']:+.2f}")


def _section(title: str, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [title]
    lines.extend(_flag_line(row) for row in rows)
    if not rows:
        lines.append("  none")
    return lines


def render_anomaly(section: Mapping[str, Any]) -> list[str]:
    """Plain lines for the process report. A withheld section is one line and names the reason."""
    if section.get("withheld"):
        return ["", f"Anomaly scan withheld ({section.get('reason') or 'unknown'})."]
    test = _mapping(section.get("test"))
    shares = _mapping(section.get("unknown_shares"))
    window = _mapping(section.get("window"))
    lines = [
        "",
        "Anomaly scan: reviewer outliers and pools projected to run out before reset.",
        f"Window: {window.get('since')} to {window.get('until')}.",
        "Test: two-proportion z-test, " + str(test.get("handbook") or "NIST/SEMATECH e-Handbook 7.3.3")
        + f" ({test.get('citation')}), two-sided alpha {test.get('alpha')}, |z| > {test.get('z_critical')}. "
        + f"Minimum sample {test.get('min_sample')} on each side, and {test.get('normal_approximation')}. "
        + "Flag only a unique strict extreme against its nearest eligible peer.",
        "Unknown share: "
        + "; ".join(f"{name} {_share_text(block)}" for name, block in shares.items()
                    if isinstance(block, Mapping)) + ".",
        "Pool pace is the current reading, not a 7-day average.",
    ]
    lines += _section("Approval outliers (within task family and risk tier):", section.get("approval_outliers") or [])
    lines += _section("Finding-outcome outliers (dismissed / (fixed + dismissed); refuted and contested stay out of the rate):",
                      section.get("finding_outcome_outliers") or [])
    lines += _section("Extra-round outliers (share of first reviews with a later published review):",
                      section.get("rounds_outliers") or [])
    lines += _section("Author-family outliers (reviewer families within one author family; unknown families are not tested):",
                      section.get("family_pair_outliers") or [])
    pools = _mapping(section.get("pools"))
    if not pools.get("available"):
        lines.append(f"Pools: unknown ({pools.get('reason') or 'source_unavailable'}). No run-out flag.")
    else:
        lines.append("Pools projected to run out before weekly reset:")
        flagged = pools.get("flagged") or []
        if not flagged:
            lines.append("  none")
        for row in flagged:
            lines.append(f"  {row['pool']}: {row['pace_reason']} runs_out_at={row['runs_out_at']} reset_at={row['reset_at']}")
        lines.append("Pool readings:")
        for row in pools.get("rows") or []:
            lines.append(f"  {row['pool']}: {row['verdict']} pace={row['pace_reason']} "
                         f"runs_out_at={row['runs_out_at']} reset_at={row['reset_at']}")
    lines.append("Reviewer evidence (fixed, dismissed, refuted, contested, unknown; extra rounds):")
    for row in section.get("reviewers") or []:
        counts = row["findings"]
        lines.append(
            f"  {row['reviewer']}: approval {row['approved']}/{row['prs']}; "
            f"findings fixed={counts['fixed']} dismissed={counts['dismissed']} refuted={counts['refuted']} "
            f"contested={counts['contested']} unknown={counts['unknown']}; "
            f"extra rounds {row['extra_round_prs']}/{row['prs']} (sum {row['extra_rounds']})"
        )
    if not section.get("reviewers"):
        lines.append("  none")
    lines.append("Author-reviewer family evidence:")
    findings_by_pair = {
        (row.get("author_family"), row.get("reviewer_family")): row
        for row in section.get("family_pair_findings") or [] if isinstance(row, Mapping)
    }
    shown = False
    for row in section.get("family_pairs") or []:
        if not isinstance(row, Mapping):
            continue
        shown = True
        finding = findings_by_pair.get((row.get("author_family"), row.get("reviewer_family")), {})
        lines.append(
            f"  {row.get('author_family')} -> {row.get('reviewer_family')}: "
            f"approval {row.get('approved')}/{row.get('prs')}; "
            f"extra rounds {row.get('extra_round_prs')}/{row.get('prs')} (sum {row.get('extra_rounds')}); "
            f"findings fixed={finding.get('fixed', 0)} dismissed={finding.get('dismissed', 0)} "
            f"refuted={finding.get('refuted', 0)} contested={finding.get('contested', 0)} "
            f"unknown={finding.get('unknown', 0)}"
        )
    if not shown:
        lines.append("  none")
    return lines
