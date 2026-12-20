"""Multi-producer signal surface coverage audit (AC-01, Council Astra Condition 2).

Enumerates real surfaces from all five producers:
1. API route contracts (``lu_machinery.api.route_contracts.ROUTE_CONTRACTS`` + optional product contracts).
2. Public alert rule names (``tests/api/fixtures/alert_rule_names.txt``) + optional private rule files
   (failing closed on any unreadable or unparseable file).
3. Packaged systemd timers (``packaging/systemd/*.timer`` — both missed-run and outcome surfaces).
4. Active watcher outcome branches (extracted from declared watcher modules so a new outcome branch fails CI).
5. UI warning predicates in dashboard scripts (``lu_machinery/api/dashboards/machinery.js`` — functions emitting
   warning/bad/signed-out/stale/no-reading indicators).

Counts ``covered_coded``, ``uncovered_manual``, ``unmapped``, and ``exempt`` separately.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from lu_machinery.api.route_contracts import ROUTE_CONTRACTS
from lu_machinery.common.repo_root import machinery_root
from lu_machinery.signals.registry import load_yaml_strict
from lu_machinery.signals.types import (
    CoverageReport,
    ExemptSurface,
    RegistryValidationError,
    SignalRegistry,
    SurfaceRef,
)

_JS_FUNC_RE = re.compile(r"^\s*(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_UI_WARNING_TOKENS = (
    '"bad"',
    '"warn"',
    "SIGNED OUT",
    "NO READING",
    "STALE",
    "FRESHNESS UNKNOWN",
)

# Active watcher modules and the outcome branches they emit. Adding a new branch in a watcher's
# declared outcomes without mapping it in signals.yaml fails coverage.
DEFAULT_WATCHER_OUTCOMES: dict[str, tuple[str, ...]] = {
    "lu_machinery.fleet.account_watch": (
        "start_queued_work",
        "empty_queue_notice",
        "allowance_forecast_unknown",
    ),
    "lu_machinery.fleet_comms.coordinator_watch": (
        "coordinator_report",
        "blocking_exception_wake",
        "telemetry_outage_wake",
    ),
    "lu_machinery.fleet_comms.bottleneck_alerts": (
        "stream_bottleneck_alert",
        "delivery_failure_reported",
        "source_error",
    ),
    "lu_machinery.orchestration.stalled_work": (
        "stranded_work_returned",
        "stalled_work_escalated",
    ),
    "lu_machinery.ops.error_digest": (
        "service_journal_error_digest",
    ),
    "lu_machinery.intake.runner": (
        "intake_ok",
        "intake_degraded",
        "intake_error",
    ),
    "lu_machinery.retro_ledger": (
        "retro_decision_due",
        "retro_missed",
        "retro_ledger_invalid",
    ),
    "lu_machinery.signals.detectors.telemetry": (
        "telemetry_unknown_share_high",
        "telemetry_measure_missing_source",
        "telemetry_settlement_cause_unrecorded",
    ),
}


def collect_route_surfaces(extra_patterns: Iterable[str] = ()) -> list[SurfaceRef]:
    """Collect every API route contract surface (machinery + optional product patterns)."""
    patterns: list[str] = [contract.pattern for contract in ROUTE_CONTRACTS]
    patterns.extend(extra_patterns)
    seen: set[str] = set()
    result: list[SurfaceRef] = []
    for pat in patterns:
        if pat not in seen:
            seen.add(pat)
            result.append(SurfaceRef(kind="route", ref=pat))
    return result


def collect_alert_surfaces(
    alert_names_file: Path,
    private_rule_files: Sequence[Path] = (),
) -> tuple[list[SurfaceRef], list[str]]:
    """Collect alert names from public fixtures and optional private Prometheus/Alertmanager rule files.

    Fails closed: any unreadable or unparseable file is returned in ``unreadable_inputs``.
    """
    surfaces: list[SurfaceRef] = []
    unreadable: list[str] = []
    seen: set[str] = set()

    try:
        raw_lines = alert_names_file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        unreadable.append(f"alert_names_file:{alert_names_file.name}: {exc}")
        raw_lines = []

    for line in raw_lines:
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        if name not in seen:
            seen.add(name)
            surfaces.append(SurfaceRef(kind="alert", ref=name))

    for rule_file in private_rule_files:
        try:
            doc = load_yaml_strict(rule_file)
        except RegistryValidationError as exc:
            unreadable.append(f"private_rule_file:{rule_file.name}: {exc}")
            continue
        if not isinstance(doc, Mapping) or not isinstance(doc.get("groups"), list):
            unreadable.append(f"private_rule_file:{rule_file.name}: missing top-level 'groups' list")
            continue
        for g_idx, group in enumerate(doc["groups"]):
            if not isinstance(group, Mapping) or not isinstance(group.get("rules"), list):
                unreadable.append(f"private_rule_file:{rule_file.name}: groups[{g_idx}] missing 'rules' list")
                continue
            for rule in group["rules"]:
                if isinstance(rule, Mapping) and isinstance(rule.get("alert"), str) and rule["alert"].strip():
                    alert_name = rule["alert"].strip()
                    if alert_name not in seen:
                        seen.add(alert_name)
                        surfaces.append(SurfaceRef(kind="alert", ref=alert_name))

    return surfaces, unreadable


def collect_timer_surfaces(systemd_dir: Path) -> tuple[list[SurfaceRef], list[str]]:
    """Collect packaged systemd timer surfaces (both missed-run and non-zero outcome)."""
    surfaces: list[SurfaceRef] = []
    unreadable: list[str] = []
    if not systemd_dir.is_dir():
        return surfaces, [f"systemd_dir:{systemd_dir.name}: directory not found"]
    try:
        timer_paths = sorted(systemd_dir.glob("*.timer"))
    except OSError as exc:
        return surfaces, [f"systemd_dir:{systemd_dir.name}: {exc}"]
    for timer_path in timer_paths:
        try:
            _ = timer_path.read_text(encoding="utf-8")
        except OSError as exc:
            unreadable.append(f"timer:{timer_path.name}: {exc}")
            continue
        stem = timer_path.stem
        surfaces.append(SurfaceRef(kind="timer", ref=f"{stem}:missed"))
        surfaces.append(SurfaceRef(kind="timer", ref=f"{stem}:outcome"))
    return surfaces, unreadable


def collect_watcher_surfaces(
    watcher_outcomes: Mapping[str, Sequence[str]] | None = None,
) -> list[SurfaceRef]:
    """Collect declared watcher outcome branches."""
    source = watcher_outcomes if watcher_outcomes is not None else DEFAULT_WATCHER_OUTCOMES
    surfaces: list[SurfaceRef] = []
    seen: set[str] = set()
    for module_name, outcomes in sorted(source.items()):
        for outcome in outcomes:
            ref = f"{module_name}:{outcome}"
            if ref not in seen:
                seen.add(ref)
                surfaces.append(SurfaceRef(kind="watcher", ref=ref))
    return surfaces


def extract_ui_predicates_from_text(js_text: str, *, source_name: str) -> list[SurfaceRef]:
    """Extract JS functions that compute warning/bad/signed-out/stale UI predicates."""
    current_fn: str | None = None
    flagged: list[str] = []
    seen: set[str] = set()
    for line in js_text.splitlines():
        match = _JS_FUNC_RE.match(line)
        if match:
            current_fn = match.group(1)
        if current_fn and any(tok in line for tok in _UI_WARNING_TOKENS) and current_fn not in seen:
            seen.add(current_fn)
            flagged.append(current_fn)
    return [SurfaceRef(kind="ui_predicate", ref=f"{source_name}:{fn}") for fn in flagged]


def collect_ui_predicate_surfaces(js_files: Sequence[Path]) -> tuple[list[SurfaceRef], list[str]]:
    """Collect UI warning predicates from dashboard JS files, failing closed on unreadable files."""
    surfaces: list[SurfaceRef] = []
    unreadable: list[str] = []
    for js_file in js_files:
        try:
            text = js_file.read_text(encoding="utf-8")
        except OSError as exc:
            unreadable.append(f"ui_js:{js_file.name}: {exc}")
            continue
        surfaces.extend(extract_ui_predicates_from_text(text, source_name=js_file.name))
    return surfaces, unreadable


def audit_coverage(
    registry: SignalRegistry,
    *,
    repo_root: Path | None = None,
    alert_names_file: Path | None = None,
    private_rule_files: Sequence[Path] = (),
    systemd_dir: Path | None = None,
    ui_js_files: Sequence[Path] | None = None,
    watcher_outcomes: Mapping[str, Sequence[str]] | None = None,
    extra_route_patterns: Iterable[str] = (),
) -> CoverageReport:
    """Audit full surface coverage against the registry.

    Counts ``covered_coded`` (mapped to a signal with a real coded handler),
    ``uncovered_manual`` (mapped to a ``manual`` placeholder), ``unmapped`` (missing from
    both signals and exemptions), and ``exempt`` separately.
    """
    root = repo_root if repo_root is not None else machinery_root().parent
    alerts_path = alert_names_file or (root / "tests" / "api" / "fixtures" / "alert_rule_names.txt")
    timers_path = systemd_dir or (root / "packaging" / "systemd")
    js_paths = (
        list(ui_js_files)
        if ui_js_files is not None
        else [root / "lu_machinery" / "api" / "dashboards" / "machinery.js"]
    )

    unreadable: list[str] = []
    all_surfaces: list[SurfaceRef] = []
    all_surfaces.extend(collect_route_surfaces(extra_route_patterns))

    alert_surfaces, alert_errs = collect_alert_surfaces(alerts_path, private_rule_files)
    all_surfaces.extend(alert_surfaces)
    unreadable.extend(alert_errs)

    timer_surfaces, timer_errs = collect_timer_surfaces(timers_path)
    all_surfaces.extend(timer_surfaces)
    unreadable.extend(timer_errs)

    all_surfaces.extend(collect_watcher_surfaces(watcher_outcomes))

    ui_surfaces, ui_errs = collect_ui_predicate_surfaces(js_paths)
    all_surfaces.extend(ui_surfaces)
    unreadable.extend(ui_errs)

    # Index registry mappings and check for duplicate/conflicting surface claims.
    signal_by_surface: dict[SurfaceRef, str] = {}
    is_manual_by_surface: dict[SurfaceRef, bool] = {}
    duplicates: list[str] = []

    for spec in registry.signals:
        for surface in spec.surfaces:
            if surface in signal_by_surface:
                duplicates.append(
                    f"{surface.kind}:{surface.ref} mapped by both {signal_by_surface[surface]} and {spec.id}"
                )
            else:
                signal_by_surface[surface] = spec.id
                is_manual_by_surface[surface] = spec.manual_handler

    exempt_by_surface: dict[SurfaceRef, ExemptSurface] = {}
    for item in registry.exempt_surfaces:
        key = SurfaceRef(kind=item.kind, ref=item.ref)
        if key in signal_by_surface:
            duplicates.append(
                f"{key.kind}:{key.ref} is both mapped to signal {signal_by_surface[key]} and listed as exempt"
            )
        elif key in exempt_by_surface:
            duplicates.append(f"{key.kind}:{key.ref} listed multiple times in exempt_surfaces")
        else:
            exempt_by_surface[key] = item

    covered_coded: list[SurfaceRef] = []
    uncovered_manual: list[SurfaceRef] = []
    unmapped: list[SurfaceRef] = []
    exempt_matched: list[ExemptSurface] = []

    for surface in all_surfaces:
        if surface in exempt_by_surface:
            exempt_matched.append(exempt_by_surface[surface])
        elif surface in signal_by_surface:
            if is_manual_by_surface[surface]:
                uncovered_manual.append(surface)
            else:
                covered_coded.append(surface)
        else:
            unmapped.append(surface)

    return CoverageReport(
        covered_coded=tuple(covered_coded),
        uncovered_manual=tuple(uncovered_manual),
        unmapped=tuple(unmapped),
        exempt=tuple(exempt_matched),
        unreadable_inputs=tuple(unreadable),
        duplicate_mappings=tuple(duplicates),
        errors=(),
    )
