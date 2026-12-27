"""Signal registry loader and validator for lu_machinery/config/signals.yaml (schema signal-registry.v1)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from lu_machinery.common.repo_root import MachineryConfigError, configured_primary_root, machinery_root
from lu_machinery.config_layer import load_config_data
from lu_machinery.signals.types import (
    ALLOWED_ACT_HANDLERS,
    CHECK_DETECTOR,
    CHECK_HANDLER,
    EGRESS_OWNERS,
    OPAQUE_CATEGORIES,
    REGISTRY_SCHEMA_VERSION,
    SIGNAL_LEVELS,
    SIGNAL_MODES,
    SLICE1_FORBIDDEN_ACT_PREFIXES,
    SLICE1_FORBIDDEN_ACT_SIGNALS,
    SOURCE_KINDS,
    SURFACE_KINDS,
    ExemptSurface,
    FreshnessConfig,
    HysteresisConfig,
    RegistryValidationError,
    SignalLimits,
    SignalRegistry,
    SignalSpec,
    StallLadder,
    SurfaceRef,
    VerifyConfig,
)

_SIGNAL_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,79}\Z")
_CALLABLE_REF_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]*:[a-zA-Z_][a-zA-Z0-9_]*\Z")
_RUNBOOK_REF_RE = re.compile(r"^docs/runbooks/[A-Za-z0-9._-]+\.md#[a-z0-9][a-z0-9-]*\Z")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_NON_SLUG_RE = re.compile(r"[^a-z0-9 -]+")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_THRESHOLD_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,79}\Z")

_ROOT_REQUIRED = frozenset({
    "schema_version",
    "global_mode",
    "max_actions_per_tick",
    "tick_deadline_s",
    "detector_deadline_s",
    "direct_alert_cooldown_s",
    "signals",
    "exempt_surfaces",
})
_ROOT_ALLOWED = _ROOT_REQUIRED | frozenset({"thresholds", "stall_ladder"})

_SIGNAL_REQUIRED = frozenset({
    "id",
    "source",
    "detector",
    "level",
    "opaque_category",
    "owner",
    "handler",
    "mode",
    "limits",
    "hysteresis",
    "verify",
    "escalate_after_s",
    "runbook",
    "review_by",
    "egress_owner",
})
_SIGNAL_ALLOWED = _SIGNAL_REQUIRED | frozenset({
    "escalate_owner_immediately",
    "parent",
    "freshness",
    "manual_reason",
    "learner_visible",
    "security_sensitive",
    "lost_data_risk",
    "threshold_keys",
    "surfaces",
})


class _StrictYamlLoader(yaml.SafeLoader):
    """Safe YAML loader that refuses aliases and duplicate mapping keys."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            raise yaml.composer.ComposerError(None, None, "aliases are not allowed", event.start_mark)
        return super().compose_node(parent, index)


def _unique_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise RegistryValidationError(f"duplicate YAML mapping key: {key!r}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_StrictYamlLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def load_yaml_strict(path: Path) -> Any:
    """Read a YAML file without aliases or duplicate keys."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryValidationError(f"cannot read YAML file {path.name}: {exc}") from exc
    try:
        loader = _StrictYamlLoader(raw)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except RegistryValidationError:
        raise
    except Exception as exc:
        raise RegistryValidationError(f"invalid YAML in {path.name}: {exc}") from exc


def registered_owner_lanes() -> frozenset[str]:
    """Return the set of registered lane/area owner IDs from packaged fleet configuration."""
    owners: set[str] = {"cto"}
    try:
        lanes_doc = load_config_data("driver_lanes.json")
        if isinstance(lanes_doc, Mapping):
            for lane in lanes_doc.get("lanes", ()):
                if isinstance(lane, Mapping):
                    for key in ("name", "epic"):
                        val = lane.get(key)
                        if isinstance(val, str) and val.strip():
                            owners.add(val.strip())
    except Exception:
        pass
    try:
        taxonomy_doc = load_config_data("fleet_taxonomy.yaml")
        if isinstance(taxonomy_doc, Mapping) and isinstance(taxonomy_doc.get("areas"), Mapping):
            for area_key, area_val in taxonomy_doc["areas"].items():
                if isinstance(area_key, str) and area_key.strip():
                    owners.add(area_key.strip())
                if isinstance(area_val, Mapping):
                    for alias in area_val.get("aliases", ()):
                        if isinstance(alias, str) and alias.strip():
                            owners.add(alias.strip())
    except Exception:
        pass
    try:
        streams_doc = load_config_data("issue_streams.yaml")
        if isinstance(streams_doc, Mapping) and isinstance(streams_doc.get("streams"), Mapping):
            for stream_key in streams_doc["streams"]:
                if isinstance(stream_key, str) and stream_key.strip():
                    owners.add(stream_key.strip())
    except Exception:
        pass
    return frozenset(owners)


def _slugify_heading(title: str) -> str:
    lowered = title.strip().lower()
    cleaned = _NON_SLUG_RE.sub("", lowered)
    return re.sub(r"\s+", "-", cleaned).strip("-")


def resolve_repo_root(repo_root: Path | None = None) -> Path | None:
    """Resolve the machinery source checkout root for checkout-owned inputs (runbooks, fixtures, timers).

    When running from an installed wheel (``site-packages/lu_machinery``), ``machinery_root().parent``
    is ``site-packages`` and does not contain ``docs/runbooks/``. Check explicit ``repo_root`` first,
    then in-checkout ``machinery_root().parent``, then configured primary checkout, then ``Path.cwd()``.
    """
    if repo_root is not None:
        return repo_root
    pkg_parent = machinery_root().parent
    if (pkg_parent / "docs" / "runbooks").is_dir():
        return pkg_parent
    try:
        primary = configured_primary_root()
    except MachineryConfigError:
        primary = None
    if primary is not None and (primary / "docs" / "runbooks").is_dir():
        return primary
    cwd = Path.cwd()
    if (cwd / "docs" / "runbooks").is_dir():
        return cwd
    return None


def _runbook_anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _HEADING_RE.match(line)
        if not match:
            continue
        base = _slugify_heading(match.group(1))
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        anchors.add(base if seen == 0 else f"{base}-{seen}")
    return anchors


_DETECTOR_MODULE_PREFIX = "lu_machinery.signals.detectors."
_HANDLER_MODULE_PREFIX = "lu_machinery.signals.handlers."


def _registered_callables() -> dict[str, Any]:
    """Static allowlist of slice-1 detector and handler callables (zero dynamic imports)."""
    from lu_machinery.signals.detectors import alerts as alerts_detectors
    from lu_machinery.signals.detectors import green_checks, monitor_pages
    from lu_machinery.signals.detectors import regular_prompts as prompt_detectors
    from lu_machinery.signals.detectors import retro as retro_detectors
    from lu_machinery.signals.detectors import stalls as stall_detectors
    from lu_machinery.signals.detectors import telemetry as telemetry_detectors
    from lu_machinery.signals.detectors.monitor_reports import detect_monitor_reports
    from lu_machinery.signals.handlers import propose as propose_handlers
    from lu_machinery.signals.handlers.green_checks import repair

    return {
        CHECK_DETECTOR: green_checks.detect_green_checks,
        CHECK_HANDLER: repair,
        "lu_machinery.signals.detectors.alerts:detect_monitor_health": alerts_detectors.detect_monitor_health,
        "lu_machinery.signals.detectors.monitor_pages:detect_monitor_pages": monitor_pages.detect_monitor_pages,
        "lu_machinery.signals.detectors.alerts:detect_operator_cli_signed_out": (
            alerts_detectors.detect_operator_cli_signed_out
        ),
        "lu_machinery.signals.detectors.regular_prompts:detect_regular_prompts": prompt_detectors.detect_regular_prompts,
        "lu_machinery.signals.detectors.retro:detect_overdue_decisions": retro_detectors.detect_overdue_decisions,
        "lu_machinery.signals.detectors.stalls:detect_unanswered_questions": stall_detectors.detect_unanswered_questions,
        "lu_machinery.signals.detectors.stalls:detect_approved_not_queued": stall_detectors.detect_approved_not_queued,
        "lu_machinery.signals.detectors.stalls:detect_merged_not_released": stall_detectors.detect_merged_not_released,
        "lu_machinery.signals.detectors.stalls:detect_released_not_installed": (
            stall_detectors.detect_released_not_installed
        ),
        "lu_machinery.signals.detectors.stalls:detect_no_movement": stall_detectors.detect_no_movement,
        "lu_machinery.signals.detectors.monitor_reports:detect_monitor_reports": detect_monitor_reports,
        "lu_machinery.signals.detectors.telemetry:detect_telemetry_completeness": (
            telemetry_detectors.detect_telemetry_completeness
        ),
        "lu_machinery.signals.handlers.propose:propose_lane_action": propose_handlers.propose_lane_action,
    }


def resolve_callable(
    ref: str,
    *,
    allowed_prefixes: tuple[str, ...] = (_DETECTOR_MODULE_PREFIX, _HANDLER_MODULE_PREFIX),
) -> Any:
    """Resolve ``module.path:attribute`` from the static allowlist of signal callables."""
    if not _CALLABLE_REF_RE.fullmatch(ref):
        raise RegistryValidationError(f"invalid callable reference: {ref!r}")
    module_name, _attr_name = ref.split(":", 1)
    if not any(module_name.startswith(prefix) for prefix in allowed_prefixes):
        raise RegistryValidationError(
            f"callable reference must be inside {', '.join(allowed_prefixes)}: {ref!r}"
        )
    target = _registered_callables().get(ref)
    if not callable(target):
        raise RegistryValidationError(f"callable reference is not registered: {ref!r}")
    return target


def _parse_date(raw: Any, field_name: str) -> date:
    if type(raw) is date:
        return raw
    if isinstance(raw, str) and _DATE_RE.fullmatch(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise RegistryValidationError(f"{field_name}: invalid ISO date {raw!r}") from exc
    raise RegistryValidationError(f"{field_name}: must be a YYYY-MM-DD date")


def _req_int(mapping: Mapping[str, Any], key: str, prefix: str, *, min_val: int, max_val: int | None = None) -> int:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise RegistryValidationError(f"{prefix}.{key}: must be an integer")
    if val < min_val:
        raise RegistryValidationError(f"{prefix}.{key}: must be >= {min_val}")
    if max_val is not None and val > max_val:
        raise RegistryValidationError(f"{prefix}.{key}: must be <= {max_val}")
    return val


def _req_bool(mapping: Mapping[str, Any], key: str, prefix: str, *, default: bool = False) -> bool:
    if key not in mapping:
        return default
    val = mapping[key]
    if not isinstance(val, bool):
        raise RegistryValidationError(f"{prefix}.{key}: must be a boolean")
    return val


def _validate_signal_entry(
    raw: Any,
    index: int,
    *,
    allowed_owners: frozenset[str],
    repo_root: Path | None,
    check_imports: bool,
    check_runbooks: bool,
) -> SignalSpec:
    prefix = f"signals[{index}]"
    if not isinstance(raw, Mapping):
        raise RegistryValidationError(f"{prefix}: must be a mapping")
    keys = set(raw.keys())
    if missing := sorted(_SIGNAL_REQUIRED - keys):
        raise RegistryValidationError(f"{prefix}: missing required keys: {', '.join(missing)}")
    if unknown := sorted(keys - _SIGNAL_ALLOWED):
        raise RegistryValidationError(f"{prefix}: unknown keys: {', '.join(unknown)}")

    sig_id = raw["id"]
    if not isinstance(sig_id, str) or not _SIGNAL_ID_RE.fullmatch(sig_id):
        raise RegistryValidationError(f"{prefix}.id: must match {_SIGNAL_ID_RE.pattern}")
    prefix = f"signals[{sig_id}]"

    source = raw["source"]
    if not isinstance(source, Mapping) or set(source.keys()) != {"kind", "ref"}:
        raise RegistryValidationError(f"{prefix}.source: must be a mapping with keys 'kind' and 'ref'")
    source_kind = source["kind"]
    source_ref = source["ref"]
    if not isinstance(source_kind, str) or source_kind not in SOURCE_KINDS:
        raise RegistryValidationError(f"{prefix}.source.kind: invalid value {source_kind!r}")
    if not isinstance(source_ref, str) or not source_ref.strip():
        raise RegistryValidationError(f"{prefix}.source.ref: must be a non-empty string")

    level = raw["level"]
    if not isinstance(level, str) or level not in SIGNAL_LEVELS:
        raise RegistryValidationError(f"{prefix}.level: must be one of {sorted(SIGNAL_LEVELS)}")

    opaque_category = raw["opaque_category"]
    if not isinstance(opaque_category, str) or opaque_category not in OPAQUE_CATEGORIES:
        raise RegistryValidationError(f"{prefix}.opaque_category: invalid category {opaque_category!r}")

    owner = raw["owner"]
    if not isinstance(owner, str) or owner not in allowed_owners:
        raise RegistryValidationError(f"{prefix}.owner: {owner!r} is not a registered lane")

    handler = raw["handler"]
    if not isinstance(handler, str) or not handler.strip():
        raise RegistryValidationError(f"{prefix}.handler: must be 'manual' or module:callable")
    if handler != "manual":
        if not _CALLABLE_REF_RE.fullmatch(handler):
            raise RegistryValidationError(f"{prefix}.handler: invalid callable reference {handler!r}")
        if not handler.startswith(_HANDLER_MODULE_PREFIX):
            raise RegistryValidationError(
                f"{prefix}.handler: callable must live under {_HANDLER_MODULE_PREFIX} (forbidden: {handler!r})"
            )
        if check_imports:
            resolve_callable(handler, allowed_prefixes=(_HANDLER_MODULE_PREFIX,))

    detector = raw["detector"]
    if detector is not None:
        if not isinstance(detector, str) or not _CALLABLE_REF_RE.fullmatch(detector):
            raise RegistryValidationError(f"{prefix}.detector: must be module:callable or null")
        if not detector.startswith(_DETECTOR_MODULE_PREFIX):
            raise RegistryValidationError(
                f"{prefix}.detector: callable must live under {_DETECTOR_MODULE_PREFIX} (forbidden: {detector!r})"
            )
        if check_imports:
            resolve_callable(detector, allowed_prefixes=(_DETECTOR_MODULE_PREFIX,))
    elif handler != "manual":
        raise RegistryValidationError(f"{prefix}.detector: coded handler requires a non-null detector")

    mode = raw["mode"]
    if not isinstance(mode, str) or mode not in SIGNAL_MODES:
        raise RegistryValidationError(f"{prefix}.mode: must be one of {sorted(SIGNAL_MODES)}")
    if handler == CHECK_HANDLER and (
        sig_id != "green-checks" or detector != CHECK_DETECTOR or mode != "act" or level != "record-only"
    ):
        raise RegistryValidationError(f"{prefix}.handler: repair requires the green-checks detector in act mode")
    if handler == "manual" and mode == "act":
        raise RegistryValidationError(f"{prefix}.mode: manual handler cannot use mode 'act'")
    if mode == "act":
        if sig_id in SLICE1_FORBIDDEN_ACT_SIGNALS:
            raise RegistryValidationError(f"{prefix}.mode: 'act' is forbidden for {sig_id!r} in slice 1")
        if any(handler.startswith(p) for p in SLICE1_FORBIDDEN_ACT_PREFIXES):
            raise RegistryValidationError(f"{prefix}.handler: {handler!r} is forbidden in 'act' mode")
        if handler not in ALLOWED_ACT_HANDLERS:
            raise RegistryValidationError(
                f"{prefix}.handler: {handler!r} is not in ALLOWED_ACT_HANDLERS (security review required)"
            )

    manual_reason = raw.get("manual_reason")
    if handler == "manual":
        if not isinstance(manual_reason, str) or not manual_reason.strip():
            raise RegistryValidationError(f"{prefix}.manual_reason: required when handler is 'manual'")
        manual_reason = manual_reason.strip()
    elif manual_reason is not None:
        raise RegistryValidationError(f"{prefix}.manual_reason: only allowed when handler is 'manual'")

    limits_raw = raw["limits"]
    if not isinstance(limits_raw, Mapping) or set(limits_raw.keys()) != {
        "max_actions_per_hour",
        "cooldown_s",
        "attempts",
    }:
        raise RegistryValidationError(
            f"{prefix}.limits: must specify max_actions_per_hour, cooldown_s, and attempts"
        )
    limits = SignalLimits(
        max_actions_per_hour=_req_int(limits_raw, "max_actions_per_hour", f"{prefix}.limits", min_val=1, max_val=100),
        cooldown_s=_req_int(limits_raw, "cooldown_s", f"{prefix}.limits", min_val=60, max_val=86400),
        attempts=_req_int(limits_raw, "attempts", f"{prefix}.limits", min_val=1, max_val=10),
    )

    hyst_raw = raw["hysteresis"]
    if not isinstance(hyst_raw, Mapping) or set(hyst_raw.keys()) != {"min_consecutive_ticks"}:
        raise RegistryValidationError(f"{prefix}.hysteresis: must specify min_consecutive_ticks")
    hysteresis = HysteresisConfig(
        min_consecutive_ticks=_req_int(hyst_raw, "min_consecutive_ticks", f"{prefix}.hysteresis", min_val=1, max_val=24)
    )

    freshness: FreshnessConfig | None = None
    if "freshness" in raw and raw["freshness"] is not None:
        fresh_raw = raw["freshness"]
        if not isinstance(fresh_raw, Mapping) or set(fresh_raw.keys()) != {"max_age_s"}:
            raise RegistryValidationError(f"{prefix}.freshness: must specify max_age_s")
        freshness = FreshnessConfig(
            max_age_s=_req_int(fresh_raw, "max_age_s", f"{prefix}.freshness", min_val=1, max_val=86400)
        )
    elif source_kind == "api" and handler != "manual":
        raise RegistryValidationError(f"{prefix}.freshness: required for coded API detectors")

    verify_raw = raw["verify"]
    if not isinstance(verify_raw, Mapping) or set(verify_raw.keys()) != {"clears_within_s"}:
        raise RegistryValidationError(f"{prefix}.verify: must specify clears_within_s")
    verify = VerifyConfig(
        clears_within_s=_req_int(verify_raw, "clears_within_s", f"{prefix}.verify", min_val=60, max_val=604800)
    )

    escalate_owner_immediately = _req_bool(raw, "escalate_owner_immediately", prefix, default=False)
    min_escalate = 0 if escalate_owner_immediately else 60
    escalate_after_s = _req_int(raw, "escalate_after_s", prefix, min_val=min_escalate, max_val=604800)
    if escalate_owner_immediately and level != "act-now":
        raise RegistryValidationError(f"{prefix}.escalate_owner_immediately: only allowed on 'act-now' signals")

    egress_owner = raw["egress_owner"]
    if not isinstance(egress_owner, str) or egress_owner not in EGRESS_OWNERS:
        raise RegistryValidationError(f"{prefix}.egress_owner: must be one of {sorted(EGRESS_OWNERS)}")

    runbook = raw["runbook"]
    if not isinstance(runbook, str) or not _RUNBOOK_REF_RE.fullmatch(runbook):
        raise RegistryValidationError(
            f"{prefix}.runbook: must match docs/runbooks/<name>.md#<anchor> (public runbook only)"
        )
    if check_runbooks:
        if repo_root is None:
            raise RegistryValidationError(
                f"{prefix}.runbook: cannot verify {runbook} without a repository checkout (--repo-root)"
            )
        rel_file, anchor = runbook.split("#", 1)
        rb_path = repo_root / rel_file
        if not rb_path.is_file():
            raise RegistryValidationError(f"{prefix}.runbook: file not found: {rel_file}")
        if anchor not in _runbook_anchors(rb_path):
            raise RegistryValidationError(f"{prefix}.runbook: heading #{anchor} not found in {rel_file}")

    review_by = _parse_date(raw["review_by"], f"{prefix}.review_by")

    parent = raw.get("parent")
    if parent is not None and (not isinstance(parent, str) or not _SIGNAL_ID_RE.fullmatch(parent)):
        raise RegistryValidationError(f"{prefix}.parent: must be a valid signal id")

    threshold_keys_raw = raw.get("threshold_keys", [])
    if not isinstance(threshold_keys_raw, list):
        raise RegistryValidationError(f"{prefix}.threshold_keys: must be a list of strings")
    threshold_keys: list[str] = []
    for idx, tk in enumerate(threshold_keys_raw):
        if not isinstance(tk, str) or not _THRESHOLD_KEY_RE.fullmatch(tk):
            raise RegistryValidationError(f"{prefix}.threshold_keys[{idx}]: invalid key {tk!r}")
        threshold_keys.append(tk)

    surfaces_raw = raw.get("surfaces", [])
    if not isinstance(surfaces_raw, list):
        raise RegistryValidationError(f"{prefix}.surfaces: must be a list")
    surfaces: list[SurfaceRef] = []
    for idx, s_raw in enumerate(surfaces_raw):
        if not isinstance(s_raw, Mapping) or set(s_raw.keys()) != {"kind", "ref"}:
            raise RegistryValidationError(f"{prefix}.surfaces[{idx}]: must have keys 'kind' and 'ref'")
        sk, sr = s_raw["kind"], s_raw["ref"]
        if not isinstance(sk, str) or sk not in SURFACE_KINDS:
            raise RegistryValidationError(f"{prefix}.surfaces[{idx}].kind: invalid kind {sk!r}")
        if not isinstance(sr, str) or not sr.strip():
            raise RegistryValidationError(f"{prefix}.surfaces[{idx}].ref: must be a non-empty string")
        surfaces.append(SurfaceRef(kind=sk, ref=sr.strip()))

    return SignalSpec(
        id=sig_id,
        source_kind=source_kind,
        source_ref=source_ref.strip(),
        detector=detector,
        level=level,
        opaque_category=opaque_category,
        owner=owner,
        handler=handler,
        mode=mode,
        limits=limits,
        hysteresis=hysteresis,
        verify=verify,
        escalate_after_s=escalate_after_s,
        runbook=runbook,
        review_by=review_by,
        egress_owner=egress_owner,
        escalate_owner_immediately=escalate_owner_immediately,
        parent=parent,
        freshness=freshness,
        manual_reason=manual_reason,
        learner_visible=_req_bool(raw, "learner_visible", prefix, default=False),
        security_sensitive=_req_bool(raw, "security_sensitive", prefix, default=False),
        lost_data_risk=_req_bool(raw, "lost_data_risk", prefix, default=False),
        threshold_keys=tuple(threshold_keys),
        surfaces=tuple(surfaces),
    )


def _parse_stall_ladder(raw: Any, owners: frozenset[str]) -> StallLadder | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) != {"step_s", "deputy", "cto_deputy", "helper"}:
        raise RegistryValidationError("stall_ladder: must specify step_s, deputy, cto_deputy, and helper")
    for key in ("deputy", "cto_deputy"):
        if not isinstance(raw[key], str) or raw[key] not in owners:
            raise RegistryValidationError(f"stall_ladder.{key}: {raw[key]!r} is not a registered lane")
    if raw["deputy"] == raw["cto_deputy"]:
        raise RegistryValidationError("stall_ladder.cto_deputy: must differ from deputy")
    if not isinstance(raw["helper"], str) or not _SIGNAL_ID_RE.fullmatch(raw["helper"]):
        raise RegistryValidationError("stall_ladder.helper: must be a bot name")
    step_s = _req_int(raw, "step_s", "stall_ladder", min_val=60, max_val=86400)  # not-a-parameter: validation range
    return StallLadder(step_s=step_s, deputy=raw["deputy"], cto_deputy=raw["cto_deputy"], helper=raw["helper"])


def validate_registry_data(
    data: Any,
    *,
    allowed_owners: frozenset[str] | None = None,
    repo_root: Path | None = None,
    check_imports: bool = True,
    check_runbooks: bool = True,
    allow_thresholds: bool = False,
) -> SignalRegistry:
    """Validate a parsed signals.yaml mapping and return a frozen SignalRegistry."""
    if not isinstance(data, Mapping):
        raise RegistryValidationError("signals registry root must be a mapping")
    keys = set(data.keys())
    if missing := sorted(_ROOT_REQUIRED - keys):
        raise RegistryValidationError(f"signals registry missing required root keys: {', '.join(missing)}")
    if unknown := sorted(keys - _ROOT_ALLOWED):
        raise RegistryValidationError(f"signals registry has unknown root keys: {', '.join(unknown)}")

    if data["schema_version"] != REGISTRY_SCHEMA_VERSION:
        raise RegistryValidationError(f"schema_version must be {REGISTRY_SCHEMA_VERSION!r}")

    global_mode = data["global_mode"]
    if global_mode not in {"observe", "propose", "act"}:
        raise RegistryValidationError(f"global_mode must be observe, propose, or act; got {global_mode!r}")

    max_actions_per_tick = _req_int(data, "max_actions_per_tick", "<root>", min_val=1, max_val=100)
    tick_deadline_s = data["tick_deadline_s"]
    if (
        isinstance(tick_deadline_s, bool)
        or not isinstance(tick_deadline_s, (int, float))
        or not math.isfinite(tick_deadline_s)
        or not (10 <= tick_deadline_s <= 240)
    ):
        raise RegistryValidationError("tick_deadline_s: must be a finite number in [10, 240] (strictly under 5 minutes)")
    detector_deadline_s = data["detector_deadline_s"]
    if (
        isinstance(detector_deadline_s, bool)
        or not isinstance(detector_deadline_s, (int, float))
        or not math.isfinite(detector_deadline_s)
        or not (1 <= detector_deadline_s <= tick_deadline_s)
    ):
        raise RegistryValidationError("detector_deadline_s: must be a finite number in [1, tick_deadline_s]")
    direct_alert_cooldown_s = _req_int(data, "direct_alert_cooldown_s", "<root>", min_val=60, max_val=86400)

    thresholds_raw = data.get("thresholds", {})
    if not isinstance(thresholds_raw, Mapping):
        raise RegistryValidationError("thresholds: must be a mapping")
    if thresholds_raw and not allow_thresholds:
        raise RegistryValidationError(
            "thresholds: public signals.yaml must not contain numeric thresholds; supply thresholds via private overlay"
        )
    thresholds: dict[str, Any] = {}
    for tk, tv in thresholds_raw.items():
        if not isinstance(tk, str) or not _THRESHOLD_KEY_RE.fullmatch(tk):
            raise RegistryValidationError(f"thresholds.{tk}: invalid key")
        if isinstance(tv, bool) or not isinstance(tv, (int, float)) or not math.isfinite(tv):
            raise RegistryValidationError(f"thresholds.{tk}: must be a finite number")
        thresholds[tk] = float(tv)

    raw_signals = data["signals"]
    if not isinstance(raw_signals, list) or not raw_signals:
        raise RegistryValidationError("signals must be a non-empty list")

    owners = allowed_owners if allowed_owners is not None else registered_owner_lanes()
    root = resolve_repo_root(repo_root)
    specs: list[SignalSpec] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(raw_signals):
        spec = _validate_signal_entry(
            entry,
            index,
            allowed_owners=owners,
            repo_root=root,
            check_imports=check_imports,
            check_runbooks=check_runbooks,
        )
        if spec.id in seen_ids:
            raise RegistryValidationError(f"duplicate signal id: {spec.id!r}")
        seen_ids.add(spec.id)
        specs.append(spec)

    stall_ladder = _parse_stall_ladder(data.get("stall_ladder"), owners)
    if stall_ladder is None and any(spec.level == "stalled" for spec in specs):
        raise RegistryValidationError("stall_ladder: required when a signal has level 'stalled'")

    # Validate parent references (must exist and never form a cycle).
    parent_map = {spec.id: spec.parent for spec in specs}
    for spec in specs:
        if spec.parent is None:
            continue
        if spec.parent not in seen_ids:
            raise RegistryValidationError(f"signals[{spec.id}].parent: unknown signal id {spec.parent!r}")
        cursor: str | None = spec.parent
        visited = {spec.id}
        while cursor is not None:
            if cursor in visited:
                raise RegistryValidationError(f"signals[{spec.id}].parent: cycle detected")
            visited.add(cursor)
            cursor = parent_map.get(cursor)

    raw_exempt = data["exempt_surfaces"]
    if not isinstance(raw_exempt, list):
        raise RegistryValidationError("exempt_surfaces must be a list")
    exempt: list[ExemptSurface] = []
    for idx, item in enumerate(raw_exempt):
        if not isinstance(item, Mapping) or set(item.keys()) != {"kind", "ref", "reason"}:
            raise RegistryValidationError(f"exempt_surfaces[{idx}]: must have keys 'kind', 'ref', and 'reason'")
        kind, ref, reason = item["kind"], item["ref"], item["reason"]
        if not isinstance(kind, str) or kind not in SURFACE_KINDS:
            raise RegistryValidationError(f"exempt_surfaces[{idx}].kind: invalid kind {kind!r}")
        if not isinstance(ref, str) or not ref.strip():
            raise RegistryValidationError(f"exempt_surfaces[{idx}].ref: must be a non-empty string")
        if not isinstance(reason, str) or not reason.strip():
            raise RegistryValidationError(f"exempt_surfaces[{idx}].reason: must be a non-empty string")
        exempt.append(ExemptSurface(kind=kind, ref=ref.strip(), reason=reason.strip()))

    canonical = json.dumps(data, sort_keys=True, default=str).encode("utf-8")
    version_sha256 = hashlib.sha256(canonical).hexdigest()

    return SignalRegistry(
        schema_version=REGISTRY_SCHEMA_VERSION,
        version_sha256=version_sha256,
        global_mode=global_mode,
        max_actions_per_tick=max_actions_per_tick,
        tick_deadline_s=float(tick_deadline_s),
        detector_deadline_s=float(detector_deadline_s),
        direct_alert_cooldown_s=direct_alert_cooldown_s,
        signals=tuple(specs),
        exempt_surfaces=tuple(exempt),
        thresholds=thresholds,
        stall_ladder=stall_ladder,
    )


def merge_overlay_data(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a private overlay mapping onto the public signals.yaml mapping.

    An overlay may supply ``thresholds``, override ``global_mode`` (tightening to observe
    or runtime mode), and append private ``signals`` or ``exempt_surfaces``.
    """
    merged: dict[str, Any] = dict(base)
    if "global_mode" in overlay:
        merged["global_mode"] = overlay["global_mode"]
    if "thresholds" in overlay:
        if not isinstance(overlay["thresholds"], Mapping):
            raise RegistryValidationError("overlay thresholds must be a mapping")
        merged["thresholds"] = {**dict(base.get("thresholds") or {}), **dict(overlay["thresholds"])}
    if "signals" in overlay:
        if not isinstance(overlay["signals"], list):
            raise RegistryValidationError("overlay signals must be a list")
        merged["signals"] = [*list(base.get("signals") or ()), *list(overlay["signals"])]
    if "exempt_surfaces" in overlay:
        if not isinstance(overlay["exempt_surfaces"], list):
            raise RegistryValidationError("overlay exempt_surfaces must be a list")
        merged["exempt_surfaces"] = [*list(base.get("exempt_surfaces") or ()), *list(overlay["exempt_surfaces"])]
    return merged


def load_registry(
    *,
    registry_path: Path | None = None,
    overlay_path: Path | None = None,
    allowed_owners: frozenset[str] | None = None,
    repo_root: Path | None = None,
    check_imports: bool = True,
    check_runbooks: bool = True,
) -> SignalRegistry:
    """Load the packaged signals.yaml via config_layer (or an explicit path) plus optional private overlay."""
    base_data = load_yaml_strict(registry_path) if registry_path is not None else load_config_data("signals.yaml")
    if not isinstance(base_data, Mapping):
        raise RegistryValidationError("signals registry root must be a mapping")
    allow_thresholds = False
    merged: Mapping[str, Any] = base_data
    if overlay_path is not None:
        overlay_data = load_yaml_strict(overlay_path)
        if not isinstance(overlay_data, Mapping):
            raise RegistryValidationError("overlay root must be a mapping")
        merged = merge_overlay_data(base_data, overlay_data)
        allow_thresholds = True
    elif isinstance(base_data.get("thresholds"), Mapping) and base_data["thresholds"]:
        # Runtime config_layer override (e.g. /etc/machinery/config/signals.yaml) may inject thresholds.
        allow_thresholds = True
    return validate_registry_data(
        merged,
        allowed_owners=allowed_owners,
        repo_root=repo_root,
        check_imports=check_imports,
        check_runbooks=check_runbooks,
        allow_thresholds=allow_thresholds,
    )
