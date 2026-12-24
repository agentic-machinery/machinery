"""Registry validation and multi-producer surface coverage tests (AC-01, Council Astra C2, Neon C1/C2)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_root
from lu_machinery.signals.coverage import (
    WATCHER_MODULE_PATHS,
    audit_coverage,
    default_dashboard_files,
    extract_ui_predicates_from_text,
)
from lu_machinery.signals.registry import load_registry, merge_overlay_data, validate_registry_data
from lu_machinery.signals.types import RegistryValidationError, SurfaceRef

# F1: locate checkout root relative to tests/ so installed-wheel runs still find docs/runbooks,
# tests/api/fixtures/alert_rule_names.txt, and packaging/systemd/.
REPO_ROOT = Path(__file__).resolve().parents[2]


def _base_registry_dict() -> dict[str, Any]:
    raw = yaml.safe_load((machinery_root() / "config" / "signals.yaml").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


@pytest.mark.repo_wide
def test_packaged_signals_yaml_validates_and_covers_all_surfaces() -> None:
    """Defect class: missing required fields, broken imports, missing runbook anchors, or unmapped signal surfaces."""
    reg = load_registry(check_imports=True, check_runbooks=True, repo_root=REPO_ROOT)
    assert reg.schema_version == "signal-registry.v1"
    assert reg.thresholds == {}

    # Installed-wheel runtime commands (tick/ack/accept) load packaged config without needing a Git checkout.
    reg_runtime = load_registry(check_imports=True, check_runbooks=False)
    assert reg_runtime.schema_version == "signal-registry.v1"

    report = audit_coverage(reg, repo_root=REPO_ROOT)
    assert report.ok, report.summary_dict()
    assert len(report.unmapped) == 0
    assert len(report.unreadable_inputs) == 0
    assert len(report.duplicate_mappings) == 0
    # Council Astra C2: covered_coded, uncovered_manual, and exempt are tracked separately.
    assert len(report.covered_coded) > 0
    assert len(report.uncovered_manual) > 0
    assert len(report.exempt) > 0
    summary = report.summary_dict()
    assert summary["counts"]["uncovered_total"] == len(report.uncovered_manual)


@pytest.mark.parametrize("missing_key", ["owner", "handler", "runbook", "verify", "escalate_after_s"])
def test_registry_rejects_signal_missing_mandatory_field(missing_key: str) -> None:
    """Defect class: a signal entry omits owner, handler, runbook, verification, or escalation time (AC-01)."""
    data = _base_registry_dict()
    del data["signals"][0][missing_key]
    with pytest.raises(RegistryValidationError, match=missing_key):
        validate_registry_data(data, check_imports=False, check_runbooks=False)


def test_registry_rejects_numeric_thresholds_in_public_file() -> None:
    """Defect class: private numeric thresholds leak into public lu_machinery/config/signals.yaml (AC-05)."""
    data = _base_registry_dict()
    data["thresholds"] = {"telemetry.unknown_share_max": 0.05}
    with pytest.raises(RegistryValidationError, match="private overlay"):
        validate_registry_data(data, check_imports=False, check_runbooks=False, allow_thresholds=False)
    # Allowed when merged from a private overlay.
    merged = merge_overlay_data(_base_registry_dict(), {"thresholds": {"telemetry.unknown_share_max": 0.05}})
    reg = validate_registry_data(merged, check_imports=False, check_runbooks=False, allow_thresholds=True)
    assert reg.thresholds["telemetry.unknown_share_max"] == 0.05


def test_registry_forbids_act_mode_on_review_publication_and_dispatch() -> None:
    """Defect class: slice-1 loop enables automated review publication or dispatch (AC-02, Council C1)."""
    data = _base_registry_dict()
    for entry in data["signals"]:
        if entry["id"] == "review-verdict-unrecorded":
            entry["detector"] = "lu_machinery.signals.detectors.retro:detect_overdue_decisions"
            entry["handler"] = "lu_machinery.signals.handlers.propose:propose_lane_action"
            entry["mode"] = "act"
            entry.pop("manual_reason", None)
    with pytest.raises(RegistryValidationError, match="forbidden"):
        validate_registry_data(data, check_imports=False, check_runbooks=False)

    data2 = _base_registry_dict()
    target = copy.deepcopy(data2["signals"][0])
    target["id"] = "auto-dispatch-attempt"
    target["handler"] = "lu_machinery.dispatcher.cli:main"
    target["mode"] = "act"
    target["surfaces"] = []
    data2["signals"].append(target)
    with pytest.raises(RegistryValidationError, match="forbidden"):
        validate_registry_data(data2, check_imports=False, check_runbooks=False)


def test_registry_rejects_unregistered_owner_and_missing_runbook_heading(tmp_path: Path) -> None:
    """Defect class: signal assigned to unknown owner lane or pointing to nonexistent runbook heading."""
    data = _base_registry_dict()
    data["signals"][0]["owner"] = "nonexistent-lane-xyz"
    with pytest.raises(RegistryValidationError, match="not a registered lane"):
        validate_registry_data(data, check_imports=False, check_runbooks=False)

    rb = tmp_path / "docs" / "runbooks" / "signals.md"
    rb.parent.mkdir(parents=True)
    rb.write_text("# Signals\n\n## Existing Heading\n", encoding="utf-8")
    data2 = _base_registry_dict()
    with pytest.raises(RegistryValidationError, match="heading #monitor-api-unhealthy not found"):
        validate_registry_data(data2, repo_root=tmp_path, check_imports=False, check_runbooks=True)


def test_coverage_catches_unmapped_ui_warning_and_new_watcher_outcome(tmp_path: Path) -> None:
    """Defect class: new dashboard UI warning predicate (including compound class attrs) or new outcome inside an existing watcher escapes coverage (AC-01, F12, F13)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    pkg_root = machinery_root()

    # 1. Real dashboard inventory discovers compound-class warning predicates like telemetry.html:renderServers (F13).
    real_telemetry_html = (pkg_root / "api" / "dashboards" / "telemetry.html").read_text(encoding="utf-8")
    real_extracted = extract_ui_predicates_from_text(real_telemetry_html, source_name="telemetry.html")
    assert SurfaceRef(kind="ui_predicate", ref="telemetry.html:renderServers") in real_extracted

    # 2. Unmapped UI warning predicate using compound class attributes (callout bad / callout warn) fails validation (F13).
    html_copy = tmp_path / "telemetry.html"
    html_copy.write_text(
        real_telemetry_html
        + '\n<script>function newCompoundCalloutBanner(x) { return `<div class="callout bad">${x}</div>`; }</script>\n',
        encoding="utf-8",
    )
    extracted = extract_ui_predicates_from_text(html_copy.read_text(encoding="utf-8"), source_name="telemetry.html")
    assert SurfaceRef(kind="ui_predicate", ref="telemetry.html:newCompoundCalloutBanner") in extracted

    dash_files = [html_copy if p.name == "telemetry.html" else p for p in default_dashboard_files()]
    report_ui = audit_coverage(reg, repo_root=REPO_ROOT, ui_js_files=dash_files)
    assert not report_ui.ok
    assert SurfaceRef(kind="ui_predicate", ref="telemetry.html:newCompoundCalloutBanner") in report_ui.unmapped

    # 3. New outcome branch added inside an ALREADY-mapped shared watcher function (account_watch.tick) fails validation (F12).
    watcher_copy = tmp_path / "account_watch.py"
    original_watcher = (pkg_root / "fleet" / "account_watch.py").read_text(encoding="utf-8")
    assert 'note(state, f"overspend:{pool}:{today}", "overspend", pool' in original_watcher
    patched_watcher = original_watcher.replace(
        'note(state, f"overspend:{pool}:{today}", "overspend", pool',
        'note(state, f"new:{pool}:{today}", "brand_new_unmapped_outcome", pool, ["claude-cto"], "x")\n'
        '                note(state, f"overspend:{pool}:{today}", "overspend", pool',
        1,
    )
    watcher_copy.write_text(patched_watcher, encoding="utf-8")
    watcher_files = [
        (mod, watcher_copy if mod == "lu_machinery.fleet.account_watch" else pkg_root / rel)
        for mod, rel in WATCHER_MODULE_PATHS
    ]
    report_watcher = audit_coverage(reg, repo_root=REPO_ROOT, watcher_files=watcher_files)
    assert not report_watcher.ok
    assert (
        SurfaceRef(kind="watcher", ref="lu_machinery.fleet.account_watch:brand_new_unmapped_outcome")
        in report_watcher.unmapped
    )


def test_coverage_fails_closed_on_unreadable_or_unparseable_private_rule_file(tmp_path: Path) -> None:
    """Defect class: unparseable private alert rule file silently passes coverage audit (Council Astra C2)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    bad_rule = tmp_path / "broken-rules.yml"
    bad_rule.write_text("groups: [\n  unclosed: {yaml\n", encoding="utf-8")
    missing_rule = tmp_path / "does-not-exist.yml"

    report = audit_coverage(reg, repo_root=REPO_ROOT, private_rule_files=[bad_rule, missing_rule])
    assert not report.ok
    assert len(report.unreadable_inputs) == 2
    assert any("broken-rules.yml" in msg for msg in report.unreadable_inputs)
    assert any("does-not-exist.yml" in msg for msg in report.unreadable_inputs)


def test_coverage_catches_unmapped_route_and_alert(tmp_path: Path) -> None:
    """Defect class: new API route or private alert rule lacks a signal entry or exemption (AC-01)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    extra_rules = tmp_path / "extra-alert.yml"
    extra_rules.write_text(
        "groups:\n  - name: extra\n    rules:\n      - alert: BrandNewUnmappedAlert\n        expr: up == 0\n",
        encoding="utf-8",
    )
    report = audit_coverage(
        reg,
        repo_root=REPO_ROOT,
        extra_route_patterns=["/api/brand-new-unmapped"],
        private_rule_files=[extra_rules],
    )
    assert not report.ok
    assert SurfaceRef(kind="route", ref="/api/brand-new-unmapped") in report.unmapped
    assert SurfaceRef(kind="alert", ref="BrandNewUnmappedAlert") in report.unmapped


def test_registry_rejects_non_finite_thresholds_and_arbitrary_callable_prefixes() -> None:
    """Defect class: NaN/inf thresholds silently bypass checks, or runtime overlay points detector/handler outside lu_machinery.signals."""
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        merged = merge_overlay_data(_base_registry_dict(), {"thresholds": {"telemetry.unknown_share_max": bad_val}})
        with pytest.raises(RegistryValidationError, match="finite number"):
            validate_registry_data(merged, check_imports=False, check_runbooks=False, allow_thresholds=True)

    bad_det = _base_registry_dict()
    bad_det["signals"][0]["detector"] = "lu_machinery.dispatcher.cli:main"
    with pytest.raises(RegistryValidationError, match=r"lu_machinery\.signals\.detectors\."):
        validate_registry_data(bad_det, check_imports=False, check_runbooks=False)

    bad_handler = _base_registry_dict()
    bad_handler["signals"][0]["handler"] = "lu_machinery.publish:main"
    with pytest.raises(RegistryValidationError, match=r"lu_machinery\.signals\.handlers\."):
        validate_registry_data(bad_handler, check_imports=False, check_runbooks=False)


def test_config_layer_override_cannot_weaken_packaged_signal_guards(tmp_path: Path) -> None:
    """Defect class: runtime config override weakens security_sensitive or drops a packaged signal."""
    from lu_machinery.config_layer import ConfigOverrideError, load_config

    override_dir = tmp_path / "cfg"
    override_dir.mkdir(mode=0o755)
    data = _base_registry_dict()
    for entry in data["signals"]:
        if entry["id"] == "operator-cli-signed-out":
            entry["security_sensitive"] = False
    path = override_dir / "signals.yaml"
    path.write_text(yaml.safe_dump({"merge_mode": "replace", **data}), encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(ConfigOverrideError, match="security_sensitive"):
        load_config("signals.yaml", override_dir=override_dir)
