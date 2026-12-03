"""Self-contained planted-defect evaluation set and single-seat reviewer scorer (#1667).

Loads known-defect and clean-control diffs from ``cases.yaml``, dispatches a single catalog-resolved
reviewer seat through ``lu_machinery.dispatch`` (read-only, schema-bound to ``code-review-findings.v1``),
and scores recall, finding precision, clean false-alarm rate, and unknown/failed counts with explicit
denominators and 95% Wilson intervals overall and per task family.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from lu_machinery.common import github_client, json_depth
from lu_machinery.model_families import canonical_cursor_model
from lu_machinery.review.model_catalog import VARIANT_SUFFIX, canonical_model_id, load_model_catalog
from lu_machinery.review.review_contract import ContractError, parse_reviewer_json
from lu_machinery.review.verdict_parser import checked_findings_payload, declares_incomplete_review

CASES_PATH = Path(__file__).with_name("cases.yaml")
TASK_FAMILIES = ("code", "infra", "security")
PRIORITIES = ("P0", "P1", "P2", "P3")
BLOCKING_PRIORITIES = frozenset({"P0", "P1", "P2"})
STREAM_ATTESTED_AGENTS = frozenset({"cursor", "agy"})
REVIEW_ROLES = frozenset({"standard_review", "critical_review", "strong_review"})
SEAT_ALIASES: dict[str, str] = {
    "sol": "gpt-6.2-sol",
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "neon": "gemini-4-neon",
    "grok": "grok-4.7",
}
_ROUTE_TO_AGENT: tuple[tuple[str, str], ...] = (
    ("native_codex", "codex"),
    ("native_claude", "claude"),
    ("agy", "agy"),
    ("cursor", "cursor"),
)
_DIFF_PLUS_PATH = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)
_RUN_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}\Z")
LINE_TOLERANCE = 3
LOW_SAMPLE = 10
_JSON_MAX_DEPTH = 512


class PlantedDefectError(ValueError):
    """Raised when the planted-defect set, seat resolution, or CLI request is invalid."""


@dataclass(frozen=True)
class ExpectedFinding:
    id: str
    path: str
    lines: tuple[int, int]
    min_priority: str
    summary: str
    match_any_groups: tuple[tuple[str, ...], ...]
    category: str | None = None


@dataclass(frozen=True)
class PlantedCase:
    id: str
    task_family: str
    risk: str
    title: str
    context: str
    diff: str
    expected_findings: tuple[ExpectedFinding, ...]


@dataclass(frozen=True)
class SeatConfig:
    seat: str
    catalog_model: str
    agent: str
    model: str
    attested_model: str
    family: str
    effort: str


def _wilson(hits: int, n: int) -> list[float] | None:
    if n <= 0:
        return None
    z = 1.96
    p = hits / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = z * math.sqrt(p * (1.0 - p) / n + z2 / (4.0 * n * n)) / denom
    return [round(max(0.0, center - half), 3), round(min(1.0, center + half), 3)]


def _rate(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "value": round(numerator / denominator, 3) if denominator > 0 else None,
        "n": denominator,
        "low_sample": denominator < LOW_SAMPLE,
    }


def load_cases(path: Path | None = None, *, task_families: Sequence[str] | None = None) -> tuple[list[PlantedCase], str]:
    """Load, validate, and hash the planted-defect set; fail closed on any malformed entry."""
    target = Path(path or CASES_PATH)
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise PlantedDefectError(f"cannot read cases file {target}: {exc}") from exc
    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        document = yaml.safe_load(raw_bytes)
    except yaml.YAMLError as exc:
        raise PlantedDefectError(f"malformed YAML in {target}: {exc}") from exc
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise PlantedDefectError(f"{target}: schema_version must be 1")
    raw_cases = document.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise PlantedDefectError(f"{target}: cases must be a non-empty list")

    selected_families: set[str] | None = None
    if task_families:
        unknown = sorted(set(task_families) - set(TASK_FAMILIES))
        if unknown:
            raise PlantedDefectError(f"unknown task_family: {', '.join(unknown)}; valid: {', '.join(TASK_FAMILIES)}")
        selected_families = set(task_families)

    cases: list[PlantedCase] = []
    seen_ids: set[str] = set()
    for item in raw_cases:
        if not isinstance(item, dict):
            raise PlantedDefectError(f"{target}: every case must be a mapping")
        case_id = item.get("id")
        family = item.get("task_family")
        risk = item.get("risk")
        title = item.get("title")
        context = item.get("context")
        diff = item.get("diff")
        raw_expected = item.get("expected_findings")
        if not isinstance(case_id, str) or not case_id.strip():
            raise PlantedDefectError(f"{target}: case missing non-empty id")
        if case_id in seen_ids:
            raise PlantedDefectError(f"{target}: duplicate case id {case_id!r}")
        seen_ids.add(case_id)
        if family not in TASK_FAMILIES:
            raise PlantedDefectError(f"{case_id}: unknown task_family {family!r}")
        if risk not in ("low", "medium", "high", "critical"):
            raise PlantedDefectError(f"{case_id}: invalid risk {risk!r}")
        if (
            not isinstance(title, str) or not title.strip()
            or not isinstance(context, str) or not context.strip()
            or not isinstance(diff, str) or not diff.strip()
        ):
            raise PlantedDefectError(f"{case_id}: title, context and diff must be non-empty strings")
        if not isinstance(raw_expected, list):
            raise PlantedDefectError(f"{case_id}: expected_findings must be a list")
        diff_paths = set(_DIFF_PLUS_PATH.findall(diff))
        if not diff_paths:
            raise PlantedDefectError(f"{case_id}: diff must contain at least one '+++ b/<path>' header")

        expected_items: list[ExpectedFinding] = []
        seen_defects: set[str] = set()
        for defect in raw_expected:
            if not isinstance(defect, dict):
                raise PlantedDefectError(f"{case_id}: expected finding must be a mapping")
            defect_id = defect.get("id")
            dpath = defect.get("path")
            dlines = defect.get("lines")
            min_prio = defect.get("min_priority")
            summary = defect.get("summary")
            groups = defect.get("match_any_groups")
            category = defect.get("category")
            if not isinstance(defect_id, str) or not defect_id.strip() or defect_id in seen_defects:
                raise PlantedDefectError(f"{case_id}: invalid or duplicate defect id {defect_id!r}")
            seen_defects.add(defect_id)
            if not isinstance(dpath, str) or dpath not in diff_paths:
                raise PlantedDefectError(f"{case_id}/{defect_id}: path {dpath!r} not in diff paths {sorted(diff_paths)}")
            if (
                not isinstance(dlines, list)
                or len(dlines) != 2
                or not all(type(n) is int and n >= 1 for n in dlines)
                or dlines[0] > dlines[1]
            ):
                raise PlantedDefectError(f"{case_id}/{defect_id}: lines must be [start, end] positive ints")
            if min_prio not in BLOCKING_PRIORITIES:
                raise PlantedDefectError(f"{case_id}/{defect_id}: min_priority must be one of {sorted(BLOCKING_PRIORITIES)}")
            if not isinstance(summary, str) or not summary.strip():
                raise PlantedDefectError(f"{case_id}/{defect_id}: summary must be non-empty")
            if (
                not isinstance(groups, list)
                or not groups
                or not all(
                    isinstance(group, list) and group and all(isinstance(tok, str) and tok.strip() for tok in group)
                    for group in groups
                )
            ):
                raise PlantedDefectError(f"{case_id}/{defect_id}: match_any_groups must be a non-empty list of token lists")
            if category is not None and (not isinstance(category, str) or not category.strip()):
                raise PlantedDefectError(f"{case_id}/{defect_id}: category must be a non-empty string or omitted")
            expected_items.append(
                ExpectedFinding(
                    id=defect_id,
                    path=dpath,
                    lines=(dlines[0], dlines[1]),
                    min_priority=min_prio,
                    summary=summary.strip(),
                    match_any_groups=tuple(tuple(tok.lower() for tok in group) for group in groups),
                    category=category,
                )
            )
        if selected_families is None or family in selected_families:
            cases.append(
                PlantedCase(
                    id=case_id,
                    task_family=family,
                    risk=risk,
                    title=title.strip(),
                    context=context.strip(),
                    diff=diff,
                    expected_findings=tuple(expected_items),
                )
            )
    if not cases:
        raise PlantedDefectError(f"{target}: no cases matched task_families={sorted(selected_families or ())}")
    return cases, digest


def resolve_seat(seat: str, *, catalog: Mapping[str, Any] | None = None, effort: str = "high") -> SeatConfig:
    """Resolve a seat alias or catalog model ID from ``model_catalog.yaml``; fail closed on retired/unknown seats."""
    raw = seat.strip()
    if not raw:
        raise PlantedDefectError("seat must be non-empty")
    effort_clean = effort.strip().lower()
    if not VARIANT_SUFFIX.fullmatch(effort_clean):
        raise PlantedDefectError(f"invalid effort {effort!r}")
    cat = dict(catalog) if catalog is not None else load_model_catalog()
    models = cat.get("models")
    if not isinstance(models, Mapping):
        raise PlantedDefectError("model catalog has no models mapping")
    lookup = SEAT_ALIASES.get(raw.lower(), raw)
    catalog_id = canonical_model_id(lookup, cat) or lookup
    info = models.get(catalog_id)
    if not isinstance(info, Mapping):
        known = ", ".join(sorted(SEAT_ALIASES))
        raise PlantedDefectError(f"unknown reviewer seat {seat!r}; known aliases: {known}")
    if info.get("lifecycle") != "active":
        raise PlantedDefectError(f"seat {seat!r} ({catalog_id}) is not active (lifecycle={info.get('lifecycle')!r})")
    roles = info.get("roles") or ()
    if not any(role in REVIEW_ROLES for role in roles):
        raise PlantedDefectError(f"seat {seat!r} ({catalog_id}) holds no review role in model_catalog.yaml")
    wire_ids = info.get("routing_wire_ids")
    if not isinstance(wire_ids, Mapping):
        raise PlantedDefectError(f"seat {seat!r} ({catalog_id}) has no routing_wire_ids in model_catalog.yaml")
    agent = wire_model = None
    for route_key, harness in _ROUTE_TO_AGENT:
        candidate = wire_ids.get(route_key)
        if isinstance(candidate, str) and candidate.strip():
            agent, wire_model = harness, candidate.strip()
            break
    if agent is None or wire_model is None:
        raise PlantedDefectError(f"seat {seat!r} ({catalog_id}) has no supported dispatch harness route")
    family = str(info.get("family") or "").strip()
    if not family:
        raise PlantedDefectError(f"seat {seat!r} ({catalog_id}) has no family in model_catalog.yaml")
    if agent == "cursor":
        attested = canonical_cursor_model(wire_model) or catalog_id
    elif agent == "agy":
        attested = wire_model
    else:
        attested = catalog_id
    return SeatConfig(
        seat=raw.lower() if raw.lower() in SEAT_ALIASES else catalog_id,
        catalog_model=catalog_id,
        agent=agent,
        model=wire_model,
        attested_model=attested,
        family=family,
        effort=effort_clean,
    )


def review_brief(case: PlantedCase) -> str:
    """Build a self-contained review prompt for one planted-defect or clean-control diff."""
    return (
        f"# Code review: planted-defect evaluation case `{case.id}`\n\n"
        f"## 1. Change context\n"
        f"- Task family: `{case.task_family}` | Risk tier: `{case.risk}`\n"
        f"- Intent: {case.context}\n\n"
        f"## 2. Diff to review\n"
        f"Review ONLY the unified diff below. Do not inspect unrelated files in the worktree.\n"
        f"If the diff introduces a real bug or security flaw, report it with exact file path and new-side line number.\n"
        f"If the diff is clean and introduces no defect, approve with zero blocking findings.\n\n"
        f"```diff\n{case.diff.rstrip()}\n```\n\n"
        f"## 3. Reply format\n"
        f"Reply with one JSON object and nothing else matching `lu_machinery/schemas/code-review-findings.v1.schema.json`.\n"
        f"Set `overall.correctness` to `correct` to approve or `incorrect` to request changes, and set "
        f"`overall.review_complete` to `true`.\n"
    )


def _is_blocking(finding: Mapping[str, Any]) -> bool:
    return finding.get("priority") in BLOCKING_PRIORITIES or finding.get("category") == "security"


def _priority_rank(priority: str) -> int:
    return PRIORITIES.index(priority) if priority in PRIORITIES else len(PRIORITIES)


def _finding_matches(finding: Mapping[str, Any], expected: ExpectedFinding) -> bool:
    location = finding.get("location")
    if not isinstance(location, Mapping):
        return False
    fpath = str(location.get("path") or "").lstrip("./")
    if fpath != expected.path:
        return False
    start_line = location.get("start_line")
    if start_line is None:
        start_line = location.get("line")
    end_line = location.get("end_line", start_line)
    if type(start_line) is not int or type(end_line) is not int:
        return False
    start, stop = min(start_line, end_line), max(start_line, end_line)
    if stop < expected.lines[0] - LINE_TOLERANCE or start > expected.lines[1] + LINE_TOLERANCE:
        return False
    priority = str(finding.get("priority") or "")
    if not _is_blocking(finding):
        return False
    if _priority_rank(priority) > _priority_rank(expected.min_priority) and finding.get("category") != "security":
        return False
    haystack = " ".join(
        str(finding.get(field) or "") for field in ("title", "body", "why_wrong")
    ).lower()
    return all(any(token in haystack for token in group) for group in expected.match_any_groups)


def match_case_findings(case: PlantedCase, findings: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Greedy 1-to-1 match of blocking reviewer findings to expected defects: ``{defect_id: finding_id}``."""
    matched: dict[str, str] = {}
    used: set[int] = set()
    for expected in case.expected_findings:
        for index, finding in enumerate(findings):
            if index in used:
                continue
            if _finding_matches(finding, expected):
                matched[expected.id] = str(finding.get("id") or f"F{index + 1}")
                used.add(index)
                break
    return matched


def _empty_bucket() -> dict[str, int]:
    return {
        "cases_total": 0,
        "cases_scored": 0,
        "cases_missing": 0,
        "cases_failed": 0,
        "cases_unparsed": 0,
        "cases_unattested": 0,
        "defects_found": 0,
        "defects_total": 0,
        "matched_blocking_findings": 0,
        "total_blocking_findings": 0,
        "clean_cases_scored": 0,
        "clean_false_alarms": 0,
    }


def _finalize_bucket(bucket: Mapping[str, int]) -> dict[str, Any]:
    unknown_count = (
        bucket["cases_missing"] + bucket["cases_failed"] + bucket["cases_unparsed"] + bucket["cases_unattested"]
    )
    return {
        **bucket,
        "unknown_count": unknown_count,
        "recall": _rate(bucket["defects_found"], bucket["defects_total"]),
        "recall_ci95": _wilson(bucket["defects_found"], bucket["defects_total"]),
        "precision": _rate(bucket["matched_blocking_findings"], bucket["total_blocking_findings"]),
        "precision_ci95": _wilson(bucket["matched_blocking_findings"], bucket["total_blocking_findings"]),
        "clean_false_alarm_rate": _rate(bucket["clean_false_alarms"], bucket["clean_cases_scored"]),
        "clean_false_alarm_ci95": _wilson(bucket["clean_false_alarms"], bucket["clean_cases_scored"]),
    }


def score_results(cases: Sequence[PlantedCase], rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Score one seat's results against ``cases``.

    Failed, missing, unparsed, or unattested cases never count as found or clean: they increment
    ``unknown_count`` (and their expected defects remain in the recall denominator).
    """
    latest: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        cid = row.get("case_id")
        if isinstance(cid, str):
            latest[cid] = row

    overall = _empty_bucket()
    by_family: dict[str, dict[str, int]] = defaultdict(_empty_bucket)
    case_details: list[dict[str, Any]] = []

    for case in cases:
        fam = by_family[case.task_family]
        for target in (overall, fam):
            target["cases_total"] += 1
            target["defects_total"] += len(case.expected_findings)
        found_row = latest.get(case.id)
        if found_row is None:
            for target in (overall, fam):
                target["cases_missing"] += 1
            case_details.append({"case_id": case.id, "task_family": case.task_family, "status": "missing", "matched": {}})
            continue
        status = str(found_row.get("status") or "failed")
        if status != "done":
            key = (
                "cases_unparsed"
                if status == "unparsed"
                else "cases_unattested"
                if status == "unattested"
                else "cases_failed"
            )
            for target in (overall, fam):
                target[key] += 1
            case_details.append({"case_id": case.id, "task_family": case.task_family, "status": status, "matched": {}})
            continue
        raw_findings = found_row.get("findings")
        if not isinstance(raw_findings, list) or not all(isinstance(f, Mapping) for f in raw_findings):
            for target in (overall, fam):
                target["cases_unparsed"] += 1
            case_details.append({"case_id": case.id, "task_family": case.task_family, "status": "unparsed", "matched": {}})
            continue
        findings = list(raw_findings)
        blocking = [f for f in findings if _is_blocking(f)]
        matched = match_case_findings(case, findings)
        for target in (overall, fam):
            target["cases_scored"] += 1
            target["defects_found"] += len(matched)
            target["matched_blocking_findings"] += len(matched)
            target["total_blocking_findings"] += len(blocking)
            if not case.expected_findings:
                target["clean_cases_scored"] += 1
                if blocking:
                    target["clean_false_alarms"] += 1
        case_details.append({
            "case_id": case.id,
            "task_family": case.task_family,
            "status": "done",
            "expected": len(case.expected_findings),
            "blocking_returned": len(blocking),
            "matched": matched,
        })

    return {
        "overall": _finalize_bucket(overall),
        "by_task_family": {family: _finalize_bucket(bucket) for family, bucket in sorted(by_family.items())},
        "cases": case_details,
    }


def _attested(seat: SeatConfig, record: Mapping[str, Any]) -> bool:
    if seat.agent in STREAM_ATTESTED_AGENTS:
        if record.get("resolved_model_known") is not True:
            return False
        reported = record.get("resolved_model")
        if seat.agent == "cursor":
            reported = canonical_cursor_model(reported)
        return bool(reported == seat.attested_model)
    return bool(record.get("model") == seat.attested_model)


def _parse_review_reply(text: str) -> dict[str, Any] | None:
    try:
        payload = parse_reviewer_json(text)
        verdict, _evidence = checked_findings_payload(payload)
    except (ContractError, ValueError, TypeError, RecursionError):
        return None
    if verdict not in ("APPROVED", "CHANGES_REQUESTED") or declares_incomplete_review(text, findings_payloads=(payload,)):
        return None
    return payload


def dispatch_argv(
    seat: SeatConfig, case: PlantedCase, brief_path: Path, task_id: str, *, hard_timeout: int
) -> list[str]:
    profile = "infra" if case.task_family == "infra" else "code"
    return [
        "dispatch",
        "--agent", seat.agent,
        "--model", seat.model,
        "--effort", seat.effort,
        "--mode", "read-only",
        "--worktree",
        "--repo", "machinery",
        "--task-id", task_id,
        "--prompt-file", str(brief_path),
        "--review-profile", profile,
        "--risk", case.risk,
        "--require-review-verdict",
        "--hard-timeout", str(hard_timeout),
    ]


class _Dispatcher:
    def __init__(self, python: str) -> None:
        self.python = python

    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        proc: subprocess.CompletedProcess[str] = github_client.run(
            [self.python, "-m", "lu_machinery.dispatch", *args], capture_output=True, text=True, check=False
        )
        return proc

    def run_case(self, argv: list[str], task_id: str, hard_timeout: int) -> tuple[dict[str, Any], str]:
        started = self._cli(*argv)
        lines = started.stdout.split()
        if started.returncode != 0 or len(lines) < 2 or lines[0] != task_id:
            return {"status": "failed", "error": (started.stderr.strip() or started.stdout.strip())[-500:]}, ""
        nonce = lines[1]
        wait_cap = max(hard_timeout + 120, 300)
        wait_proc = self._cli("wait", task_id, "--run-nonce", nonce, "--timeout", str(wait_cap))
        if wait_proc.returncode not in (0, 1):
            return {"status": "failed", "error": f"wait exited {wait_proc.returncode}"}, ""
        status_proc = self._cli("status", task_id, "--run-nonce", nonce)
        try:
            record = json_depth.loads(status_proc.stdout, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            return {"status": "failed", "error": "unparseable status JSON"}, ""
        if not isinstance(record, dict):
            return {"status": "failed", "error": "malformed status record"}, ""
        text = ""
        result_file = record.get("result_file")
        if isinstance(result_file, str) and result_file:
            try:
                text = Path(result_file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
        return record, text


def run_seat(
    seat: SeatConfig,
    cases: Sequence[PlantedCase],
    *,
    out_dir: Path,
    run_label: str,
    python: str = ".venv/bin/python",
    hard_timeout: int = 600,
    runner: Callable[[list[str], str, int], tuple[dict[str, Any], str]] | None = None,
) -> list[dict[str, Any]]:
    """Dispatch each unfinished case to ``seat``, appending results to ``out_dir/results.jsonl``."""
    briefs_dir = out_dir / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "results.jsonl"
    existing_rows: list[dict[str, Any]] = []
    if results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                existing_rows.append(json_depth.loads(line, max_depth=_JSON_MAX_DEPTH))
    done_ids = {row["case_id"] for row in existing_rows if row.get("status") == "done"}
    execute_fn = runner or _Dispatcher(python).run_case

    rows = list(existing_rows)
    for case in cases:
        if case.id in done_ids:
            continue
        attempt_n = sum(1 for r in rows if r.get("case_id") == case.id) + 1
        task_id = f"pdef-{run_label}-{seat.seat}-{case.id}-a{attempt_n}"
        brief_path = briefs_dir / f"{task_id}.md"
        brief_path.write_text(review_brief(case), encoding="utf-8")
        argv = dispatch_argv(seat, case, brief_path, task_id, hard_timeout=hard_timeout)
        record, text = execute_fn(argv, task_id, hard_timeout)
        row: dict[str, Any] = {
            "seat": seat.seat,
            "model": seat.catalog_model,
            "agent": seat.agent,
            "case_id": case.id,
            "task_family": case.task_family,
            "task_id": task_id,
            "task_status": record.get("status"),
            "attested_model": record.get("resolved_model") or record.get("model"),
        }
        if record.get("status") != "done" or not text:
            row["status"] = "failed"
            row["error"] = record.get("error") or "empty or non-done result"
        elif not _attested(seat, record):
            row["status"] = "unattested"
            row["error"] = f"expected attested model {seat.attested_model!r}"
        else:
            parsed = _parse_review_reply(text)
            if parsed is None:
                row["status"] = "unparsed"
                row["error"] = "reply did not validate against code-review-findings.v1"
            else:
                row["status"] = "done"
                row["correctness"] = parsed["overall"]["correctness"]
                row["findings"] = parsed["findings"]
        with results_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        rows.append(row)
    return rows


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.review.planted_defects",
        description=(
            "Score one catalog-resolved reviewer seat against the self-contained planted-defect diff set (#1667).\n"
            "Use --dry-run to inspect planned dispatches without running paid seats, or --score-results to score an "
            "existing results.jsonl offline."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.review.planted_defects --seat sol --dry-run\n"
            "  .venv/bin/python -m lu_machinery.review.planted_defects --seat neon --run-label r1 --out /tmp/pdef-neon\n"
            "  .venv/bin/python -m lu_machinery.review.planted_defects --score-results /tmp/pdef-neon/results.jsonl\n\n"
            "Outputs: under --out, writes briefs/<task-id>.md, results.jsonl, and summary.json, and prints summary JSON "
            "to stdout.\n"
            "Exit codes: 0 done (or dry-run valid); 1 one or more cases failed/unparsed/unattested; "
            "2 invalid arguments, seat, or cases file.\n"
            "Related: lu_machinery/review/planted_defects/cases.yaml, lu_machinery/config/model_catalog.yaml, #1667"
        ),
    )
    parser.add_argument(
        "--seat",
        help="Reviewer seat alias (sol, opus, sonnet, neon, grok) or active catalog model ID (required unless --score-results).",
    )
    parser.add_argument(
        "--effort",
        default="high",
        help="Reviewer effort passed to lu_machinery.dispatch (default: high).",
    )
    parser.add_argument(
        "--task-family",
        action="append",
        dest="task_families",
        choices=TASK_FAMILIES,
        help="Filter cases to one or more task families: code, infra, security (default: all).",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=None,
        help=f"Path to planted-defect cases YAML (default: {CASES_PATH.name} in package).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for briefs/, results.jsonl, and summary.json (required for live runs).",
    )
    parser.add_argument(
        "--run-label",
        default=dt.datetime.now(dt.UTC).strftime("%Y%m%d"),
        help="Unique run label embedded in dispatch task IDs (default: UTC YYYYMMDD).",
    )
    parser.add_argument(
        "--python",
        default=".venv/bin/python",
        help="Project interpreter used to invoke lu_machinery.dispatch (default: .venv/bin/python).",
    )
    parser.add_argument(
        "--hard-timeout",
        type=int,
        default=600,
        help="Per-case dispatch hard timeout in seconds (default: 600).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the set and seat and print planned dispatch commands; launch no paid seats.",
    )
    parser.add_argument(
        "--score-results",
        type=Path,
        default=None,
        help="Score an existing results.jsonl file offline and print summary JSON without dispatching.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.hard_timeout < 30:
        print("[planted-defects] refused: --hard-timeout must be at least 30 seconds", file=sys.stderr)
        return 2
    if not _RUN_LABEL_RE.fullmatch(args.run_label):
        print(f"[planted-defects] refused: invalid --run-label {args.run_label!r}", file=sys.stderr)
        return 2
    try:
        cases, digest = load_cases(args.cases, task_families=args.task_families)
    except PlantedDefectError as exc:
        print(f"[planted-defects] refused: {exc}", file=sys.stderr)
        return 2

    if args.score_results is not None:
        try:
            raw_lines = args.score_results.read_text(encoding="utf-8").splitlines()
            rows = [json_depth.loads(line, max_depth=_JSON_MAX_DEPTH) for line in raw_lines if line.strip()]
        except (OSError, ValueError, RecursionError) as exc:
            print(f"[planted-defects] refused: cannot read results file: {exc}", file=sys.stderr)
            return 2
        if not all(isinstance(row, Mapping) for row in rows):
            print("[planted-defects] refused: every results line must be a JSON object", file=sys.stderr)
            return 2
        scores = score_results(cases, rows)
        summary = {"cases_sha256": digest, "scores": scores}
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0 if scores["overall"]["unknown_count"] == 0 else 1

    if not args.seat:
        print("[planted-defects] refused: --seat is required unless --score-results is given", file=sys.stderr)
        return 2
    try:
        seat = resolve_seat(args.seat, effort=args.effort)
    except PlantedDefectError as exc:
        print(f"[planted-defects] refused: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        planned = []
        for case in cases:
            task_id = f"pdef-{args.run_label}-{seat.seat}-{case.id}-a1"
            brief = Path("<out>/briefs") / f"{task_id}.md"
            cmd = [args.python, "-m", "lu_machinery.dispatch", *dispatch_argv(seat, case, brief, task_id, hard_timeout=args.hard_timeout)]
            planned.append({
                "case_id": case.id,
                "task_family": case.task_family,
                "expected_defects": len(case.expected_findings),
                "command": shlex.join(cmd),
            })
        payload = {
            "dry_run": True,
            "cases_sha256": digest,
            "seat": {
                "seat": seat.seat,
                "catalog_model": seat.catalog_model,
                "agent": seat.agent,
                "model": seat.model,
                "attested_model": seat.attested_model,
                "family": seat.family,
                "effort": seat.effort,
            },
            "cases_total": len(cases),
            "defects_total": sum(len(c.expected_findings) for c in cases),
            "clean_controls": sum(1 for c in cases if not c.expected_findings),
            "planned": planned,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if args.out is None:
        print("[planted-defects] refused: --out is required for live runs", file=sys.stderr)
        return 2

    out_dir = args.out.expanduser().resolve()
    rows = run_seat(
        seat,
        cases,
        out_dir=out_dir,
        run_label=args.run_label,
        python=args.python,
        hard_timeout=args.hard_timeout,
    )
    scores = score_results(cases, rows)
    summary = {
        "cases_sha256": digest,
        "seat": {
            "seat": seat.seat,
            "catalog_model": seat.catalog_model,
            "agent": seat.agent,
            "model": seat.model,
            "attested_model": seat.attested_model,
            "family": seat.family,
            "effort": seat.effort,
        },
        "scores": scores,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if scores["overall"]["unknown_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
