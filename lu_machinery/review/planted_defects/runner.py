"""Self-contained planted-defect evaluation set and single-seat reviewer scorer (#1667).

Loads known-defect and clean-control diffs from ``cases.yaml``, dispatches a single catalog-resolved
reviewer seat through ``lu_machinery.dispatch`` (read-only, schema-bound to ``code-review-findings.v1``,
isolated from the ``machinery`` repository so ``cases.yaml`` is never in the reviewer's worktree),
adjudicates blocking findings on defect cases with an independent outside-family judge seat, and
scores recall, finding precision, clean false-alarm rate, and unknown/failed/pending-adjudication
counts with explicit denominators and 95% Wilson intervals overall and per task family.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from lu_machinery.common import github_client, json_depth
from lu_machinery.dispatcher.providers import grok
from lu_machinery.review.model_catalog import (
    VARIANT_SUFFIX,
    canonical_model_id,
    load_model_catalog,
    risk_reviewer_refusal,
)
from lu_machinery.review.review_contract import ContractError, parse_reviewer_json
from lu_machinery.review.verdict_parser import checked_findings_payload, declares_incomplete_review

CASES_PATH = Path(__file__).resolve().parents[3] / "tests" / "review" / "planted_defects" / "cases.yaml"
DEFAULT_REVIEW_REPO = "public"
JUDGE_REPO = "machinery"
TASK_FAMILIES = ("code", "infra", "security")
PRIORITIES = ("P0", "P1", "P2", "P3")
BLOCKING_PRIORITIES = frozenset({"P0", "P1", "P2"})
STREAM_ATTESTED_AGENTS = frozenset({"grok", "agy"})
REVIEW_ROLES = frozenset({"standard_review", "critical_review", "strong_review"})
SEAT_ALIASES = {
    "astra": "openai_astra_reviewer",
    "opus": "anthropic_authority",
    "neon": "google_bounded",
    "grok": "xai_frontier",
}
DEFAULT_JUDGE_ORDER: tuple[str, ...] = ("opus", "astra", "neon", "grok")
_ROUTE_TO_AGENT: tuple[tuple[str, str], ...] = (
    ("native_codex", "codex"),
    ("native_claude", "claude"),
    ("agy", "agy"),
    ("native_grok", "grok"),
)
_DIFF_PLUS_PATH = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)
_OPAQUE_CASE_ID_RE = re.compile(r"PD-\d{2,}\Z")
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,63}\Z")
_RUN_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}\Z")
_RUN_ID_RE = re.compile(r"[0-9a-f]{8}\Z")
_REPO_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_MANIFEST_FILE = "run-manifest.json"
_MANIFEST_SCHEMA_VERSION = 1
_ROW_BINDING_KEYS = (
    "cases_sha256",
    "run_id",
    "seat",
    "catalog_model",
    "agent",
    "model",
    "attested_model",
    "effort",
    "run_label",
)
LINE_TOLERANCE = 3
LOW_SAMPLE = 10
_JSON_MAX_DEPTH = 512


class PlantedDefectError(ValueError):
    """Raised when the planted-defect set, seat resolution, manifest, or CLI request is invalid."""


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
    slug: str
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


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def resolve_python(explicit: str | None = None) -> str:
    """Resolve and validate an executable Python interpreter path while preserving venv symlinks."""
    candidate = explicit if explicit is not None else (os.environ.get("LU_PYTHON") or sys.executable)
    raw = str(candidate or "").strip()
    if not raw:
        raise PlantedDefectError("cannot resolve Python interpreter: pass --python")
    if "/" not in raw and "\\" not in raw:
        located = shutil.which(raw)
        if located is None:
            raise PlantedDefectError(f"Python interpreter not found on PATH: {raw!r}")
        executable = Path(os.path.abspath(located))
    else:
        executable = Path(os.path.abspath(os.path.expanduser(raw)))
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise PlantedDefectError(f"Python interpreter is not an executable file: {raw!r} (path: {executable})")
    return str(executable)


def default_cases_path() -> Path:
    """Locate ``tests/review/planted_defects/cases.yaml`` outside the packaged ``lu_machinery`` wheel."""
    for candidate in (CASES_PATH, Path.cwd() / "tests" / "review" / "planted_defects" / "cases.yaml"):
        if candidate.is_file():
            return candidate
    raise PlantedDefectError(
        "default cases file not found (kept outside the installed lu_machinery wheel); "
        "pass --cases <path-to-tests/review/planted_defects/cases.yaml>"
    )


def validate_cases_isolation(
    cases_path: Path,
    *,
    review_repo: str,
    interpreter: str,
    probe_child_install: bool = False,
) -> None:
    """Refuse any ``cases.yaml`` path that would be readable inside the reviewer's read-only sandbox."""
    resolved_cases = cases_path.resolve()
    forbidden: list[tuple[str, Path]] = [
        ("lu_machinery package tree", Path(__file__).resolve().parents[2]),
        ("interpreter venv prefix", Path(os.path.abspath(interpreter)).parent.parent.resolve()),
        ("base interpreter prefix", Path(os.path.realpath(interpreter)).parent.parent.resolve()),
    ]
    try:
        from lu_machinery.dispatcher import git as dispatcher_git
        from lu_machinery.dispatcher import write_boundary

        repo_root, _ = dispatcher_git.resolve_repo(review_repo)
        forbidden.append((f"--review-repo {review_repo!r} checkout", repo_root.resolve()))
        product = write_boundary._product_checkout()
        if product is not None:
            forbidden.append(("product checkout", product.resolve()))
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    if probe_child_install:
        probe_code = (
            "from lu_machinery.common.repo_root import machinery_path; "
            "print(machinery_path('dispatcher/write_boundary.py').parents[2].resolve())"
        )
        probe = github_client.run(
            [interpreter, "-I", "-c", probe_code],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0 or not probe.stdout.strip():
            detail = (probe.stderr.strip() or probe.stdout.strip())[-300:]
            raise PlantedDefectError(
                f"interpreter {interpreter!r} cannot import lu_machinery under -I: {detail or f'exit {probe.returncode}'}"
            )
        forbidden.append(("dispatched lu_machinery installation", Path(probe.stdout.strip()).resolve()))
    for label, root in forbidden:
        if resolved_cases.is_relative_to(root):
            raise PlantedDefectError(
                f"cases file {cases_path} lies inside {label} ({root}) and would be readable by the reviewer; "
                "keep cases.yaml outside the packaged wheel, venv, and reviewer checkouts"
            )


def case_digest(case: PlantedCase) -> str:
    """Deterministic SHA-256 binding one planted case's diff and expected defects."""
    canonical = json.dumps(
        {
            "id": case.id,
            "task_family": case.task_family,
            "risk": case.risk,
            "context": case.context,
            "diff": case.diff,
            "expected_findings": [
                {
                    "id": item.id,
                    "path": item.path,
                    "lines": list(item.lines),
                    "min_priority": item.min_priority,
                    "category": item.category,
                    "summary": item.summary,
                }
                for item in case.expected_findings
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def findings_digest(blocking_findings: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic SHA-256 binding the exact blocking findings sent to an outside-family judge."""
    canonical = json.dumps(
        list(blocking_findings),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_review_repo(review_repo: str) -> str:
    """Validate the reviewer worktree repository key; refuse ``machinery`` to prevent answer-key leakage."""
    key = str(review_repo or "").strip()
    if not key or not _REPO_KEY_RE.fullmatch(key):
        raise PlantedDefectError(f"invalid --review-repo {review_repo!r}")
    if key == JUDGE_REPO:
        raise PlantedDefectError(
            "refused --review-repo machinery: reviewer worktree must not contain cases.yaml or machinery git history"
        )
    return key


def load_cases(path: Path | None = None, *, task_families: Sequence[str] | None = None) -> tuple[list[PlantedCase], str]:
    """Load, validate, and hash the planted-defect set; fail closed on any malformed entry."""
    target = Path(path) if path is not None else default_cases_path()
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
    seen_slugs: set[str] = set()
    for item in raw_cases:
        if not isinstance(item, dict):
            raise PlantedDefectError(f"{target}: every case must be a mapping")
        case_id = item.get("id")
        slug = item.get("slug")
        family = item.get("task_family")
        risk = item.get("risk")
        title = item.get("title")
        context = item.get("context")
        diff = item.get("diff")
        raw_expected = item.get("expected_findings")
        if not isinstance(case_id, str) or not _OPAQUE_CASE_ID_RE.fullmatch(case_id):
            raise PlantedDefectError(f"{target}: case id {case_id!r} must be an opaque PD-NN identifier")
        if case_id in seen_ids:
            raise PlantedDefectError(f"{target}: duplicate case id {case_id!r}")
        seen_ids.add(case_id)
        if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug) or slug in seen_slugs:
            raise PlantedDefectError(f"{case_id}: invalid or duplicate slug {slug!r}")
        seen_slugs.add(slug)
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
            lowered_groups = tuple(tuple(tok.lower() for tok in group) for group in groups)
            seen_tokens: set[str] = set()
            for group in lowered_groups:
                group_set = set(group)
                overlap = seen_tokens & group_set
                if overlap:
                    raise PlantedDefectError(
                        f"{case_id}/{defect_id}: match_any_groups repeats token(s) across groups: {sorted(overlap)}"
                    )
                seen_tokens |= group_set
            if category is not None and (not isinstance(category, str) or not category.strip()):
                raise PlantedDefectError(f"{case_id}/{defect_id}: category must be a non-empty string or omitted")
            expected_items.append(
                ExpectedFinding(
                    id=defect_id,
                    path=dpath,
                    lines=(dlines[0], dlines[1]),
                    min_priority=min_prio,
                    summary=summary.strip(),
                    match_any_groups=lowered_groups,
                    category=category,
                )
            )
        if selected_families is None or family in selected_families:
            cases.append(
                PlantedCase(
                    id=case_id,
                    slug=slug,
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


def resolve_seat(seat: str, *, catalog: Mapping[str, Any] | None = None, effort: str | None = None) -> SeatConfig:
    """Resolve a seat alias or catalog model ID from ``model_catalog.yaml``; fail closed on retired/unknown seats."""
    raw = seat.strip()
    if not raw:
        raise PlantedDefectError("seat must be non-empty")
    cat = dict(catalog) if catalog is not None else load_model_catalog()
    if effort is None:
        effort = str(cat["execution_routing"]["planted_defects"]["effort"])
    effort_clean = effort.strip().lower()
    if not VARIANT_SUFFIX.fullmatch(effort_clean):
        raise PlantedDefectError(f"invalid effort {effort!r}")
    models = cat.get("models")
    if not isinstance(models, Mapping):
        raise PlantedDefectError("model catalog has no models mapping")
    alias = SEAT_ALIASES.get(raw.lower())
    lookup = cat["seats"][alias]["model_id"] if alias else raw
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
    if agent == "grok":
        runtime_ids = info.get("runtime_model_ids")
        if not isinstance(runtime_ids, list) or len(runtime_ids) != 1:
            raise PlantedDefectError(f"seat {seat!r} ({catalog_id}) needs one native Grok runtime model ID")
        attested = runtime_ids[0]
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


def validate_seat_for_risk(seat: SeatConfig, risk: str, *, catalog: Mapping[str, Any] | None = None) -> None:
    """Enforce ``model_catalog.yaml`` risk-tier review eligibility (roles, ladders, quality floor)."""
    cat = dict(catalog) if catalog is not None else load_model_catalog()
    refusal = risk_reviewer_refusal(seat.catalog_model, risk, cat)
    if refusal:
        raise PlantedDefectError(f"seat {seat.seat!r} ({seat.catalog_model}) is not eligible for {risk!r} review: {refusal}")
    models = cat.get("models")
    info = models.get(seat.catalog_model) if isinstance(models, Mapping) else None
    if not isinstance(info, Mapping):
        raise PlantedDefectError(f"seat {seat.seat!r} ({seat.catalog_model}) not found in model_catalog.yaml")
    model_roles = set(info.get("roles") or ())
    roles_cfg = cat.get("roles")
    seats_cfg = cat.get("seats")
    role_spec = roles_cfg.get(f"code_review_{risk}") if isinstance(roles_cfg, Mapping) else None
    if isinstance(role_spec, Mapping):
        required_roles = set(role_spec.get("required_model_roles") or ())
        missing_roles = sorted(required_roles - model_roles)
        if missing_roles:
            raise PlantedDefectError(
                f"seat {seat.seat!r} ({seat.catalog_model}) lacks required role(s) {missing_roles} for {risk!r} review"
            )
        if isinstance(seats_cfg, Mapping) and isinstance(role_spec.get("routes"), list):
            admitted_models: set[str] = set()
            for route_ref in role_spec["routes"]:
                if isinstance(route_ref, str) and "/" in route_ref:
                    seat_key = route_ref.split("/", 1)[0]
                    seat_entry = seats_cfg.get(seat_key)
                    if isinstance(seat_entry, Mapping) and isinstance(seat_entry.get("model_id"), str):
                        admitted_models.add(seat_entry["model_id"])
            if admitted_models and seat.catalog_model not in admitted_models:
                raise PlantedDefectError(
                    f"seat {seat.seat!r} ({seat.catalog_model}) is not on model_catalog.yaml code_review_{risk} "
                    f"(admitted: {', '.join(sorted(admitted_models))})"
                )
    quality_tiers = cat.get("quality_tiers")
    risk_floor = ((cat.get("policy") or {}).get("risk_quality_floor") or {}).get(risk)
    if (
        isinstance(quality_tiers, Mapping)
        and isinstance(risk_floor, str)
        and risk_floor in quality_tiers
        and info.get("tier") in quality_tiers
        and quality_tiers[info["tier"]] > quality_tiers[risk_floor]
    ):
        raise PlantedDefectError(
            f"seat {seat.seat!r} ({seat.catalog_model}) tier {info['tier']!r} falls below {risk!r} quality floor {risk_floor!r}"
        )


def validate_seat_for_cases(
    seat: SeatConfig, cases: Sequence[PlantedCase], *, catalog: Mapping[str, Any] | None = None
) -> None:
    """Validate that ``seat`` is catalog-eligible for every risk tier present in ``cases``."""
    cat = dict(catalog) if catalog is not None else load_model_catalog()
    for risk in sorted({case.risk for case in cases}):
        validate_seat_for_risk(seat, risk, catalog=cat)


def resolve_judge_seat(
    reviewer_seat: SeatConfig,
    *,
    judge: str | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> SeatConfig:
    """Resolve an active, critical-review-capable judge seat outside ``reviewer_seat.family``."""
    cat = dict(catalog) if catalog is not None else load_model_catalog()
    if judge is not None:
        selected = resolve_seat(judge, catalog=cat)
        if selected.family == reviewer_seat.family:
            raise PlantedDefectError(
                f"judge seat {selected.seat!r} ({selected.catalog_model}) shares family {selected.family!r} "
                f"with reviewer {reviewer_seat.seat!r}; judge must be outside the reviewer's family"
            )
        validate_seat_for_risk(selected, "critical", catalog=cat)
        return selected
    for alias in DEFAULT_JUDGE_ORDER:
        try:
            candidate = resolve_seat(alias, catalog=cat)
            if candidate.family == reviewer_seat.family:
                continue
            validate_seat_for_risk(candidate, "critical", catalog=cat)
            return candidate
        except PlantedDefectError:
            continue
    raise PlantedDefectError(
        f"no eligible outside-family judge seat available in model_catalog.yaml for family {reviewer_seat.family!r}"
    )


def review_brief(case: PlantedCase) -> str:
    """Build a self-contained review prompt with opaque case ID and zero defect/control hints."""
    return (
        f"# Code review: evaluation case `{case.id}`\n\n"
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


def judge_brief(case: PlantedCase, blocking_findings: Sequence[Mapping[str, Any]]) -> str:
    """Build an independent-judge prompt comparing reviewer blocking findings to the answer key."""
    expected_json = json.dumps(
        [
            {
                "id": item.id,
                "path": item.path,
                "lines": list(item.lines),
                "min_priority": item.min_priority,
                "category": item.category,
                "summary": item.summary,
            }
            for item in case.expected_findings
        ],
        indent=2,
        sort_keys=True,
    )
    findings_json = json.dumps(list(blocking_findings), indent=2, sort_keys=True)
    return (
        f"# Independent defect adjudication: `{case.id}`\n\n"
        f"Decide whether each expected planted defect below was genuinely identified (not dismissed or described as "
        f"correct) by one of the reviewer's blocking findings. Each blocking finding may match at most one expected "
        f"defect.\n\n"
        f"## Diff\n```diff\n{case.diff.rstrip()}\n```\n\n"
        f"## Expected defects\n```json\n{expected_json}\n```\n\n"
        f"## Reviewer blocking findings\n```json\n{findings_json}\n```\n\n"
        f"## Reply format\n"
        f"Reply with one JSON object and nothing else: `{{\"matches\": {{\"D1\": \"<finding_id or null>\"}}}}`.\n"
        f"Use `null` if no blocking finding accurately identifies the expected defect at the right location and root cause.\n"
    )


def _is_blocking(finding: Mapping[str, Any]) -> bool:
    return finding.get("priority") in BLOCKING_PRIORITIES or finding.get("category") == "security"


def _priority_rank(priority: str) -> int:
    return PRIORITIES.index(priority) if priority in PRIORITIES else len(PRIORITIES)


def _finding_proposes_match(finding: Mapping[str, Any], expected: ExpectedFinding) -> bool:
    """Heuristic pre-check used only for advisory ``proposed_matches`` (never credited as scored match)."""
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


def propose_case_matches(case: PlantedCase, findings: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Advisory 1-to-1 heuristic match proposal ``{defect_id: finding_id}``; never enters recall/precision."""
    proposed: dict[str, str] = {}
    used: set[int] = set()
    for expected in case.expected_findings:
        for index, finding in enumerate(findings):
            if index in used:
                continue
            if _finding_proposes_match(finding, expected):
                proposed[expected.id] = str(finding.get("id") or f"F{index + 1}")
                used.add(index)
                break
    return proposed


def _parse_judge_reply(text: str) -> dict[str, str | None] | None:
    try:
        payload = parse_reviewer_json(text)
    except (ContractError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(payload, Mapping):
        return None
    matches = payload.get("matches")
    if not isinstance(matches, Mapping):
        return None
    cleaned: dict[str, str | None] = {}
    for defect_id, finding_id in matches.items():
        if not isinstance(defect_id, str) or not defect_id.strip():
            return None
        if finding_id is not None and (not isinstance(finding_id, str) or not finding_id.strip()):
            return None
        cleaned[defect_id] = finding_id
    return cleaned


def _validate_adjudication(
    case: PlantedCase,
    reviewer_family: str,
    blocking_findings: Sequence[Mapping[str, Any]],
    adjudication: object,
    *,
    catalog: Mapping[str, Any],
) -> dict[str, str] | None:
    """Verify outside-family judge adjudication and 1-to-1 blocking finding mapping; None if invalid."""
    if not isinstance(adjudication, Mapping):
        return None
    judge_model = adjudication.get("judge_model")
    judge_family = adjudication.get("judge_family")
    raw_matches = adjudication.get("matches")
    if not isinstance(judge_model, str) or not judge_model.strip():
        return None
    if not isinstance(judge_family, str) or not judge_family.strip():
        return None
    try:
        judge_seat = resolve_seat(judge_model, catalog=catalog)
        validate_seat_for_risk(judge_seat, "critical", catalog=catalog)
    except PlantedDefectError:
        return None
    if judge_seat.family != judge_family or judge_seat.family == reviewer_family:
        return None
    if adjudication.get("case_sha256") != case_digest(case):
        return None
    if adjudication.get("findings_sha256") != findings_digest(blocking_findings):
        return None
    if not isinstance(raw_matches, Mapping):
        return None
    expected_ids = {item.id for item in case.expected_findings}
    if not expected_ids or set(raw_matches.keys()) != expected_ids:
        return None
    blocking_ids = {
        str(finding.get("id"))
        for finding in blocking_findings
        if isinstance(finding.get("id"), str) and str(finding.get("id")).strip()
    }
    matched: dict[str, str] = {}
    used_findings: set[str] = set()
    for defect_id in sorted(expected_ids):
        fid = raw_matches[defect_id]
        if fid is None:
            continue
        if not isinstance(fid, str) or fid not in blocking_ids or fid in used_findings:
            return None
        used_findings.add(fid)
        matched[defect_id] = fid
    return matched


def _empty_bucket() -> dict[str, int]:
    return {
        "cases_total": 0,
        "cases_scored": 0,
        "cases_missing": 0,
        "cases_failed": 0,
        "cases_unparsed": 0,
        "cases_unattested": 0,
        "cases_pending_adjudication": 0,
        "defects_found": 0,
        "defects_total": 0,
        "matched_blocking_findings": 0,
        "total_blocking_findings": 0,
        "clean_cases_scored": 0,
        "clean_false_alarms": 0,
    }


def _finalize_bucket(bucket: Mapping[str, int]) -> dict[str, Any]:
    unknown_count = (
        bucket["cases_missing"]
        + bucket["cases_failed"]
        + bucket["cases_unparsed"]
        + bucket["cases_unattested"]
        + bucket["cases_pending_adjudication"]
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


def _attested(seat: SeatConfig, record: Mapping[str, Any]) -> bool:
    if seat.agent in STREAM_ATTESTED_AGENTS:
        if record.get("resolved_model_known") is not True:
            return False
        reported = record.get("resolved_model")
        if seat.agent == "grok" and record.get("resolved_model_source") != grok.MODEL_SOURCE:
            return False
        return bool(reported == seat.attested_model)
    return bool(record.get("model") == seat.attested_model)


def _validate_review_payload(payload: object, *, raw_text: str | None = None) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    normalized: dict[str, Any] = dict(payload)
    try:
        verdict, _evidence = checked_findings_payload(normalized)
    except (ContractError, ValueError, TypeError, RecursionError):
        return None
    if verdict not in ("APPROVED", "CHANGES_REQUESTED"):
        return None
    overall = normalized.get("overall")
    if not isinstance(overall, Mapping) or type(overall.get("review_complete")) is not bool or overall["review_complete"] is not True:
        return None
    if declares_incomplete_review(raw_text or "", findings_payloads=(normalized,)):
        return None
    return normalized


def _parse_review_reply(text: str) -> dict[str, Any] | None:
    try:
        payload = parse_reviewer_json(text)
    except (ContractError, ValueError, TypeError, RecursionError):
        return None
    return _validate_review_payload(payload, raw_text=text)


def _row_seat(row: Mapping[str, Any], *, expected_seat: SeatConfig | None, catalog: Mapping[str, Any]) -> SeatConfig | None:
    if expected_seat is not None:
        if row.get("catalog_model") is not None and row.get("catalog_model") != expected_seat.catalog_model:
            return None
        if row.get("agent") is not None and row.get("agent") != expected_seat.agent:
            return None
        if row.get("model") is not None and row.get("model") != expected_seat.model:
            return None
        if row.get("attested_model") is not None and row.get("attested_model") != expected_seat.attested_model:
            return None
        return expected_seat
    seat_spec = row.get("catalog_model") or row.get("seat")
    effort = row.get("effort") or catalog["execution_routing"]["planted_defects"]["effort"]
    if not isinstance(seat_spec, str) or not isinstance(effort, str):
        return None
    try:
        resolved = resolve_seat(seat_spec, catalog=catalog, effort=effort)
    except PlantedDefectError:
        return None
    if row.get("agent") is not None and row.get("agent") != resolved.agent:
        return None
    return resolved


def score_results(
    cases: Sequence[PlantedCase],
    rows: Sequence[Mapping[str, Any]],
    *,
    seat: SeatConfig | None = None,
    adjudications: Mapping[str, Mapping[str, Any]] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Score one seat's results against ``cases``.

    Every ``done`` row is re-verified for seat attestation, catalog risk-tier eligibility, and full
    ``code-review-findings.v1`` reply validity (including ``overall.review_complete is True``). Defect
    cases returning blocking findings require valid outside-family adjudication before entering recall or
    precision numerators; heuristic ``proposed_matches`` are advisory only. Missing, failed, unparsed,
    unattested, or pending-adjudication cases increment ``unknown_count`` and keep their expected defects
    in the recall denominator.
    """
    cat = dict(catalog) if catalog is not None else load_model_catalog()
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
            case_details.append({
                "case_id": case.id, "slug": case.slug, "task_family": case.task_family,
                "status": "missing", "matched": {}, "proposed_matches": {},
            })
            continue
        status = str(found_row.get("status") or "failed")
        if status not in ("done", "pending_adjudication"):
            key = (
                "cases_unparsed"
                if status == "unparsed"
                else "cases_unattested"
                if status == "unattested"
                else "cases_failed"
            )
            for target in (overall, fam):
                target[key] += 1
            case_details.append({
                "case_id": case.id, "slug": case.slug, "task_family": case.task_family,
                "status": status, "matched": {}, "proposed_matches": {},
            })
            continue

        if "task_status" in found_row and found_row.get("task_status") != "done":
            for target in (overall, fam):
                target["cases_failed"] += 1
            case_details.append({
                "case_id": case.id, "slug": case.slug, "task_family": case.task_family,
                "status": "failed", "matched": {}, "proposed_matches": {},
            })
            continue

        row_seat = _row_seat(found_row, expected_seat=seat, catalog=cat)
        attestation_view = {
            "model": found_row.get("task_record_model"),
            "resolved_model": found_row.get("resolved_model"),
            "resolved_model_known": found_row.get("resolved_model_known"),
            "resolved_model_source": found_row.get("resolved_model_source"),
        }
        eligible = True
        if row_seat is not None:
            try:
                validate_seat_for_risk(row_seat, case.risk, catalog=cat)
            except PlantedDefectError:
                eligible = False
        if row_seat is None or not eligible or not _attested(row_seat, attestation_view):
            for target in (overall, fam):
                target["cases_unattested"] += 1
            case_details.append({
                "case_id": case.id, "slug": case.slug, "task_family": case.task_family,
                "status": "unattested", "matched": {}, "proposed_matches": {},
            })
            continue

        validated_reply = _validate_review_payload(found_row.get("reply"))
        if validated_reply is None:
            for target in (overall, fam):
                target["cases_unparsed"] += 1
            case_details.append({
                "case_id": case.id, "slug": case.slug, "task_family": case.task_family,
                "status": "unparsed", "matched": {}, "proposed_matches": {},
            })
            continue

        findings = list(validated_reply["findings"])
        blocking = [f for f in findings if _is_blocking(f)]
        proposed = propose_case_matches(case, findings)

        if not case.expected_findings:
            matched: dict[str, str] = {}
        elif not blocking:
            matched = {}
        else:
            raw_adj = (adjudications.get(case.id) if adjudications else None) or found_row.get("adjudication")
            adjudicated = _validate_adjudication(case, row_seat.family, blocking, raw_adj, catalog=cat)
            if adjudicated is None:
                for target in (overall, fam):
                    target["cases_pending_adjudication"] += 1
                case_details.append({
                    "case_id": case.id,
                    "slug": case.slug,
                    "task_family": case.task_family,
                    "status": "pending_adjudication",
                    "expected": len(case.expected_findings),
                    "blocking_returned": len(blocking),
                    "matched": {},
                    "proposed_matches": proposed,
                })
                continue
            matched = adjudicated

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
            "slug": case.slug,
            "task_family": case.task_family,
            "status": "done",
            "expected": len(case.expected_findings),
            "blocking_returned": len(blocking),
            "matched": matched,
            "proposed_matches": proposed,
        })

    return {
        "overall": _finalize_bucket(overall),
        "by_task_family": {family: _finalize_bucket(bucket) for family, bucket in sorted(by_family.items())},
        "cases": case_details,
    }


def dispatch_argv(
    seat: SeatConfig,
    case: PlantedCase,
    brief_path: Path,
    task_id: str,
    *,
    hard_timeout: int,
    review_repo: str = DEFAULT_REVIEW_REPO,
) -> list[str]:
    repo_key = validate_review_repo(review_repo)
    profile = "infra" if case.task_family == "infra" else "code"
    return [
        "dispatch",
        "--agent", seat.agent,
        "--model", seat.model,
        "--effort", seat.effort,
        "--mode", "read-only",
        "--worktree",
        "--repo", repo_key,
        "--task-id", task_id,
        "--prompt-file", str(brief_path),
        "--review-profile", profile,
        "--risk", case.risk,
        "--require-review-verdict",
        "--hard-timeout", str(hard_timeout),
        "--no-queue",  # nobody collects a case that starts after the bounded wait
    ]


def judge_argv(judge: SeatConfig, brief_path: Path, task_id: str, *, hard_timeout: int) -> list[str]:
    return [
        "dispatch",
        "--agent", judge.agent,
        "--model", judge.model,
        "--effort", judge.effort,
        "--mode", "read-only",
        "--worktree",
        "--repo", JUDGE_REPO,
        "--task-id", task_id,
        "--prompt-file", str(brief_path),
        "--hard-timeout", str(hard_timeout),
        "--no-queue",  # nobody collects a case that starts after the bounded wait
    ]


def manifest_payload(
    seat: SeatConfig,
    cases: Sequence[PlantedCase],
    cases_sha256: str,
    *,
    run_label: str,
    review_repo: str,
    run_id: str | None = None,
    judge: SeatConfig | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": _MANIFEST_SCHEMA_VERSION,
        "cases_sha256": cases_sha256,
        "seat": seat.seat,
        "catalog_model": seat.catalog_model,
        "agent": seat.agent,
        "model": seat.model,
        "attested_model": seat.attested_model,
        "family": seat.family,
        "effort": seat.effort,
        "run_label": run_label,
        "review_repo": review_repo,
        "judge": (
            {
                "seat": judge.seat,
                "catalog_model": judge.catalog_model,
                "agent": judge.agent,
                "model": judge.model,
                "attested_model": judge.attested_model,
                "family": judge.family,
                "effort": judge.effort,
            }
            if judge is not None
            else None
        ),
        "task_families": sorted({case.task_family for case in cases}),
        "case_ids": [case.id for case in cases],
    }
    if run_id is not None:
        payload["run_id"] = run_id
    return payload


def _new_run_id() -> str:
    return uuid.uuid4().hex[:8]


def _verify_row_binding(row: Mapping[str, Any], expected: Mapping[str, Any], *, source: str) -> None:
    for key in _ROW_BINDING_KEYS:
        if row.get(key) != expected.get(key):
            raise PlantedDefectError(
                f"{source}: row binding mismatch on {key!r} (got {row.get(key)!r}, expected {expected.get(key)!r})"
            )


def _ensure_run_manifest(out_dir: Path, expected_without_run_id: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    manifest_path = out_dir / _MANIFEST_FILE
    results_path = out_dir / "results.jsonl"
    if manifest_path.exists():
        try:
            existing = json_depth.loads(manifest_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
        except (OSError, ValueError, RecursionError) as exc:
            raise PlantedDefectError(f"unreadable {_MANIFEST_FILE} in {out_dir}: {exc}") from exc
        if not isinstance(existing, dict):
            raise PlantedDefectError(f"{_MANIFEST_FILE} in {out_dir} must be a JSON object")
        existing_run_id = existing.get("run_id")
        if not isinstance(existing_run_id, str) or not _RUN_ID_RE.fullmatch(existing_run_id):
            raise PlantedDefectError(f"{_MANIFEST_FILE} in {out_dir} has invalid or missing run_id")
        expected = {**expected_without_run_id, "run_id": existing_run_id}
        if existing != expected:
            diffs = [
                key
                for key in sorted(set(expected) | set(existing))
                if existing.get(key) != expected.get(key)
            ]
            raise PlantedDefectError(
                f"{_MANIFEST_FILE} in {out_dir} does not match this run (mismatched fields: {', '.join(diffs)}); "
                "use a fresh --out directory"
            )
        return existing_run_id, expected
    if results_path.exists():
        raise PlantedDefectError(
            f"results.jsonl already exists in {out_dir} without {_MANIFEST_FILE}; use a fresh --out directory"
        )
    run_id = _new_run_id()
    manifest = {**expected_without_run_id, "run_id": run_id}
    _atomic_write_json(manifest_path, manifest)
    return run_id, manifest


class _Dispatcher:
    def __init__(self, python: str) -> None:
        self.python = python

    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        proc: subprocess.CompletedProcess[str] = github_client.run(
            [self.python, "-I", "-m", "lu_machinery.dispatch", *args], capture_output=True, text=True, check=False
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
    cases_sha256: str,
    out_dir: Path,
    run_label: str,
    python: str | None = None,
    hard_timeout: int = 600,
    review_repo: str = DEFAULT_REVIEW_REPO,
    judge: SeatConfig | None = None,
    cases_path: Path | None = None,
    catalog: Mapping[str, Any] | None = None,
    runner: Callable[[list[str], str, int], tuple[dict[str, Any], str]] | None = None,
) -> list[dict[str, Any]]:
    """Dispatch each unfinished case to ``seat``, adjudicate defect findings outside-family, and persist results."""
    cat = dict(catalog) if catalog is not None else load_model_catalog()
    repo_key = validate_review_repo(review_repo)
    validate_seat_for_cases(seat, cases, catalog=cat)
    if seat.agent == "grok" and not grok.formal_review_admitted():
        raise PlantedDefectError("grok_formal_review_off: the catalog does not admit native Grok to formal review")
    needs_judge = any(case.expected_findings for case in cases)
    judge_seat = judge if judge is not None else (resolve_judge_seat(seat, catalog=cat) if needs_judge else None)
    if judge_seat is not None:
        if judge_seat.family == seat.family:
            raise PlantedDefectError(
                f"judge seat {judge_seat.seat!r} shares family {judge_seat.family!r} with reviewer {seat.seat!r}"
            )
        validate_seat_for_risk(judge_seat, "critical", catalog=cat)

    interpreter = resolve_python(python) if runner is None else (python or sys.executable)
    if cases_path is not None:
        validate_cases_isolation(
            cases_path, review_repo=repo_key, interpreter=interpreter, probe_child_install=runner is None
        )
    briefs_dir = out_dir / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    expected_without_run_id = manifest_payload(
        seat, cases, cases_sha256, run_label=run_label, review_repo=repo_key, judge=judge_seat
    )
    run_id, expected_manifest = _ensure_run_manifest(out_dir, expected_without_run_id)

    results_path = out_dir / "results.jsonl"
    existing_rows: list[dict[str, Any]] = []
    if results_path.exists():
        for idx, line in enumerate(results_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            parsed_row = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
            if not isinstance(parsed_row, dict):
                raise PlantedDefectError(f"results.jsonl line {idx}: expected JSON object")
            _verify_row_binding(parsed_row, expected_manifest, source=f"results.jsonl line {idx}")
            existing_rows.append(parsed_row)

    latest_by_case: dict[str, dict[str, Any]] = {}
    for existing_row in existing_rows:
        cid = existing_row.get("case_id")
        if isinstance(cid, str):
            latest_by_case[cid] = existing_row

    execute_fn = runner or _Dispatcher(interpreter).run_case
    rows = list(existing_rows)

    for case in cases:
        prior = latest_by_case.get(case.id)
        if prior is not None and prior.get("status") == "done":
            attest_ok = _attested(
                seat,
                {
                    "model": prior.get("task_record_model"),
                    "resolved_model": prior.get("resolved_model"),
                    "resolved_model_known": prior.get("resolved_model_known"),
                    "resolved_model_source": prior.get("resolved_model_source"),
                },
            )
            valid_prior = _validate_review_payload(prior.get("reply")) if attest_ok else None
            if valid_prior is not None:
                prior_blocking = [f for f in valid_prior["findings"] if _is_blocking(f)]
                if (
                    not case.expected_findings
                    or not prior_blocking
                    or _validate_adjudication(case, seat.family, prior_blocking, prior.get("adjudication"), catalog=cat) is not None
                ):
                    continue

        attempt_n = sum(1 for r in rows if r.get("case_id") == case.id) + 1
        task_id = f"pdef-{run_label}-{run_id}-{seat.seat}-{case.id.lower()}-a{attempt_n}"
        brief_path = briefs_dir / f"{task_id}.md"
        brief_path.write_text(review_brief(case), encoding="utf-8")
        argv = dispatch_argv(seat, case, brief_path, task_id, hard_timeout=hard_timeout, review_repo=repo_key)
        record, text = execute_fn(argv, task_id, hard_timeout)
        row: dict[str, Any] = {
            "cases_sha256": cases_sha256,
            "run_id": run_id,
            "seat": seat.seat,
            "catalog_model": seat.catalog_model,
            "agent": seat.agent,
            "model": seat.model,
            "attested_model": seat.attested_model,
            "family": seat.family,
            "effort": seat.effort,
            "run_label": run_label,
            "case_id": case.id,
            "task_family": case.task_family,
            "task_id": task_id,
            "task_status": record.get("status"),
            "task_record_model": record.get("model"),
            "resolved_model": record.get("resolved_model"),
            "resolved_model_known": record.get("resolved_model_known"),
            "resolved_model_source": record.get("resolved_model_source"),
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
                row["error"] = "reply did not validate against code-review-findings.v1 with review_complete=true"
            else:
                row["reply"] = parsed
                row["reply_text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
                row["correctness"] = parsed["overall"]["correctness"]
                row["findings"] = parsed["findings"]
                blocking = [f for f in parsed["findings"] if _is_blocking(f)]
                if case.expected_findings and blocking:
                    assert judge_seat is not None
                    j_task_id = f"{task_id}-j1"
                    j_brief_path = briefs_dir / f"{j_task_id}.md"
                    j_brief_path.write_text(judge_brief(case, blocking), encoding="utf-8")
                    j_argv = judge_argv(judge_seat, j_brief_path, j_task_id, hard_timeout=hard_timeout)
                    j_record, j_text = execute_fn(j_argv, j_task_id, hard_timeout)
                    j_matches = _parse_judge_reply(j_text) if j_record.get("status") == "done" and _attested(judge_seat, j_record) else None
                    adjudication = (
                        {
                            "judge_seat": judge_seat.seat,
                            "judge_model": judge_seat.catalog_model,
                            "judge_family": judge_seat.family,
                            "judge_task_id": j_task_id,
                            "case_sha256": case_digest(case),
                            "findings_sha256": findings_digest(blocking),
                            "matches": j_matches,
                        }
                        if j_matches is not None
                        else None
                    )
                    if adjudication is not None and _validate_adjudication(case, seat.family, blocking, adjudication, catalog=cat) is not None:
                        row["adjudication"] = adjudication
                        row["status"] = "done"
                    else:
                        row["status"] = "pending_adjudication"
                        row["error"] = "outside-family judge returned no valid adjudication"
                else:
                    row["status"] = "done"
        with results_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        rows.append(row)
        latest_by_case[case.id] = row
    return rows


def _load_adjudications(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (OSError, ValueError, RecursionError) as exc:
        raise PlantedDefectError(f"cannot read adjudications file {path}: {exc}") from exc
    if not isinstance(raw, Mapping) or not all(isinstance(k, str) and isinstance(v, Mapping) for k, v in raw.items()):
        raise PlantedDefectError(f"{path}: adjudications must be a JSON object mapping case_id to adjudication object")
    return {k: dict(v) for k, v in raw.items()}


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
            "  .venv/bin/python -m lu_machinery.review.planted_defects --seat neon --run-label r1 --out <out-dir>/pdef-neon\n"
            "  .venv/bin/python -m lu_machinery.review.planted_defects --score-results <out-dir>/pdef-neon/results.jsonl\n\n"
            "Outputs: under --out, writes run-manifest.json, briefs/<task-id>.md, results.jsonl, and summary.json, "
            "and prints summary JSON to stdout.\n"
            "Exit codes: 0 done (or dry-run valid); 1 one or more cases failed/unparsed/unattested/pending_adjudication; "
            "2 invalid arguments, seat, manifest, or cases file.\n"
            "Related: tests/review/planted_defects/cases.yaml, lu_machinery/config/model_catalog.yaml, #1667"
        ),
    )
    parser.add_argument(
        "--seat",
        help="Reviewer seat alias (sol, opus, neon, grok) or active catalog model ID (required unless --score-results).",
    )
    parser.add_argument(
        "--judge",
        default=None,
        help="Optional outside-family judge seat alias or catalog model ID for defect adjudication (default: auto outside-family).",
    )
    parser.add_argument(
        "--effort",
        help="Reviewer effort passed to lu_machinery.dispatch (default: catalog planted_defects effort).",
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
        help="Path to planted-defect cases YAML kept outside the packaged wheel (default: tests/review/planted_defects/cases.yaml).",
    )
    parser.add_argument(
        "--review-repo",
        default=DEFAULT_REVIEW_REPO,
        help=f"Fleet repo key for the reviewer's read-only worktree; must not be machinery (default: {DEFAULT_REVIEW_REPO}).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for run-manifest.json, briefs/, results.jsonl, and summary.json (required for live runs).",
    )
    parser.add_argument(
        "--run-label",
        default=dt.datetime.now(dt.UTC).strftime("%Y%m%d"),
        help="Unique run label embedded in dispatch task IDs (default: UTC YYYYMMDD).",
    )
    parser.add_argument(
        "--python",
        default=None,
        help="Project interpreter used to invoke lu_machinery.dispatch (default: LU_PYTHON or current interpreter).",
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
    parser.add_argument(
        "--adjudications",
        type=Path,
        default=None,
        help="Optional JSON file mapping case_id to outside-family adjudication object for --score-results.",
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
        resolved_cases_path = Path(args.cases) if args.cases is not None else default_cases_path()
        all_cases, digest = load_cases(resolved_cases_path)
    except PlantedDefectError as exc:
        print(f"[planted-defects] refused: {exc}", file=sys.stderr)
        return 2

    if args.score_results is not None:
        try:
            raw_lines = args.score_results.read_text(encoding="utf-8").splitlines()
            rows = [json_depth.loads(line, max_depth=_JSON_MAX_DEPTH) for line in raw_lines if line.strip()]
            adjudications = _load_adjudications(args.adjudications) if args.adjudications is not None else None
        except (OSError, ValueError, RecursionError, PlantedDefectError) as exc:
            print(f"[planted-defects] refused: {exc}", file=sys.stderr)
            return 2
        if not all(isinstance(row, Mapping) for row in rows):
            print("[planted-defects] refused: every results line must be a JSON object", file=sys.stderr)
            return 2
        expected_seat: SeatConfig | None = None
        manifest_path = args.score_results.with_name(_MANIFEST_FILE)
        try:
            if manifest_path.exists():
                manifest = json_depth.loads(manifest_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
                if not isinstance(manifest, Mapping) or manifest.get("cases_sha256") != digest:
                    raise PlantedDefectError(f"{manifest_path} cases_sha256 does not match the selected cases file")
                raw_run_id = manifest.get("run_id")
                if not isinstance(raw_run_id, str) or not _RUN_ID_RE.fullmatch(raw_run_id):
                    raise PlantedDefectError(f"{manifest_path} has invalid or missing run_id")
                raw_case_ids = manifest.get("case_ids")
                all_by_id = {case.id: case for case in all_cases}
                if (
                    not isinstance(raw_case_ids, list)
                    or not raw_case_ids
                    or not all(isinstance(cid, str) and cid in all_by_id for cid in raw_case_ids)
                    or len(set(raw_case_ids)) != len(raw_case_ids)
                ):
                    raise PlantedDefectError(f"{manifest_path} has invalid or unknown case_ids")
                manifest_id_set = set(raw_case_ids)
                if args.task_families:
                    selected = [case for case in all_cases if case.task_family in set(args.task_families)]
                    extra = sorted({case.id for case in selected} - manifest_id_set)
                    if not selected or extra:
                        raise PlantedDefectError(
                            f"requested task families include cases outside {manifest_path} cohort: {', '.join(extra)}"
                        )
                    cases = selected
                else:
                    cases = [all_by_id[cid] for cid in raw_case_ids]
                if args.seat:
                    expected_seat = resolve_seat(args.seat, effort=args.effort)
                    validate_seat_for_cases(expected_seat, cases)
                    if (
                        manifest.get("catalog_model") != expected_seat.catalog_model
                        or manifest.get("effort") != expected_seat.effort
                    ):
                        raise PlantedDefectError(f"{manifest_path} seat/effort does not match --seat/--effort")
                for idx, row in enumerate(rows, start=1):
                    _verify_row_binding(row, manifest, source=f"results.jsonl line {idx}")
                if expected_seat is None and isinstance(manifest.get("seat") or manifest.get("catalog_model"), str):
                    expected_seat = resolve_seat(
                        str(manifest.get("seat") or manifest["catalog_model"]),
                        effort=str(manifest["effort"]) if manifest.get("effort") else None,
                    )
            else:
                cases = (
                    [case for case in all_cases if case.task_family in set(args.task_families)]
                    if args.task_families
                    else list(all_cases)
                )
                if not cases:
                    raise PlantedDefectError(f"no cases matched task_families={sorted(set(args.task_families or ()))}")
                if args.seat:
                    expected_seat = resolve_seat(args.seat, effort=args.effort)
                    validate_seat_for_cases(expected_seat, cases)
                baseline: dict[str, Any] | None = None
                for idx, row in enumerate(rows, start=1):
                    if row.get("cases_sha256") is not None and row.get("cases_sha256") != digest:
                        raise PlantedDefectError(f"results.jsonl line {idx}: cases_sha256 does not match cases file")
                    if all(key in row for key in _ROW_BINDING_KEYS):
                        if baseline is None:
                            baseline = {key: row[key] for key in _ROW_BINDING_KEYS}
                        else:
                            _verify_row_binding(row, baseline, source=f"results.jsonl line {idx}")
        except (OSError, ValueError, RecursionError, PlantedDefectError) as exc:
            print(f"[planted-defects] refused: {exc}", file=sys.stderr)
            return 2

        scores = score_results(cases, rows, seat=expected_seat, adjudications=adjudications)
        summary = {"cases_sha256": digest, "scores": scores}
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0 if scores["overall"]["unknown_count"] == 0 else 1

    cases = (
        [case for case in all_cases if case.task_family in set(args.task_families)]
        if args.task_families
        else list(all_cases)
    )
    if not cases:
        print(f"[planted-defects] refused: no cases matched task_families={sorted(set(args.task_families or ()))}", file=sys.stderr)
        return 2
    if not args.seat:
        print("[planted-defects] refused: --seat is required unless --score-results is given", file=sys.stderr)
        return 2
    try:
        review_repo = validate_review_repo(args.review_repo)
        interpreter = resolve_python(args.python)
        validate_cases_isolation(
            resolved_cases_path,
            review_repo=review_repo,
            interpreter=interpreter,
            probe_child_install=not args.dry_run,
        )
        seat = resolve_seat(args.seat, effort=args.effort)
        validate_seat_for_cases(seat, cases)
        judge_seat = resolve_judge_seat(seat, judge=args.judge) if any(c.expected_findings for c in cases) else None
    except PlantedDefectError as exc:
        print(f"[planted-defects] refused: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        dry_run_id = _new_run_id()
        planned = []
        for case in cases:
            task_id = f"pdef-{args.run_label}-{dry_run_id}-{seat.seat}-{case.id.lower()}-a1"
            brief = Path("<out>/briefs") / f"{task_id}.md"
            cmd = [
                interpreter,
                "-I",
                "-m",
                "lu_machinery.dispatch",
                *dispatch_argv(seat, case, brief, task_id, hard_timeout=args.hard_timeout, review_repo=review_repo),
            ]
            planned.append({
                "case_id": case.id,
                "slug": case.slug,
                "task_family": case.task_family,
                "risk": case.risk,
                "expected_defects": len(case.expected_findings),
                "command": shlex.join(cmd),
            })
        payload = {
            "dry_run": True,
            "cases_sha256": digest,
            "run_id": dry_run_id,
            "python": interpreter,
            "review_repo": review_repo,
            "seat": {
                "seat": seat.seat,
                "catalog_model": seat.catalog_model,
                "agent": seat.agent,
                "model": seat.model,
                "attested_model": seat.attested_model,
                "family": seat.family,
                "effort": seat.effort,
            },
            "judge": (
                {
                    "seat": judge_seat.seat,
                    "catalog_model": judge_seat.catalog_model,
                    "agent": judge_seat.agent,
                    "model": judge_seat.model,
                    "attested_model": judge_seat.attested_model,
                    "family": judge_seat.family,
                    "effort": judge_seat.effort,
                }
                if judge_seat is not None
                else None
            ),
            "cases_total": len(cases),
            "defects_total": sum(len(c.expected_findings) for c in cases),
            "clean_controls": sum(1 for c in cases if not c.expected_findings),
            "planned": planned,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if args.out is None:
        print("[planted-defects] refused: --out is required for live runs (or pass --dry-run)", file=sys.stderr)
        return 2

    try:
        rows = run_seat(
            seat,
            cases,
            cases_sha256=digest,
            out_dir=args.out,
            run_label=args.run_label,
            python=interpreter,
            hard_timeout=args.hard_timeout,
            review_repo=review_repo,
            judge=judge_seat,
            cases_path=resolved_cases_path,
        )
    except PlantedDefectError as exc:
        print(f"[planted-defects] refused: {exc}", file=sys.stderr)
        return 2
    scores = score_results(cases, rows, seat=seat)
    live_summary: dict[str, Any] = {
        "cases_sha256": digest,
        "run_label": args.run_label,
        "run_id": rows[-1]["run_id"] if rows else None,
        "review_repo": review_repo,
        "seat": {
            "seat": seat.seat,
            "catalog_model": seat.catalog_model,
            "agent": seat.agent,
            "model": seat.model,
            "attested_model": seat.attested_model,
            "family": seat.family,
            "effort": seat.effort,
        },
        "judge": (
            {
                "seat": judge_seat.seat,
                "catalog_model": judge_seat.catalog_model,
                "agent": judge_seat.agent,
                "model": judge_seat.model,
                "attested_model": judge_seat.attested_model,
                "family": judge_seat.family,
                "effort": judge_seat.effort,
            }
            if judge_seat is not None
            else None
        ),
        "scores": scores,
    }
    _atomic_write_json(args.out / "summary.json", live_summary)
    print(json.dumps(live_summary, indent=2, sort_keys=True))
    return 0 if scores["overall"]["unknown_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
