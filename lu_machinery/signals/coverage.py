"""Multi-producer signal surface coverage audit (AC-01, Council Astra Condition 2).

Enumerates real surfaces from all five producers:
1. API route contracts (``lu_machinery.api.route_contracts.ROUTE_CONTRACTS`` + optional product contracts).
2. Public alert rule names (``tests/api/fixtures/alert_rule_names.txt``) + optional private rule files
   (failing closed on any unreadable or unparseable file).
3. Packaged systemd timers (``packaging/systemd/*.timer`` — both missed-run and outcome surfaces).
4. Active watcher & detector outcome branches extracted directly from production Python module ASTs
   (so adding a new outcome branch or emitter in a real watcher fails CI without editing a static list).
5. UI warning predicates across ALL served dashboard scripts and pages in
   ``lu_machinery/api/dashboards/*.{js,html}`` (including inline scripts).

Counts ``covered_coded``, ``uncovered_manual``, ``unmapped``, and ``exempt`` separately.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from lu_machinery.api.route_contracts import ROUTE_CONTRACTS
from lu_machinery.common.repo_root import machinery_root
from lu_machinery.signals.registry import load_yaml_strict, resolve_repo_root
from lu_machinery.signals.types import (
    CoverageReport,
    ExemptSurface,
    RegistryValidationError,
    SignalRegistry,
    SurfaceRef,
)

_JS_FUNC_RE = re.compile(r"^\s*(?:<script[^>]*>\s*)?(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_UI_WARNING_TOKENS = (
    '"bad"',
    '"warn"',
    "SIGNED OUT",
    "NO READING",
    "STALE",
    "FRESHNESS UNKNOWN",
)
# F13: recognize warning/bad status classes within compound HTML/JS class attributes
# such as class="callout bad", class="callout warn", class="badge warn", or class="... is-bad".
_UI_WARNING_CLASS_RE = re.compile(
    r"""class(?:Name)?\s*=\s*["'`][^"'`]*\b(?:bad|warn|is-bad|is-warn)\b[^"'`]*["'`]"""
)

# Real production watcher & detector modules scanned directly via AST (relative to machinery_root()).
WATCHER_MODULE_PATHS: tuple[tuple[str, str], ...] = (
    ("lu_machinery.fleet.account_watch", "fleet/account_watch.py"),
    ("lu_machinery.fleet_comms.coordinator_watch", "fleet_comms/coordinator_watch.py"),
    ("lu_machinery.fleet_comms.bottleneck_alerts", "fleet_comms/bottleneck_alerts.py"),
    ("lu_machinery.orchestration.stalled_work", "orchestration/stalled_work.py"),
    ("lu_machinery.ops.error_digest", "ops/error_digest.py"),
    ("lu_machinery.intake.runner", "intake/runner.py"),
    ("lu_machinery.retro_ledger", "retro_ledger.py"),
    ("lu_machinery.signals.detectors.retro", "signals/detectors/retro.py"),
    ("lu_machinery.signals.detectors.stalls", "signals/detectors/stalls.py"),
    ("lu_machinery.signals.detectors.telemetry", "signals/detectors/telemetry.py"),
    ("lu_machinery.signals.detectors.alerts", "signals/detectors/alerts.py"),
    ("lu_machinery.signals.detectors.green_checks", "signals/detectors/green_checks.py"),
    ("lu_machinery.signals.detectors.monitor_pages", "signals/detectors/monitor_pages.py"),
    ("lu_machinery.signals.detectors.monitor_reports", "signals/detectors/monitor_reports.py"),
    ("lu_machinery.signals.detectors.regular_prompts", "signals/detectors/regular_prompts.py"),
)

# Emitter call names whose presence in a top-level watcher function identifies an active outcome branch.
_WATCHER_EMITTER_CALLS = frozenset({
    "publish_message",
    "_send_once",
    "_post_journal",
    "_publish_proposal",
    "run_intake",
    "validate",
})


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
    alert_names_file: Path | None,
    private_rule_files: Sequence[Path] = (),
) -> tuple[list[SurfaceRef], list[str]]:
    """Collect alert names from public fixtures and optional private Prometheus/Alertmanager rule files.

    Fails closed: any missing, unreadable, or unparseable file is returned in ``unreadable_inputs``.
    """
    surfaces: list[SurfaceRef] = []
    unreadable: list[str] = []
    seen: set[str] = set()

    if alert_names_file is None:
        unreadable.append("alert_names_file:alert_rule_names.txt: repository checkout root unavailable")
        raw_lines: list[str] = []
    else:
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


def collect_timer_surfaces(systemd_dir: Path | None) -> tuple[list[SurfaceRef], list[str]]:
    """Collect packaged systemd timer surfaces (both missed-run and non-zero outcome)."""
    surfaces: list[SurfaceRef] = []
    unreadable: list[str] = []
    if systemd_dir is None or not systemd_dir.is_dir():
        label = systemd_dir.name if systemd_dir is not None else "packaging/systemd"
        return surfaces, [f"systemd_dir:{label}: directory not found"]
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


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def extract_watcher_outcomes_from_source(module_name: str, source_text: str) -> list[SurfaceRef]:
    """Extract real watcher/detector outcomes from a Python module's AST.

    Captures:
    1. Every literal ``reason_code="..."`` passed to ``SignalReading(...)``.
    2. Every explicit ``WATCHER_OUTCOMES`` tuple/list/set of strings if declared.
    3. Every top-level function that invokes a registered emitter call
       (``publish_message``, ``_send_once``, ``_post_journal``, ``_publish_proposal``,
       ``run_intake``, ``validate``) when no ``SignalReading`` outcomes exist in that module.
    """
    tree = ast.parse(source_text, filename=module_name)
    outcomes: set[str] = set()
    has_signal_readings = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "SignalReading":
            has_signal_readings = True
            for kw in node.keywords:
                if (
                    kw.arg == "reason_code"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                    and kw.value.value.strip()
                ):
                    outcomes.add(kw.value.value.strip())
            if (
                len(node.args) >= 3
                and isinstance(node.args[2], ast.Constant)
                and isinstance(node.args[2].value, str)
                and node.args[2].value.strip()
            ):
                outcomes.add(node.args[2].value.strip())

    # Optional explicit producer-owned declaration WATCHER_OUTCOMES = (...).
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "WATCHER_OUTCOMES"
                    and isinstance(stmt.value, (ast.Tuple, ast.List, ast.Set))
                ):
                    for elt in stmt.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip():
                            outcomes.add(elt.value.strip())

    if not has_signal_readings:
        for stmt in tree.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if stmt.name in {"main", "_build_parser", "_parser"}:
                continue
            # F12: discover distinct outcome identifiers passed to shared notice emitters
            # (e.g. account_watch.tick calling note(..., kind, ...) or notices_sent.append({"kind": ...})).
            fn_kinds: set[str] = set()
            for inner in ast.walk(stmt):
                if not isinstance(inner, ast.Call):
                    continue
                cname = _call_name(inner)
                if cname == "note":
                    if (
                        len(inner.args) >= 3
                        and isinstance(inner.args[2], ast.Constant)
                        and isinstance(inner.args[2].value, str)
                        and inner.args[2].value.strip()
                    ):
                        fn_kinds.add(inner.args[2].value.strip())
                    for kw in inner.keywords:
                        if (
                            kw.arg == "kind"
                            and isinstance(kw.value, ast.Constant)
                            and isinstance(kw.value.value, str)
                            and kw.value.value.strip()
                        ):
                            fn_kinds.add(kw.value.value.strip())
                elif cname == "append" and inner.args and isinstance(inner.args[0], ast.Dict):
                    dnode = inner.args[0]
                    for k_node, v_node in zip(dnode.keys, dnode.values, strict=False):
                        if (
                            isinstance(k_node, ast.Constant)
                            and k_node.value == "kind"
                            and isinstance(v_node, ast.Constant)
                            and isinstance(v_node.value, str)
                            and v_node.value.strip()
                        ):
                            fn_kinds.add(v_node.value.strip())
            if fn_kinds:
                outcomes.update(fn_kinds)
                continue
            emits = any(
                isinstance(inner, ast.Call) and _call_name(inner) in _WATCHER_EMITTER_CALLS
                for inner in ast.walk(stmt)
            )
            if emits or stmt.name in {"run_intake", "validate"}:
                outcomes.add(f"fn:{stmt.name}")

    return [SurfaceRef(kind="watcher", ref=f"{module_name}:{item}") for item in sorted(outcomes)]


def collect_watcher_surfaces(
    *,
    watcher_files: Sequence[tuple[str, Path]] | None = None,
    watcher_outcomes: Mapping[str, Sequence[str]] | None = None,
) -> tuple[list[SurfaceRef], list[str]]:
    """Collect real watcher outcome branches from production Python files, failing closed on read/parse errors."""
    if watcher_outcomes is not None:
        surfaces: list[SurfaceRef] = []
        seen: set[str] = set()
        for module_name, outcomes in sorted(watcher_outcomes.items()):
            for outcome in outcomes:
                ref = f"{module_name}:{outcome}"
                if ref not in seen:
                    seen.add(ref)
                    surfaces.append(SurfaceRef(kind="watcher", ref=ref))
        return surfaces, []

    pkg_root = machinery_root()
    targets = (
        list(watcher_files)
        if watcher_files is not None
        else [(mod, pkg_root / rel) for mod, rel in WATCHER_MODULE_PATHS]
    )
    surfaces = []
    unreadable: list[str] = []
    seen = set()
    for module_name, path in targets:
        try:
            text = path.read_text(encoding="utf-8")
            extracted = extract_watcher_outcomes_from_source(module_name, text)
        except (OSError, SyntaxError) as exc:
            unreadable.append(f"watcher:{module_name}: {exc}")
            continue
        if not extracted:
            unreadable.append(f"watcher:{module_name}: no outcomes discovered")
            continue
        for surf in extracted:
            if surf.ref not in seen:
                seen.add(surf.ref)
                surfaces.append(surf)
    return surfaces, unreadable


def extract_ui_predicates_from_text(js_text: str, *, source_name: str) -> list[SurfaceRef]:
    """Extract JS functions (including inline dashboard scripts) that compute warning/bad/stale UI predicates."""
    current_fn: str | None = None
    flagged: list[str] = []
    seen: set[str] = set()
    for line in js_text.splitlines():
        match = _JS_FUNC_RE.match(line)
        if match:
            current_fn = match.group(1)
        if (
            current_fn
            and (any(tok in line for tok in _UI_WARNING_TOKENS) or bool(_UI_WARNING_CLASS_RE.search(line)))
            and current_fn not in seen
        ):
            seen.add(current_fn)
            flagged.append(current_fn)
    return [SurfaceRef(kind="ui_predicate", ref=f"{source_name}:{fn}") for fn in flagged]


def default_dashboard_files() -> list[Path]:
    """Return all served dashboard JS and HTML files packaged under ``lu_machinery/api/dashboards``."""
    dash_dir = machinery_root() / "api" / "dashboards"
    return sorted([*dash_dir.glob("*.js"), *dash_dir.glob("*.html")])


def collect_ui_predicate_surfaces(js_files: Sequence[Path]) -> tuple[list[SurfaceRef], list[str]]:
    """Collect UI warning predicates from dashboard JS and HTML files, failing closed on unreadable files."""
    surfaces: list[SurfaceRef] = []
    unreadable: list[str] = []
    if not js_files:
        return surfaces, ["ui_js:dashboards: no dashboard files found"]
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
    watcher_files: Sequence[tuple[str, Path]] | None = None,
    watcher_outcomes: Mapping[str, Sequence[str]] | None = None,
    extra_route_patterns: Iterable[str] = (),
) -> CoverageReport:
    """Audit full surface coverage against the registry.

    Counts ``covered_coded`` (mapped to a signal with a real coded handler),
    ``uncovered_manual`` (mapped to a ``manual`` placeholder), ``unmapped`` (missing from
    both signals and exemptions), and ``exempt`` separately.
    """
    checkout_root = resolve_repo_root(repo_root)
    alerts_path = (
        alert_names_file
        if alert_names_file is not None
        else (checkout_root / "tests" / "api" / "fixtures" / "alert_rule_names.txt" if checkout_root else None)
    )
    timers_path = (
        systemd_dir
        if systemd_dir is not None
        else (checkout_root / "packaging" / "systemd" if checkout_root else None)
    )
    js_paths = list(ui_js_files) if ui_js_files is not None else default_dashboard_files()

    unreadable: list[str] = []
    all_surfaces: list[SurfaceRef] = []
    all_surfaces.extend(collect_route_surfaces(extra_route_patterns))

    alert_surfaces, alert_errs = collect_alert_surfaces(alerts_path, private_rule_files)
    all_surfaces.extend(alert_surfaces)
    unreadable.extend(alert_errs)

    timer_surfaces, timer_errs = collect_timer_surfaces(timers_path)
    all_surfaces.extend(timer_surfaces)
    unreadable.extend(timer_errs)

    watcher_surfaces, watcher_errs = collect_watcher_surfaces(
        watcher_files=watcher_files,
        watcher_outcomes=watcher_outcomes,
    )
    all_surfaces.extend(watcher_surfaces)
    unreadable.extend(watcher_errs)

    ui_surfaces, ui_errs = collect_ui_predicate_surfaces(js_paths)
    all_surfaces.extend(ui_surfaces)
    unreadable.extend(ui_errs)

    from lu_machinery.api.ops_router import missing_alert_units

    readable_rules = [
        path for path in private_rule_files
        if not any(err.startswith(f"private_rule_file:{path.name}:") for err in alert_errs)
    ]
    unit_dirs: list[Path] = []
    if timers_path is not None and not timer_errs:
        unit_dirs.append(timers_path)
    packaged_systemd = machinery_root() / "packaging" / "systemd"
    if packaged_systemd.is_dir():
        unit_dirs.append(packaged_systemd)
    missing_units, unit_unreadable = missing_alert_units(rule_files=readable_rules, systemd_dirs=unit_dirs)
    errors = tuple(f"unlisted_alert_unit:{unit}" for unit in missing_units)
    unreadable.extend(unit_unreadable)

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
        errors=errors,
    )
