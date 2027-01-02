"""Load and structurally validate the canonical fleet model catalog."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from shlex import split as shell_split
from typing import TYPE_CHECKING, Any

import yaml

# Launchers invoke this file directly, without a repository PYTHONPATH.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
if __name__ == "__main__":
    # Delegate before defining a second ModelCatalogError class. Role validation
    # and launcher entry points must use the same package module instance.
    from lu_machinery.review.model_catalog import _main as package_main

    raise SystemExit(package_main())

if TYPE_CHECKING:
    from lu_machinery.review.role_resolution import RoleResolution

_LOG = logging.getLogger(__name__)
CATALOG_PATH = Path(__file__).resolve().parents[1] / "config" / "model_catalog.yaml"
PROJECT_ROOT = CATALOG_PATH.parents[2]
CATALOG_SCHEMA_VERSIONS = {"legacy": "model-catalog.v1", "routing": "model-catalog.v1.1"}
SUPPORTED_SCHEMA_VERSIONS = frozenset(CATALOG_SCHEMA_VERSIONS.values())
VALID_LIFECYCLES = frozenset({"active", "fallback", "hold", "retired"})
VALID_RISKS = frozenset({"low", "medium", "high", "critical"})
VALID_REVIEW_PROFILES = frozenset({"code", "infra"})
REVIEW_SELECTION_PROFILES = VALID_REVIEW_PROFILES | {"ukrainian"}
MECHANICAL_FAMILIES = frozenset({"routine_mechanical", "mechanical_classification", "readonly_recon"})
MECHANICAL_ROLES = MECHANICAL_FAMILIES | {"mechanical_only", "bounded_implementation"}
# ``review_scheduler.activity_roles`` keys (#9583): ``review`` admits a review,
# critique or approval of record; ``consult`` admits an ACP ask, consult or
# discussion together with the ``review`` roles.
REVIEW_ACTIVITY = "review"
CONSULT_ACTIVITY = "consult"
ACTIVITIES = frozenset({REVIEW_ACTIVITY, CONSULT_ACTIVITY})
EXPECTED_SELECTION_ORDER = [
    "independence_and_hard_gates",
    "primary_before_last_resort",
    "profile_risk_suitability",
    "review_quality_tier",
    "health_and_quota_within_tier",
    "cost_within_equivalent_fit",
]
GLM_ROUTE_FIELDS = (
    "glmcc_alias",
    "platform_model_id",
    "coding_model_id",
    "context_profile",
)
VALID_CODEX_EFFORTS = frozenset({
    "low", "medium", "high", "xhigh", "max",  # not-a-parameter: closed validation vocabulary for catalog effort tokens
})
VALID_DISPATCH_MODES = frozenset({"read-only", "workspace-write", "danger"})
EXECUTION_ROUTE_KEYS = frozenset(
    {"advisor", "preferred_worker", "autonomous_fallback", "review_boundary"}
)
ADVISOR_KEYS = frozenset({"model_id", "effort", "role", "output_fields"})
PREFERRED_WORKER_KEYS = frozenset(
    {"model_id", "effort", "requires", "task_types", "escalate_to", "prohibited_decisions", "escalation_triggers"}
)
BOUNDED_WORKER_REQUIRES = frozenset({"complete_advisory_envelope", "objective_scope_ceiling"})
FALLBACK_KEYS = frozenset({"model_id", "effort", "when"})
REVIEW_BOUNDARY_KEYS = frozenset(
    {"advisory_family", "advisory_satisfies_cross_family_review", "independent_cross_family_review_required"}
)
ADVISOR_OUTPUT_FIELDS = [
    "task_contract",
    "owned_paths",
    "max_changed_files",
    "max_non_test_loc",
    "constraints",
    "risk_boundaries",
    "acceptance_evidence",
    "escalation_triggers",
]
ADVISORY_ROLES_KEY = "advisory_roles"
ADVISORY_ROLE_KEYS = frozenset({"effort", "fence", "output_fields"})
BOUNDED_ADVISORY_ENVELOPE_ROLE = "bounded_advisory_envelope"
# Role -> (fence label, exact typed-object fields, active holder families) the catalog entry must declare.
ADVISORY_ROLE_SHAPES = {
    # The envelope has one advisor, the bounded_advisor seat's model, not a non-author pair.
    BOUNDED_ADVISORY_ENVELOPE_ROLE: ("advisory-envelope", ADVISOR_OUTPUT_FIELDS, 1),
}
LUNA_TASK_TYPES = frozenset({"bounded_implementation", "bounded_investigation"})
LUNA_PROHIBITED_DECISIONS = frozenset(
    {"consequential_architecture", "security", "release", "high_risk_go_no_go"}
)
LUNA_ESCALATION_TRIGGERS = frozenset(
    {
        "scope_ceiling_exceeded",
        "unresolved_consequential_ambiguity",
        "broader_integration",
        "final_disposition",
    }
)
CURSOR_AUTO_EXPECTED_ATTESTATION_RULE: str = "driver_of_record_requires_attested_resolved_model"
CURSOR_AUTO_EXPECTED_RESOLUTION: str = "cursor_family"
# Cursor Auto has no approved driver pin. C-5307 restores only the explicit
# Grok review wire pin below, without reinstating the Auto allowlist.
CURSOR_AUTO_EXPECTED_ALLOWLIST: tuple[str, ...] = ()
# Operator decision 2026-09-30 (#9274): Cursor Auto runs only a well-defined coding
# task; every other Cursor use runs the seat's concrete pin or another allowlisted pin.
CURSOR_AUTO_EXPECTED_SCOPE: str = "write_implementation_dispatch_with_green_dor"
# Typed refusal reasons for Cursor model selection.
CURSOR_AUTO_OUTSIDE_CODING_TASK_CODE = "cursor_auto_outside_coding_task"
CURSOR_MODEL_UNPINNED_CODE = "cursor_model_unpinned"
CURSOR_MODEL_NOT_APPROVED_CODE = "cursor_model_not_approved"
# C-5307 restores the exact pre-4ee3de75 explicit review pin.
CURSOR_APPROVED_WIRE_PINS: frozenset[str] = frozenset({
    "grok-4.7-high",  # not-a-parameter: C-5307 approves this exact Cursor wire, independent of adapter defaults
})
_DEEPSEEK_CODING_PIN = "deepseek-v4.1-flash"  # not-a-parameter: P2 authorizes only this identity, even after overrides
# Typed refusal when Cursor has no approved model pin at all.
CURSOR_NO_APPROVED_PIN_CODE = "cursor_no_approved_model_pin"
# Families never pinned as formal reviewers on the Cursor endpoint (#9488):
# Composer shares the Kimi lineage (never a reviewer), Gemini never reviews
# code, DeepSeek is excluded, and the decision admits non-Anthropic models only.
CURSOR_FORMAL_REVIEW_EXCLUDED_FAMILIES = frozenset({"moonshot", "google", "deepseek", "anthropic"})


# The model families and CLI programs whose fast variants the fleet never runs (#3980).
_FAST_LOCKED_AGENTS = frozenset({"grok", "grok-build", "cursor"})
OBSERVED_NAME_KEYS = frozenset({"selector", "reported"})


class ModelCatalogError(ValueError):
    """The model catalog is missing or violates its structural contract."""


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ModelCatalogError(f"{label} must be a mapping")
    return value


def _require_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelCatalogError(f"{label} must be a non-empty string")
    return value.strip()


def _require_string_list(value: Any, label: str, *, allow_empty: bool = False) -> list[str]:
    if (
        not isinstance(value, list)
        or (not value and not allow_empty)
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        qualifier = "a list" if allow_empty else "a non-empty list"
        raise ModelCatalogError(f"{label} must be {qualifier} of strings")
    return [item.strip() for item in value]


def _require_exact_keys(value: dict[str, Any], expected: frozenset[str], label: str) -> None:
    if set(value) != expected:
        raise ModelCatalogError(f"{label} must define exactly {sorted(expected)}")


def _require_active_execution_model(models: dict[str, Any], value: Any, label: str) -> str:
    model_id = _require_string(value, label)
    if model_id not in models:
        raise ModelCatalogError(f"{label} references unknown model {model_id!r}")
    if models[model_id]["lifecycle"] != "active":
        raise ModelCatalogError(f"{label} must reference an active model")
    _require_routable_model(models, model_id, label)
    return model_id


def _require_routable_model(
    models: dict[str, Any], value: Any, label: str, *, deepseek_execution: bool = False,
) -> str:
    """Validate an executable reference while preserving historical model records."""
    model_id = _require_string(value, label)
    if model_id not in models:
        raise ModelCatalogError(f"{label} references unknown model {model_id!r}")
    model = models[model_id]
    if model["lifecycle"] == "retired":
        raise ModelCatalogError(f"{label} references retired model {model_id!r}")
    if model["family"] == "deepseek" and model_id != _DEEPSEEK_CODING_PIN:
        raise ModelCatalogError(f"{label}: only {_DEEPSEEK_CODING_PIN} is admitted for DeepSeek coding by core.md P2")
    if model["family"] == "deepseek" and not deepseek_execution:
        raise ModelCatalogError(f"{label}: DeepSeek is admitted only for opencode coding execution by core.md P2")
    return model_id


def _require_execution_effort(value: Any, label: str) -> None:
    effort = _require_string(value, label)
    if effort not in VALID_CODEX_EFFORTS:
        raise ModelCatalogError(f"{label} must be one of {sorted(VALID_CODEX_EFFORTS)}")


def _advisory_role_holders(models: dict[str, Any], role: str) -> dict[str, tuple[str, ...]]:
    """Family -> the active models holding ``role``."""
    holders: dict[str, tuple[str, ...]] = {}
    for model_id, model in models.items():
        if model.get("lifecycle") == "active" and role in model.get("roles", []):
            holders[model["family"]] = (*holders.get(model["family"], ()), model_id)
    return holders


def _validate_advisory_roles(raw: Any, models: dict[str, Any]) -> None:
    # Bounded admission reads the envelope role from this section, so it is required.
    roles = _require_mapping(raw, ADVISORY_ROLES_KEY)
    if set(roles) != set(ADVISORY_ROLE_SHAPES):
        raise ModelCatalogError(f"{ADVISORY_ROLES_KEY} must define exactly {sorted(ADVISORY_ROLE_SHAPES)}")
    for role, (fence, fields, holder_families) in ADVISORY_ROLE_SHAPES.items():
        label = f"{ADVISORY_ROLES_KEY}.{role}"
        entry = _require_mapping(roles[role], label)
        _require_exact_keys(entry, ADVISORY_ROLE_KEYS, label)
        _require_execution_effort(entry["effort"], f"{label}.effort")
        if entry["fence"] != fence:
            raise ModelCatalogError(f"{label}.fence must be {fence!r}")
        if entry["output_fields"] != fields:
            raise ModelCatalogError(f"{label}.output_fields must be exactly {fields!r}")
        if len(_advisory_role_holders(models, role)) < holder_families:
            raise ModelCatalogError(
                f"{label} needs active holders in {holder_families} "
                f"{'family' if holder_families == 1 else 'families'}"
                + (", so a non-author advisor exists (operator-expectations item 12)" if holder_families > 1 else "")
            )


def _validate_envelope_role_agrees(catalog: dict[str, Any]) -> None:
    """The bounded advisor's duplicated effort and output fields equal the one ``advisory_roles`` entry."""
    advisor = catalog["execution_routing"]["sol_advised_bounded"]["advisor"]
    entry = catalog[ADVISORY_ROLES_KEY][BOUNDED_ADVISORY_ENVELOPE_ROLE]
    if advisor["role"] != BOUNDED_ADVISORY_ENVELOPE_ROLE or any(
        advisor[field] != entry[field] for field in ("effort", "output_fields")
    ):
        raise ModelCatalogError(
            f"execution_routing.sol_advised_bounded.advisor must agree with {ADVISORY_ROLES_KEY}."
            f"{BOUNDED_ADVISORY_ENVELOPE_ROLE} on role, effort and output_fields"
        )


def _validate_execution_routing(raw: Any, models: dict[str, Any]) -> None:
    execution_routing = _require_mapping(raw, "execution_routing")
    if "short_rules" in execution_routing:
        short_rules = _require_mapping(execution_routing["short_rules"], "execution_routing.short_rules")
        _require_active_execution_model(models, short_rules.get("model_id"), "execution_routing.short_rules.model_id")
    route = _require_mapping(execution_routing.get("sol_advised_bounded"), "execution_routing.sol_advised_bounded")
    _require_exact_keys(route, EXECUTION_ROUTE_KEYS, "execution_routing.sol_advised_bounded")

    advisor = _require_mapping(route["advisor"], "execution_routing.sol_advised_bounded.advisor")
    _require_exact_keys(advisor, ADVISOR_KEYS, "execution_routing.sol_advised_bounded.advisor")
    advisor_model_id = _require_active_execution_model(
        models,
        advisor["model_id"],
        "execution_routing.sol_advised_bounded.advisor.model_id",
    )
    _require_execution_effort(advisor["effort"], "execution_routing.sol_advised_bounded.advisor.effort")
    if advisor["role"] != "bounded_advisory_envelope":
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.advisor.role must be 'bounded_advisory_envelope'"
        )
    if advisor["role"] not in models[advisor_model_id]["roles"]:
        # #9583: the advisor seat reads the advisor model's catalog roles.
        raise ModelCatalogError(
            f"execution_routing.sol_advised_bounded.advisor.model_id {advisor_model_id!r} does not hold "
            f"the {advisor['role']!r} role"
        )
    if advisor["output_fields"] != ADVISOR_OUTPUT_FIELDS:
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.advisor.output_fields must be exactly "
            f"{ADVISOR_OUTPUT_FIELDS!r}"
        )

    preferred = _require_mapping(route["preferred_worker"], "execution_routing.sol_advised_bounded.preferred_worker")
    _require_exact_keys(preferred, PREFERRED_WORKER_KEYS, "execution_routing.sol_advised_bounded.preferred_worker")
    _require_active_execution_model(
        models,
        preferred["model_id"],
        "execution_routing.sol_advised_bounded.preferred_worker.model_id",
    )
    _require_execution_effort(preferred["effort"], "execution_routing.sol_advised_bounded.preferred_worker.effort")
    for field in ("requires", "task_types", "prohibited_decisions", "escalation_triggers"):
        _require_string_list(preferred[field], f"execution_routing.sol_advised_bounded.preferred_worker.{field}")
    if set(preferred["requires"]) != BOUNDED_WORKER_REQUIRES:
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.preferred_worker.requires must bind a complete envelope "
            "and objective scope ceiling"
        )
    expected_luna_sets = {
        "task_types": LUNA_TASK_TYPES,
        "prohibited_decisions": LUNA_PROHIBITED_DECISIONS,
        "escalation_triggers": LUNA_ESCALATION_TRIGGERS,
    }
    for field, expected in expected_luna_sets.items():
        if set(preferred[field]) != expected:
            raise ModelCatalogError(
                f"execution_routing.sol_advised_bounded.preferred_worker.{field} must include exactly "
                f"{sorted(expected)}"
            )
    _require_active_execution_model(
        models,
        preferred["escalate_to"],
        "execution_routing.sol_advised_bounded.preferred_worker.escalate_to",
    )

    # This section describes the explicit-envelope route for the preferred worker (#9275).
    # The narrow driver-brief route (#10919) is validated separately at dispatch and replay.
    # Gemini 3.8 Flash High is not on this route (#12291).
    if advisor_model_id == preferred["model_id"]:
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.advisor.model_id must not be a bounded worker model"
        )

    fallback = _require_mapping(
        route["autonomous_fallback"],
        "execution_routing.sol_advised_bounded.autonomous_fallback",
    )
    _require_exact_keys(fallback, FALLBACK_KEYS, "execution_routing.sol_advised_bounded.autonomous_fallback")
    _require_active_execution_model(
        models,
        fallback["model_id"],
        "execution_routing.sol_advised_bounded.autonomous_fallback.model_id",
    )
    _require_execution_effort(fallback["effort"], "execution_routing.sol_advised_bounded.autonomous_fallback.effort")
    _require_string_list(fallback["when"], "execution_routing.sol_advised_bounded.autonomous_fallback.when")

    boundary = _require_mapping(route["review_boundary"], "execution_routing.sol_advised_bounded.review_boundary")
    _require_exact_keys(boundary, REVIEW_BOUNDARY_KEYS, "execution_routing.sol_advised_bounded.review_boundary")
    advisory_family = _require_string(
        boundary["advisory_family"],
        "execution_routing.sol_advised_bounded.review_boundary.advisory_family",
    )
    if advisory_family != models[advisor_model_id]["family"]:
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.review_boundary.advisory_family must match the advisor model family"
        )
    if boundary["advisory_satisfies_cross_family_review"] is not False:
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.review_boundary.advisory_satisfies_cross_family_review must remain false"
        )
    if boundary["independent_cross_family_review_required"] is not True:
        raise ModelCatalogError(
            "execution_routing.sol_advised_bounded.review_boundary.independent_cross_family_review_required must remain true"
        )


def _validate_orchestrator_seats(raw: Any, models: dict[str, Any], catalog: dict[str, Any]) -> None:
    seats = _require_mapping(raw, "orchestrator_seats")
    for seat_name, raw_seat in seats.items():
        _require_string(seat_name, "orchestrator seat name")
        seat = _require_mapping(raw_seat, f"orchestrator_seats.{seat_name}")
        for key in ("model_id", "escalate_model_id", "fallback_model_id"):
            pin = seat.get(key)
            if isinstance(pin, str) and "mechanical_only" in models.get(pin, {}).get("roles", []):
                raise ModelCatalogError("mechanical-only models never hold driver seats")
        for field in ("model_id", "effort", "escalate_model_id", "escalate_effort"):
            _require_string(seat.get(field), f"orchestrator_seats.{seat_name}.{field}")
        esc_model = seat["escalate_model_id"]
        if esc_model not in models:
            raise ModelCatalogError(
                f"orchestrator_seats.{seat_name}.escalate_model_id references unknown model {esc_model!r}"
            )
        if models[esc_model]["lifecycle"] != "active":
            raise ModelCatalogError(f"orchestrator_seats.{seat_name}.escalate_model_id must reference an active model")
        _require_routable_model(models, esc_model, f"orchestrator_seats.{seat_name}.escalate_model_id")
        if "fallback_model_id" in seat:
            fallback = _require_string(seat["fallback_model_id"], f"orchestrator_seats.{seat_name}.fallback_model_id")
            _require_routable_model(models, fallback, f"orchestrator_seats.{seat_name}.fallback_model_id")

        if "session_models" in seat:
            for model in _require_string_list(seat["session_models"], f"orchestrator_seats.{seat_name}.session_models"):
                _require_active_execution_model(models, model, f"orchestrator_seats.{seat_name}.session_models")

        if seat_name == "cursor":
            model_id = seat["model_id"]
            allowlist = _require_string_list(
                seat.get("auto_allowlist"),
                "orchestrator_seats.cursor.auto_allowlist",
            )
            expected_allowlist = _cursor_role_pins(catalog)
            if tuple(allowlist) != expected_allowlist:
                raise ModelCatalogError(
                    f"orchestrator_seats.cursor.auto_allowlist must equal exactly {list(expected_allowlist)}, got {allowlist}"
                )
            if model_id not in allowlist:
                raise ModelCatalogError(
                    f"orchestrator_seats.cursor.model_id must be a concrete pin from auto_allowlist {allowlist}, got {model_id!r}"
                )
            auto_scope = _require_string(seat.get("auto_scope"), "orchestrator_seats.cursor.auto_scope")
            if auto_scope != CURSOR_AUTO_EXPECTED_SCOPE:
                raise ModelCatalogError(
                    f"orchestrator_seats.cursor.auto_scope must be {CURSOR_AUTO_EXPECTED_SCOPE!r}, got {auto_scope!r}"
                )
            for allowed in allowlist:
                if allowed not in models:
                    raise ModelCatalogError(
                        f"orchestrator_seats.cursor.auto_allowlist references unknown model {allowed!r}"
                    )
                if models[allowed]["lifecycle"] != "active":
                    raise ModelCatalogError(
                        f"orchestrator_seats.cursor.auto_allowlist must reference active models, got {allowed!r}"
                    )
            attestation_rule = _require_string(
                seat.get("attestation_rule"),
                "orchestrator_seats.cursor.attestation_rule",
            )
            if attestation_rule != CURSOR_AUTO_EXPECTED_ATTESTATION_RULE:
                raise ModelCatalogError(
                    f"orchestrator_seats.cursor.attestation_rule must be {CURSOR_AUTO_EXPECTED_ATTESTATION_RULE!r}, got {attestation_rule!r}"
                )
            resolution = _require_string(
                seat.get("unknown_auto_family_resolution"),
                "orchestrator_seats.cursor.unknown_auto_family_resolution",
            )
            if resolution != CURSOR_AUTO_EXPECTED_RESOLUTION:
                raise ModelCatalogError(
                    f"orchestrator_seats.cursor.unknown_auto_family_resolution must be {CURSOR_AUTO_EXPECTED_RESOLUTION!r}, got {resolution!r}"
                )
            union_families = _require_string_list(
                seat.get("unknown_auto_union_families"),
                "orchestrator_seats.cursor.unknown_auto_union_families",
            )
            expected_families = sorted({models[m]["family"] for m in allowlist})
            if sorted(union_families) != expected_families:
                raise ModelCatalogError(
                    f"orchestrator_seats.cursor.unknown_auto_union_families must match allowlist model families {expected_families}, got {sorted(union_families)}"
                )
        else:
            model_id = seat["model_id"]
            if model_id not in models:
                raise ModelCatalogError(
                    f"orchestrator_seats.{seat_name}.model_id references unknown model {model_id!r}"
                )
            if models[model_id]["lifecycle"] != "active":
                raise ModelCatalogError(f"orchestrator_seats.{seat_name}.model_id must reference an active model")
            _require_routable_model(models, model_id, f"orchestrator_seats.{seat_name}.model_id")


def _iso_utc(value: str) -> bool:
    """Whether ``value`` is an ISO-8601 timestamp with an explicit offset."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _validate_review_scheduler(raw: Any, models: dict[str, Any]) -> None:
    if raw is None:
        return
    scheduler = _require_mapping(raw, "review_scheduler")
    lesson_paths = scheduler.get("lesson_content_paths", {})
    if not isinstance(lesson_paths, dict) or not all(
        isinstance(repository, str) and repository.count("/") == 1
        and isinstance(globs, list) and globs and all(isinstance(glob, str) and glob.strip() for glob in globs)
        for repository, globs in lesson_paths.items()
    ):
        raise ModelCatalogError(
            "review_scheduler.lesson_content_paths must map owner/name repositories to non-empty lists of path globs"
        )
    endpoints = _require_mapping(scheduler.get("endpoints"), "review_scheduler.endpoints")
    for name, raw_ep in endpoints.items():
        ep = _require_mapping(raw_ep, f"review_scheduler.endpoints.{name}")
        ep_models = ep.get("models", [])
        if not isinstance(ep_models, list):
            raise ModelCatalogError(f"review_scheduler.endpoints.{name}.models must be a list")
        for m in ep_models:
            if not isinstance(m, str) or not m.strip():
                raise ModelCatalogError(f"review_scheduler.endpoints.{name}.models contains invalid model id")
            if m.casefold() in {"auto", "cursor:auto"}:
                raise ModelCatalogError(
                    f"review_scheduler.endpoints.{name}.models cannot treat {m!r} as a formal review identity"
                )
            _require_routable_model(models, m, f"review_scheduler.endpoints.{name}.models")
        audit = ep.get("approval_audit")
        if audit is not None and not (
            isinstance(audit, dict)
            and set(audit) == {"sample_size", "since"}
            and type(audit["sample_size"]) is int
            and audit["sample_size"] > 0
            and isinstance(audit["since"], str)
            and _iso_utc(audit["since"])
        ):
            raise ModelCatalogError(
                f"review_scheduler.endpoints.{name}.approval_audit needs a positive sample_size and an ISO UTC since"
            )
        if name == "cursor" and ep.get("formal_review_eligible") is True:
            # Operator decision 2026-10-02 (#9488): the multi-model harness is a
            # formal reviewer only for the concrete models it pins.
            if not ep_models:
                raise ModelCatalogError(
                    "review_scheduler.endpoints.cursor needs an explicit models pin to be formal_review_eligible"
                )
            for m in ep_models:
                family = models[resolve_catalog_model_id(m, {"models": models})]["family"]
                if family in CURSOR_FORMAL_REVIEW_EXCLUDED_FAMILIES:
                    raise ModelCatalogError(
                        f"review_scheduler.endpoints.cursor.models cannot pin {m!r}: "
                        f"{family} models are not formal reviewers through Cursor"
                    )
    risk_models = scheduler.get("risk_reviewer_models", {})
    _require_mapping(risk_models, "review_scheduler.risk_reviewer_models")
    for risk, allowed in risk_models.items():
        label = f"review_scheduler.risk_reviewer_models.{risk}"
        if risk not in VALID_RISKS:
            raise ModelCatalogError(f"{label}: unknown risk; expected one of {sorted(VALID_RISKS)}")
        if not isinstance(allowed, list) or not allowed:
            raise ModelCatalogError(f"{label} must be a non-empty list of model ids")
        for model_id in allowed:
            _require_routable_model(models, model_id, label)
    activity_roles = _require_mapping(scheduler.get("activity_roles"), "review_scheduler.activity_roles")
    if set(activity_roles) != ACTIVITIES:
        raise ModelCatalogError(f"review_scheduler.activity_roles must define exactly {sorted(ACTIVITIES)}")
    held = {role for model in models.values() for role in model.get("roles", [])}
    for activity, roles in activity_roles.items():
        for role in _require_string_list(roles, f"review_scheduler.activity_roles.{activity}"):
            if role not in held:
                raise ModelCatalogError(f"review_scheduler.activity_roles.{activity} names {role!r}, which no model holds")


def _validate_activity_role_holders(catalog: dict[str, Any]) -> None:
    """Every formal reviewer holds a role the review activity admits (#9583)."""
    scheduler = catalog.get("review_scheduler")
    if scheduler is None:
        return
    references = [(f"review_candidates.{name}", entry["model_id"]) for name, entry in catalog["review_candidates"].items()]
    references += [
        (f"review_scheduler.endpoints.{name}.models", model_id)
        for name, endpoint in scheduler["endpoints"].items()
        if endpoint.get("formal_review_eligible") is True
        for model_id in endpoint.get("models") or []
    ]
    references += [
        (f"review_scheduler.risk_reviewer_models.{risk}", model_id)
        for risk, allowed in scheduler.get("risk_reviewer_models", {}).items()
        for model_id in allowed
    ]
    for label, model_id in references:
        # Structural validation must still load after a temporary seat expires.
        if "red_team_only" in catalog["models"][model_id]:
            if not set(catalog["models"][model_id]["roles"]) & set(scheduler["activity_roles"][REVIEW_ACTIVITY]):
                raise ModelCatalogError(f"{label}: model holds no review role")
        elif refusal := activity_role_refusal(model_id, REVIEW_ACTIVITY, catalog):
            raise ModelCatalogError(f"{label}: {refusal}")
    from lu_machinery.review.ukrainian_seats import eligible_ukrainian_seat

    for name, candidate in catalog["review_candidates"].items():
        if "ukrainian" not in candidate["review_profiles"]:
            continue
        model_id = candidate["model_id"]
        model = catalog["models"][model_id]
        if (
            not eligible_ukrainian_seat(candidate["route"], model["family"], model_id)
            or "ukrainian_review" not in model["roles"]
        ):
            raise ModelCatalogError(f"review_candidates.{name} is not an eligible Ukrainian review route")



def invocation_model(invocation: str) -> str | None:
    """The value of the first ``--model`` flag in ``invocation``, or None."""
    parts = shell_split(invocation)
    for index, part in enumerate(parts):
        flag, separator, value = part.partition("=")
        if flag == "--model":
            return value if separator else (parts[index + 1] if index + 1 < len(parts) else None)
    return None


def _validate_cursor_review_seats(catalog: dict[str, Any]) -> None:
    """A formal Cursor seat dispatches its runtime-attestable high-effort slug.

    Cursor reports the model the run actually used; ``record_cf_verdict`` maps
    only that high-effort report back to the catalog id, so the seat must
    dispatch ``<model>-high`` (a bare id runs a different variant).
    """
    endpoint = (catalog.get("review_scheduler") or {}).get("endpoints", {}).get("cursor") or {}
    if endpoint.get("formal_review_eligible") is not True:
        return
    pinned = set(endpoint.get("models", []))
    for name, candidate in catalog["review_candidates"].items():
        if candidate.get("route") != "cursor" or candidate["model_id"] not in pinned:
            continue
        slug = f"{candidate['model_id']}-high"
        if invocation_model(candidate["invocation"]) != slug:
            raise ModelCatalogError(
                f"review_candidates.{name}.invocation must dispatch the runtime-attestable Cursor slug {slug!r}"
            )


def _validate_formal_cf_defaults(raw: Any, models: dict[str, Any]) -> None:
    if raw is None:
        return
    defaults = _require_mapping(raw, "formal_cf_defaults")
    for name, raw_def in defaults.items():
        entry = _require_mapping(raw_def, f"formal_cf_defaults.{name}")
        model_id = entry.get("model_id")
        if isinstance(model_id, str) and model_id.casefold() in {"auto", "cursor:auto"}:
            raise ModelCatalogError(f"formal_cf_defaults.{name}.model_id cannot use {model_id!r} as formal CF default")
        for field in ("model_id", "escalate_model_id", "fallback_model_id"):
            if field in entry:
                _require_routable_model(models, entry[field], f"formal_cf_defaults.{name}.{field}")
        for member in _require_string_list(
            entry.get("family_models", []), f"formal_cf_defaults.{name}.family_models", allow_empty=True
        ):
            _require_routable_model(models, member, f"formal_cf_defaults.{name}.family_models")


def _lane_catalog_transport(catalog: dict[str, Any], lane: str) -> str | None:
    endpoints = (catalog.get("review_scheduler") or {}).get("endpoints") or {}
    endpoint = endpoints.get(lane) if isinstance(endpoints, dict) else None
    if not isinstance(endpoint, dict):
        return None
    transport = endpoint.get("catalog_transport")
    if isinstance(transport, str) and transport.strip():
        return transport.strip()
    return None


def _invocation_uses_model(invocation: str, model: str) -> bool:
    parts = invocation.split()
    return any(
        part == "--model" and index + 1 < len(parts) and parts[index + 1] == model for index, part in enumerate(parts)
    )


def substitution_model_admitted(catalog: dict[str, Any], lane: str, model: str) -> bool:
    """True when ``lane`` may be invoked with ``model``.

    A catalog model is admitted when its transports include the lane's
    ``catalog_transport`` and it is not retired. A Cursor CLI slug that is not
    itself a catalog id is admitted when a review candidate for that route
    invokes it with ``--model``.
    """
    if retired_model_refusal(model, catalog):
        return False
    canonical_id = resolve_catalog_model_id(model, catalog)
    if canonical_id and catalog["models"][canonical_id]["family"] == "deepseek":
        return False
    transport = _lane_catalog_transport(catalog, lane)
    models = catalog.get("models") or {}
    if transport and isinstance(models, dict):
        entry = models.get(model)
        if not isinstance(entry, dict):
            for candidate in models.values():
                aliases = candidate.get("aliases") if isinstance(candidate, dict) else None
                if isinstance(aliases, list) and model in aliases:
                    entry = candidate
                    break
        if (
            isinstance(entry, dict)
            and entry.get("lifecycle") != "retired"
            and entry.get("family") != "deepseek"
            and transport in (entry.get("transports") or [])
        ):
            return True
    candidates = catalog.get("review_candidates") or {}
    if isinstance(candidates, dict):
        for candidate in candidates.values():
            if not isinstance(candidate, dict) or candidate.get("route") != lane:
                continue
            invocation = candidate.get("invocation")
            if isinstance(invocation, str) and _invocation_uses_model(invocation, model):
                return True
    return False


def budget_substitution_table(catalog: dict[str, Any] | None = None) -> dict[str, dict[str, str]]:
    """Return ``budget_substitution_models`` as lane → {source model: target model}."""
    source = catalog if catalog is not None else load_model_catalog()
    raw = source.get("budget_substitution_models") or {}
    if not isinstance(raw, dict):
        raise ModelCatalogError("budget_substitution_models must be a mapping")
    table: dict[str, dict[str, str]] = {}
    for lane, rows in raw.items():
        if not isinstance(lane, str) or not lane.strip():
            raise ModelCatalogError("budget_substitution_models lane must be a non-empty string")
        if not isinstance(rows, dict):
            raise ModelCatalogError(f"budget_substitution_models.{lane} must be a mapping")
        mapped: dict[str, str] = {}
        for source_model, target_model in rows.items():
            if not isinstance(source_model, str) or not source_model.strip():
                raise ModelCatalogError(f"budget_substitution_models.{lane} has an empty source model")
            if not isinstance(target_model, str) or not target_model.strip():
                raise ModelCatalogError(
                    f"budget_substitution_models.{lane}.{source_model} must be a non-empty string"
                )
            mapped[source_model.strip()] = target_model.strip()
        table[lane.strip()] = mapped
    return table


def _validate_usage_pools(raw: Any) -> None:
    """Record shared meters. This is not a dispatch gate."""
    if raw is None:
        return
    pools = _require_mapping(raw, "usage_pools")
    seen: set[str] = set()
    for pool_id, spec in pools.items():
        _require_string(pool_id, "usage_pools id")
        entry = _require_mapping(spec, f"usage_pools.{pool_id}")
        seats = _require_string_list(entry.get("seats"), f"usage_pools.{pool_id}.seats")
        if len(seats) < 2:
            raise ModelCatalogError(f"usage_pools.{pool_id}.seats needs at least two seats")
        for seat in seats:
            if seat != seat.strip().lower():
                raise ModelCatalogError(f"usage_pools.{pool_id} seat {seat!r} must be a lowercase seat name")
            if seat in seen:
                raise ModelCatalogError(f"usage pool seat {seat!r} is listed more than once")
            seen.add(seat)


def usage_pool_for_seat(seat: str, catalog: dict[str, Any] | None = None) -> str:
    """Return the usage-pool id for a seat. A seat outside every pool is its own pool.

    Operator 2026-10-21 (OO-58, #11327): native Grok and Cursor are one meter.
    """
    needle = str(seat or "").strip().lower()
    source = catalog if catalog is not None else load_model_catalog()
    pools = source.get("usage_pools") or {}
    if isinstance(pools, dict):
        for pool_id, spec in pools.items():
            seats = spec.get("seats") if isinstance(spec, dict) else None
            if isinstance(seats, list) and needle in {str(item).strip().lower() for item in seats}:
                return str(pool_id)
    return needle


def _validate_budget_substitution_models(raw: Any, catalog: dict[str, Any]) -> None:
    if raw is None:
        return
    table = _require_mapping(raw, "budget_substitution_models")
    models = catalog["models"]
    for lane, rows in table.items():
        _require_string(lane, "budget_substitution_models lane")
        mapping = _require_mapping(rows, f"budget_substitution_models.{lane}")
        for source_model, target_model in mapping.items():
            _require_string(source_model, f"budget_substitution_models.{lane} source")
            target = _require_string(target_model, f"budget_substitution_models.{lane}.{source_model}")
            _require_routable_model(models, source_model, f"budget_substitution_models.{lane}.{source_model}")
            if not substitution_model_admitted(catalog, lane, target):
                raise ModelCatalogError(
                    f"budget_substitution_models.{lane} maps {source_model} to {target}, "
                    f"which {lane} does not admit"
                )


def _validate_ukrainian_seat_catalog(models: Mapping[str, Any]) -> None:
    """Validate the families and the single approved Anthropic model."""
    from lu_machinery.review.ukrainian_seats import (
        ANTHROPIC,
        GEMINI,
        UKRAINIAN_SEAT_FAMILIES,
        anthropic_ukrainian_model,
    )

    anthropic_model = anthropic_ukrainian_model()
    held: set[str] = set()
    for model_id, model in models.items():
        roles = model.get("roles") or []
        if "ukrainian_review" not in roles:
            continue
        family = model.get("family")
        if family == ANTHROPIC and model_id != anthropic_model:
            raise ModelCatalogError(
                f"models.{model_id} holds ukrainian_review, but {anthropic_model} is the only Anthropic Ukrainian reviewer"
            )
        if family in UKRAINIAN_SEAT_FAMILIES and model.get("lifecycle") in {"active", "fallback"}:
            held.add(family)
    # Legacy host overrides written before Opus 5.6 took the Ukrainian seat (#3160) omit
    # ukrainian_review on Opus and are narrowed by narrow_overridden_ukrainian_seats; Gemini
    # stays mandatory.
    missing = {GEMINI} - held
    if missing:
        raise ModelCatalogError(
            f"Ukrainian seat families {sorted(missing)} have no active model with ukrainian_review"
        )


def narrow_overridden_ukrainian_seats(
    catalog: dict[str, Any], packaged: dict[str, Any], sources: dict[str, str], override: str,
    check: Callable[[dict[str, Any]], None],
) -> None:
    """Take ``ukrainian`` off a seat route whose model lost ``ukrainian_review`` to a host override, in place.

    The override replaces the whole ``roles`` list. One written before the seat moved to its model lacks the role,
    and that may cost the host this one review route, not every dispatch (#3160). Only that is excused: ``check``,
    the file's registered schema, first gets the catalog with the role put back and raises on any other fault.
    """
    models, shipped, seats = catalog.get("models"), packaged.get("models"), catalog.get("seats")
    if not isinstance(models, dict) or not isinstance(shipped, dict) or not isinstance(seats, dict):
        return
    restored: dict[str, Any] = {}
    for model_id, model in models.items():
        held = shipped[model_id].get("roles", ()) if model_id in shipped else ()
        roles = model.get("roles") if isinstance(model, dict) else None
        if "ukrainian_review" in held and isinstance(roles, list) and "ukrainian_review" not in roles:
            restored[model_id] = {**model, "roles": [*roles, "ukrainian_review"]}
    if not restored:
        return
    check({**catalog, "models": {**models, **restored}})
    for seat_name, seat in seats.items():
        model_id = seat["model_id"]
        if model_id not in restored:
            continue
        for route_name, route in seat["routes"].items():
            field = f"seats.{seat_name}.routes.{route_name}.review_profiles"
            profiles = route.get("review_profiles", [])
            if "ukrainian" not in profiles or sources[field] == override:
                continue
            route["review_profiles"] = [profile for profile in profiles if profile != "ukrainian"]
            sources[field] = override
            _LOG.warning(
                "model_catalog.yaml: models.%s.roles has no ukrainian_review, so seats.%s.%s takes no Ukrainian review. "
                "Remove the models.%s block from the host override, or add ukrainian_review to its roles.",
                model_id, seat_name, route_name, model_id,
            )


def _apply_observed_names(catalog: dict[str, Any]) -> None:
    """Give a model with ``observed_name`` its provider's spelling, or close it while nobody has seen that spelling.

    ``observed_name: null`` means that the account does not offer the model yet: the entry gets no mode, so every
    start refuses it by name. Once it is ``{selector, reported}`` (the id the provider's CLI lists, and the model a
    real run's record names) this is the only place the two spellings come from: wire id, aliases and runtime ids
    are filled here. The caller's rows are not changed, and a second pass over the result changes nothing.
    """
    models = catalog.get("models")
    if not isinstance(models, dict):
        return
    rows = dict(models)
    opened_transports: set[str] = set()
    for model_id, raw in models.items():
        if not isinstance(raw, dict) or "observed_name" not in raw:
            continue
        observed = raw["observed_name"]
        if observed is None:
            rows[model_id] = {**raw, "modes": []}
            continue
        label = f"models.{model_id}.observed_name"
        observed = _require_mapping(observed, label)
        _require_exact_keys(observed, OBSERVED_NAME_KEYS, label)
        selector, reported = (_require_string(observed[key], f"{label}.{key}") for key in ("selector", "reported"))
        wires = _require_mapping(raw.get("routing_wire_ids"), f"models.{model_id}.routing_wire_ids")
        names = [name for name in dict.fromkeys((selector, reported)) if name != model_id]
        rows[model_id] = {
            **raw,
            "routing_wire_ids": dict.fromkeys(wires, selector),
            "aliases": list(dict.fromkeys([*raw.get("aliases", []), *names])),
            "runtime_model_ids": [reported],
        }
        if raw.get("lifecycle") == "active" and "standard_review" in (raw.get("roles") or ()):
            opened_transports.update(wires)
    catalog["models"] = rows
    if opened_transports and isinstance(scheduler := catalog.get("review_scheduler"), dict):
        endpoints = scheduler.get("endpoints")
        if isinstance(endpoints, dict):
            updated = dict(endpoints)
            changed = False
            for ep_name, ep in endpoints.items():
                if isinstance(ep, dict) and ep.get("catalog_transport") in opened_transports:
                    ep_copy = {**ep, "formal_review_eligible": True}
                    ep_copy.pop("formal_review_exclusion_reason", None)
                    updated[ep_name] = ep_copy
                    changed = True
            if changed:
                catalog["review_scheduler"] = {**scheduler, "endpoints": updated}


def _validate_no_fast_xai(models: Mapping[str, Any]) -> None:
    """No catalog spelling of an xAI model may lead to a fast variant (#3980)."""
    for model_id, model in models.items():
        if model["family"] != "xai":
            continue
        spellings = (model_id, *model.get("aliases", []), *model.get("runtime_model_ids", []),
                     *model.get("routing_wire_ids", {}).values())
        if fast := [name for name in spellings if "fast" in str(name).casefold()]:
            raise ModelCatalogError(f"models.{model_id} must not name a fast variant: {fast[0]!r}")


def validate_catalog(data: Any) -> dict[str, Any]:
    """Validate the catalog structure without enforcing wall-clock freshness."""
    # Normalize the top-level date without mutating the caller's object. This
    # matters to tests and tooling that compare the parsed YAML before/after
    # validation.
    catalog = _require_mapping(data, "catalog").copy()
    if not isinstance(catalog.get("schema_version"), str) or catalog["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS:
        raise ModelCatalogError(
            f"schema_version must be one of {sorted(SUPPORTED_SCHEMA_VERSIONS)!r}, got {catalog.get('schema_version')!r}"
        )

    _apply_observed_names(catalog)
    from lu_machinery.review.role_resolution import expand_routing_references, validate_role_catalog

    # A standalone launcher can reject an unknown routing version before it needs agent_defaults.
    if catalog.get("routing_schema_version") != CATALOG_SCHEMA_VERSIONS["routing"]:
        validate_role_catalog(catalog)
    catalog = expand_routing_references(catalog)
    reviewed_on = catalog.get("reviewed_on")
    if isinstance(reviewed_on, date):
        reviewed_date = reviewed_on
    elif isinstance(reviewed_on, str):
        try:
            reviewed_date = date.fromisoformat(reviewed_on)
        except ValueError as exc:
            raise ModelCatalogError("reviewed_on must be an ISO date") from exc
    else:
        raise ModelCatalogError("reviewed_on must be an ISO date")
    catalog["reviewed_on"] = reviewed_date.isoformat()

    refresh_after_days = catalog.get("refresh_after_days")
    if (
        not isinstance(refresh_after_days, int)
        or isinstance(refresh_after_days, bool)
        or not 1 <= refresh_after_days <= 30
    ):
        raise ModelCatalogError("refresh_after_days must be an integer from 1 through 30")

    tiers = _require_mapping(catalog.get("quality_tiers"), "quality_tiers")
    if not tiers or not all(
        isinstance(rank, int) and not isinstance(rank, bool) and rank > 0 for rank in tiers.values()
    ):
        raise ModelCatalogError("quality_tiers must map names to positive integer ranks")
    if len(set(tiers.values())) != len(tiers):
        raise ModelCatalogError("quality_tiers ranks must be unique")

    policy = _require_mapping(catalog.get("policy"), "policy")
    if policy.get("quality_first") is not True:
        raise ModelCatalogError("policy.quality_first must be true")
    if policy.get("selection_order") != EXPECTED_SELECTION_ORDER:
        raise ModelCatalogError(f"policy.selection_order must be exactly {EXPECTED_SELECTION_ORDER!r}")
    risk_floor = _require_mapping(policy.get("risk_quality_floor"), "policy.risk_quality_floor")
    if set(risk_floor) != VALID_RISKS:
        raise ModelCatalogError(f"policy.risk_quality_floor must define exactly {sorted(VALID_RISKS)}")
    for risk, tier in risk_floor.items():
        _require_string(tier, f"policy.risk_quality_floor.{risk}")
        if tier not in tiers:
            raise ModelCatalogError(f"policy.risk_quality_floor.{risk} references unknown tier {tier!r}")

    models = _require_mapping(catalog.get("models"), "models")
    if not models:
        raise ModelCatalogError("models must not be empty")
    alias_owner: dict[str, str] = {}
    for model_id, raw in models.items():
        _require_string(model_id, "model id")
        model = _require_mapping(raw, f"models.{model_id}")
        _require_string(model.get("family"), f"models.{model_id}.family")
        tier = _require_string(model.get("tier"), f"models.{model_id}.tier")
        if tier not in tiers:
            raise ModelCatalogError(f"models.{model_id}.tier references unknown tier {tier!r}")
        lifecycle = _require_string(model.get("lifecycle"), f"models.{model_id}.lifecycle")
        if lifecycle not in VALID_LIFECYCLES:
            raise ModelCatalogError(f"models.{model_id}.lifecycle must be one of {sorted(VALID_LIFECYCLES)}")
        for field in ("roles", "transports", "strengths", "weaknesses", "sources"):
            values = _require_string_list(
                model.get(field),
                f"models.{model_id}.{field}",
                allow_empty=field == "transports" and lifecycle in {"hold", "retired"},
            )
            if field == "sources" and any(not source.startswith("https://") for source in values):
                raise ModelCatalogError(f"models.{model_id}.sources must use https URLs")
        if "mechanical_only" in model["roles"] and not set(model["roles"]) <= MECHANICAL_ROLES:
            raise ModelCatalogError(f"models.{model_id}: mechanical-only seats cannot hold code, language, review, design or driver roles")
        if "red_team_only" in model:
            restriction = _require_mapping(model["red_team_only"], f"models.{model_id}.red_team_only")
            _require_exact_keys(restriction, frozenset({"expires_at", "author_model", "review_mode", "review_profile", "transport", "role"}), f"models.{model_id}.red_team_only")
            try:
                expiry = datetime.fromisoformat(_require_string(restriction["expires_at"], "red_team_only.expires_at").replace("Z", "+00:00"))
            except ValueError as exc:
                raise ModelCatalogError("red_team_only.expires_at must be a UTC timestamp") from exc
            if expiry.utcoffset() != UTC.utcoffset(None):
                raise ModelCatalogError("red_team_only.expires_at must be a UTC timestamp")
            if (lifecycle != "fallback" or restriction["review_mode"] != "red_team"
                    or restriction["review_profile"] != "code" or restriction["transport"] != "native_codex"
                    or restriction["role"] != "standard_review" or model["roles"] != [restriction["role"]]
                    or model["transports"] != [restriction["transport"]]
                    or restriction["author_model"] not in models
                    or models[restriction["author_model"]]["family"] != model["family"]):
                raise ModelCatalogError("red_team_only admits only an expiring same-family code-review seat")
        if lifecycle == "retired" and model["transports"]:
            raise ModelCatalogError(f"models.{model_id}.transports must be empty for retired models")
        aliases = model.get("aliases", [])
        if "runtime_model_ids" in model:
            _require_string_list(model["runtime_model_ids"], f"models.{model_id}.runtime_model_ids")
        if not isinstance(aliases, list) or not all(isinstance(alias, str) and alias.strip() for alias in aliases):
            raise ModelCatalogError(f"models.{model_id}.aliases must be a list of strings")
        for alias in aliases:
            if alias in models or alias in alias_owner:
                raise ModelCatalogError(f"duplicate model alias {alias!r}")
            alias_owner[alias] = model_id
        if "replaced_by" in model and lifecycle != "retired":
            raise ModelCatalogError(f"models.{model_id}.replaced_by is only valid on retired models")
        if "efforts" in model:
            efforts = _require_string_list(model["efforts"], f"models.{model_id}.efforts")
            if not set(efforts) <= VALID_CODEX_EFFORTS or len(set(efforts)) != len(efforts):
                raise ModelCatalogError(
                    f"models.{model_id}.efforts must be distinct values from {sorted(VALID_CODEX_EFFORTS)}"
                )
        if "modes" in model:
            modes = _require_string_list(model["modes"], f"models.{model_id}.modes", allow_empty=True)
            if not set(modes) <= VALID_DISPATCH_MODES or len(set(modes)) != len(modes):
                raise ModelCatalogError(
                    f"models.{model_id}.modes must be distinct values from {sorted(VALID_DISPATCH_MODES)}"
                )
        if "glmcc" in model["transports"]:
            routes = _require_mapping(model.get("glm_routes"), f"models.{model_id}.glm_routes")
            for field in GLM_ROUTE_FIELDS:
                _require_string(routes.get(field), f"models.{model_id}.glm_routes.{field}")
            if routes["glmcc_alias"] != model_id and routes["glmcc_alias"] not in aliases:
                raise ModelCatalogError(
                    f"models.{model_id}.glm_routes.glmcc_alias must be model id or listed in models.{model_id}.aliases"
                )
    _validate_no_fast_xai(models)
    for model_id, model in models.items():
        if "replaced_by" in model:
            # Successor identity is metadata, not dispatch/review admission.
            replacement = _require_string(model["replaced_by"], f"models.{model_id}.replaced_by")
            if replacement not in models or models[replacement]["lifecycle"] != "active":
                raise ModelCatalogError(f"models.{model_id}.replaced_by must reference an active model")

    _validate_execution_routing(catalog.get("execution_routing"), models)
    _validate_advisory_roles(catalog.get(ADVISORY_ROLES_KEY), models)
    _validate_envelope_role_agrees(catalog)

    candidates =_require_mapping(catalog.get("review_candidates"), "review_candidates")
    for name, raw in candidates.items():
        candidate = _require_mapping(raw, f"review_candidates.{name}")
        model_id = _require_string(candidate.get("model_id"), f"review_candidates.{name}.model_id")
        transport_raw = candidate.get("transport")
        if (
            isinstance(transport_raw, str)
            and transport_raw == "cursor"
            and model_id.casefold() in {"auto", "cursor", "composer"}
        ):
            raise ModelCatalogError(f"review_candidates.{name} requires a concrete Cursor model id, not {model_id!r}")
        if model_id.casefold() in {"auto", "cursor:auto"}:
            raise ModelCatalogError(f"review_candidates.{name} cannot use {model_id!r} as a formal review candidate")
        if model_id not in models:
            raise ModelCatalogError(f"review_candidates.{name}.model_id references unknown model {model_id!r}")
        _require_routable_model(models, model_id, f"review_candidates.{name}.model_id")
        runtime_ids = models[model_id].get("runtime_model_ids", [])
        if any("fast" in runtime_id.casefold().replace("_", "-").split("-") for runtime_id in runtime_ids):
            raise ModelCatalogError(f"models.{model_id}.runtime_model_ids must not admit fast review variants")
        if "suitability_roles" in candidate:
            suitability_roles = _require_string_list(
                candidate["suitability_roles"], f"review_candidates.{name}.suitability_roles"
            )
            if not set(suitability_roles) <= set(models[model_id]["roles"]):
                raise ModelCatalogError(f"review_candidates.{name}.suitability_roles must be held by its model")
        if "transport_fallback_for" in candidate:
            primary_name = _require_string(
                candidate["transport_fallback_for"], f"review_candidates.{name}.transport_fallback_for"
            )
            primary = candidates.get(primary_name)
            if (
                not isinstance(primary, dict)
                or primary.get("model_id") != model_id
                or primary.get("transport") == transport_raw
                or "transport_fallback_for" in primary
            ):
                raise ModelCatalogError(
                    f"review_candidates.{name}.transport_fallback_for must reference a primary transport of the same model"
                )
        from lu_machinery.review.family_exclusions import GEMINI_REVIEW_TRANSPORTS, GEMINI_ROUTE_REFUSAL

        family = models[model_id]["family"]
        pair = (candidate.get("route"), transport_raw)
        if (family == "google" and pair not in GEMINI_REVIEW_TRANSPORTS) or (
            pair[0] == "agy" and (transport_raw != "agy" or family not in {"google", "anthropic"})
        ):
            raise ModelCatalogError(f"review_candidates.{name}: {GEMINI_ROUTE_REFUSAL}")
        if models[model_id]["lifecycle"] not in {"active", "fallback"}:
            raise ModelCatalogError(f"review candidate {name!r} must reference an active or fallback model")
        _require_string(candidate.get("route"), f"review_candidates.{name}.route")
        transport = _require_string(transport_raw, f"review_candidates.{name}.transport")
        if transport not in models[model_id]["transports"]:
            raise ModelCatalogError(
                f"review_candidates.{name}.transport {transport!r} is not listed in models.{model_id}.transports"
            )
        invocation = _require_string(candidate.get("invocation"), f"review_candidates.{name}.invocation")
        try:
            parts = shell_split(invocation)
        except ValueError as exc:
            raise ModelCatalogError(f"review_candidates.{name}.invocation is malformed: {exc}") from exc
        # Python's -m selects the executable module before application flags.
        # Start after that module (or the script), so a later -m is a model pin.
        argument_start = 1
        if parts and Path(parts[0]).name.startswith("python"):
            for index, part in enumerate(parts[1:], start=1):
                if part == "-m":
                    argument_start = index + 2
                    break
                if not part.startswith("-"):
                    argument_start = index + 1
                    break
        for index in range(argument_start, len(parts)):
            part = parts[index]
            flag, separator, value = part.partition("=")
            if flag in {"--model", "-m", "--to-model"}:
                if not separator:
                    value = parts[index + 1] if index + 1 < len(parts) else ""
                invoked = resolve_catalog_model_id(value, catalog)
                if invoked != model_id:
                    raise ModelCatalogError(f"review_candidates.{name}.invocation model does not match {model_id!r}")
        profiles = _require_string_list(candidate.get("review_profiles"), f"review_candidates.{name}.review_profiles")
        if any(profile != profile.casefold() for profile in profiles):
            raise ModelCatalogError(f"review_candidates.{name}.review_profiles must use lowercase profile names")
        unsupported_profiles = sorted(set(profiles) - REVIEW_SELECTION_PROFILES)
        if unsupported_profiles:
            raise ModelCatalogError(
                f"review_candidates.{name}.review_profiles contains unsupported review "
                f"profiles {unsupported_profiles}; expected only {sorted(REVIEW_SELECTION_PROFILES)}"
            )
        if not isinstance(candidate.get("last_resort", False), bool):
            raise ModelCatalogError(f"review_candidates.{name}.last_resort must be a boolean")
        health_keys = candidate.get("health_keys", [])
        if not isinstance(health_keys, list) or not all(isinstance(item, str) and item.strip() for item in health_keys):
            raise ModelCatalogError(f"review_candidates.{name}.health_keys must be a list of strings")
        _require_string_list(candidate.get("capabilities"), f"review_candidates.{name}.capabilities")
        silence_timeout = candidate.get("requires_silence_timeout", False)
        if not isinstance(silence_timeout, bool):
            raise ModelCatalogError(f"review_candidates.{name}.requires_silence_timeout must be a boolean")
        egress_policy = candidate.get("requires_data_egress_policy")
        if egress_policy is not None:
            _require_string(
                egress_policy,
                f"review_candidates.{name}.requires_data_egress_policy",
            )
        for field in ("domain_excluded_from", "advisory_only_for_author_families"):
            values = candidate.get(field, [])
            if not isinstance(values, list) or not all(isinstance(item, str) and item.strip() for item in values):
                raise ModelCatalogError(f"review_candidates.{name}.{field} must be a list of strings")
        required_effort = candidate.get("required_effort")
        if required_effort is not None:
            if not isinstance(required_effort, str) or required_effort not in VALID_CODEX_EFFORTS:
                raise ModelCatalogError(f"review_candidates.{name}.required_effort must be a valid effort")
            offered_efforts = models[model_id].get("efforts")
            if offered_efforts is not None and required_effort not in offered_efforts:
                raise ModelCatalogError(
                    f"review_candidates.{name}.required_effort is not in models.{model_id}.efforts"
                )

    _validate_orchestrator_seats(catalog.get("orchestrator_seats"), models, catalog)
    _validate_review_scheduler(catalog.get("review_scheduler"), models)
    _validate_activity_role_holders(catalog)
    _validate_cursor_review_seats(catalog)
    _validate_formal_cf_defaults(catalog.get("formal_cf_defaults"), models)

    ladders = _require_mapping(catalog.get("review_ladders"), "review_ladders")
    if set(ladders) != VALID_RISKS:
        raise ModelCatalogError(f"review_ladders must define exactly {sorted(VALID_RISKS)}, got {sorted(ladders)}")
    for risk, rungs in ladders.items():
        if not isinstance(rungs, list) or not rungs:
            raise ModelCatalogError(f"review_ladders.{risk} must be a non-empty list")
        seen: set[str] = set()
        seen_models: set[str] = set()
        previous_rank = (False, 0)
        floor_rank = tiers[risk_floor[risk]]
        for rung in rungs:
            if not isinstance(rung, list) or not rung:
                raise ModelCatalogError(f"review_ladders.{risk} rungs must be non-empty lists")
            rung_ranks: set[tuple[bool, int]] = set()
            rung_models: set[str] = set()
            for candidate_name in rung:
                _require_string(candidate_name, f"review_ladders.{risk}")
                if candidate_name not in candidates:
                    raise ModelCatalogError(f"review_ladders.{risk} references unknown candidate {candidate_name!r}")
                if candidate_name in seen:
                    raise ModelCatalogError(f"review_ladders.{risk} repeats candidate {candidate_name!r}")
                seen.add(candidate_name)
                model_id = candidates[candidate_name]["model_id"]
                rung_models.add(model_id)
                if refusal := risk_reviewer_refusal(model_id, risk, catalog):
                    raise ModelCatalogError(f"review_ladders.{risk} candidate {candidate_name!r}: {refusal}")
                if models[model_id]["lifecycle"] != "active":
                    raise ModelCatalogError(
                        f"review_ladders.{risk} candidate {candidate_name!r} must reference an active model"
                    )
                rung_ranks.add((candidates[candidate_name].get("last_resort", False), tiers[models[model_id]["tier"]]))
            if len(rung_ranks) != 1:
                raise ModelCatalogError(f"review_ladders.{risk} mixes quality tiers in one rung")
            rung_rank = next(iter(rung_ranks))
            # Transport fallbacks may follow another model's primary (#9769).
            # Keep primary-model quality monotonic and check every rung's floor.
            transport_fallback = rung_models <= seen_models
            if rung_rank[0] < previous_rank[0] or (not transport_fallback and rung_rank < previous_rank):
                raise ModelCatalogError(f"review_ladders.{risk} improves quality in a later rung")
            if rung_rank[1] > floor_rank:
                raise ModelCatalogError(f"review_ladders.{risk} falls below its {risk_floor[risk]!r} quality floor")
            if not transport_fallback:
                previous_rank = rung_rank
            seen_models.update(rung_models)
    _validate_usage_pools(catalog.get("usage_pools"))
    _validate_budget_substitution_models(catalog.get("budget_substitution_models"), catalog)
    validate_role_catalog(catalog)
    for seat_name, seat in (catalog.get("seats") or {}).items():
        offered = catalog["models"].get(seat.get("model_id"), {}).get("efforts")
        for route_name, route in (seat.get("routes") or {}).items():
            if offered is not None and route.get("effort") not in offered:
                raise ModelCatalogError(f"seats.{seat_name}.{route_name} effort is not in models.{seat['model_id']}.efforts")
            if "required_effort" in route and route["required_effort"] != route.get("effort"):
                raise ModelCatalogError(f"seats.{seat_name}.{route_name}.required_effort must match route effort")
    _validate_ukrainian_seat_catalog(catalog["models"])
    return catalog


def resolve_role(
    role: str, *, catalog: dict[str, Any] | None = None, purpose: str,
    transport: str | None = None, family: str | None = None,
    context: dict[str, Any] | None = None, health: dict[str, Any] | None = None,
) -> RoleResolution:
    """Shared Python/shell API for additive routing roles; never launch a process."""
    from lu_machinery.review.role_resolution import resolve_role as resolve

    return resolve(role, catalog=catalog, purpose=purpose, transport=transport,
                   family=family, context=context, health=health)


_CATALOG_CACHE_LOCK = threading.Lock()
# Keep a single stat-validated entry per reading mode. A runtime fallback
# must never make a failed current-catalog inspection look successful.
_CATALOG_CACHE: dict[bool, tuple[tuple[Any, ...], dict[str, Any]]] = {}


def _clear_catalog_cache() -> None:
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.clear()


def _load_model_catalog_uncached(path: Path = CATALOG_PATH, *, require_current: bool = False) -> dict[str, Any]:
    """Load and validate ``model_catalog.yaml`` through ``config_layer`` when reading the packaged path."""
    if path == CATALOG_PATH:
        try:
            from lu_machinery.config_layer.loader import (
                config_cache_key,
                load_config,
                load_runtime_config,
            )
        except ModuleNotFoundError:
            if os.environ.get("LU_CONFIG_DIR"):
                raise
        else:
            cache_key = config_cache_key("model_catalog.yaml", base_path=path)
            with _CATALOG_CACHE_LOCK:
                cached = _CATALOG_CACHE.get(require_current)
                if cached is not None and cache_key == cached[0]:
                    return cached[1]
            resolution = (
                load_config("model_catalog.yaml", base_path=path) if require_current
                else load_runtime_config("model_catalog.yaml")
            )
            validated = validate_catalog(resolution.data)
            with _CATALOG_CACHE_LOCK:
                _CATALOG_CACHE[require_current] = (cache_key, validated)
                # Monitor startup warms the operating reader before statistics
                # collection. Reuse a successful parse, never a retained value.
                if not require_current and not resolution.retained:
                    _CATALOG_CACHE[True] = (cache_key, validated)
            return validated
    try:
        text = path.read_text(encoding="utf-8")
        raw = (
            yaml.load(text, Loader=yaml.CSafeLoader)
            if getattr(yaml, "CSafeLoader", None) is not None
            else yaml.safe_load(text)
        )
    except OSError as exc:
        raise ModelCatalogError(f"cannot read model catalog {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ModelCatalogError(f"invalid YAML in model catalog {path}: {exc}") from exc
    return validate_catalog(raw)


class _ModelCatalogLoader:
    """Stat-validated catalog loader preserving ``functools.lru_cache`` compatibility.

    Exposes ``cache_clear()`` and ``__wrapped__`` so callers and tests written
    against the previous ``@lru_cache(maxsize=1)`` decorator keep working while
    runtime override edits on disk take effect immediately.
    """

    __wrapped__ = staticmethod(_load_model_catalog_uncached)

    def __init__(self, *, require_current: bool = False) -> None:
        self.require_current = require_current

    def __call__(self, path: Path | None = None) -> dict[str, Any]:
        if path is None:
            return _load_model_catalog_uncached(require_current=self.require_current)
        return _load_model_catalog_uncached(path, require_current=self.require_current)

    def cache_clear(self) -> None:
        _clear_catalog_cache()


load_model_catalog = _ModelCatalogLoader()
load_current_model_catalog = _ModelCatalogLoader(require_current=True)


def model_aliases(catalog: dict[str, Any] | None = None) -> dict[str, str]:
    """Return every supported model input alias mapped to its canonical catalog id.

    Unlike the transport-specific alias helpers below, this covers *all* models
    so that a transport-agnostic validator (e.g. the ACP catalog gate) can
    resolve any caller-supplied alias before the catalog dict lookup.
    """
    models = (catalog or load_model_catalog())["models"]
    aliases: dict[str, str] = {}
    for model_id, model in models.items():
        aliases[model_id] = model_id
        aliases.update({alias: model_id for alias in model.get("aliases", [])})
    return aliases


def _model_id_candidates(model: str) -> list[str]:
    """Return ``model`` plus each harness-qualified suffix, most specific first.

    ``cursor:openai/gpt-6-sol`` yields itself, ``openai/gpt-6-sol`` and
    ``gpt-6-sol``; ``kimi-code/k3`` still matches its own catalog id first.
    """
    candidates = [model]
    for index, char in enumerate(model):
        if char in "/:" and model[index + 1 :]:
            candidates.append(model[index + 1 :])
    return candidates


# The whole remainder after a catalog id that still names that model: an effort or thinking variant.
VARIANT_SUFFIX = re.compile(r"(?:low|medium|high|xhigh|max|minimal|thinking|thinking-(?:low|medium|high|xhigh|max))")


def canonical_model_id(model: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """The catalog id ``model`` names, or None when it names no catalog model.

    Matches case-insensitively through catalog aliases and harness prefixes
    (``codex:gpt-6-luna``, ``openai/gpt-6-luna``), drops a bracketed context
    suffix (``claude-opus-5-6[1m]``), and resolves a provider variant such as
    ``gpt-6-luna-high`` to the longest catalog id it extends. A variant names
    that model only when everything after the id is one effort or thinking
    suffix (``VARIANT_SUFFIX``); ``claude-opus-5-6`` is an unknown model, not
    a variant of ``claude-opus-5``.
    """
    return _catalog_match(model, catalog, variants_only=True)


def _catalog_match(model: Any, catalog: dict[str, Any] | None, *, variants_only: bool) -> str | None:
    """Exact id or alias first, else the longest catalog id or alias the spelling extends.

    ``variants_only`` admits an extension only when its whole remainder is a ``VARIANT_SUFFIX``.
    """
    text = str(model or "").strip().split("[", 1)[0].strip()
    if not text:
        return None
    catalog = catalog or load_model_catalog()
    lookup = {alias.casefold(): model_id for alias, model_id in model_aliases(catalog).items()}
    candidates = [candidate.casefold() for candidate in _model_id_candidates(text)]
    model_id = next((lookup[candidate] for candidate in candidates if candidate in lookup), None)
    if model_id is None:
        extended = [
            (len(alias), owner)
            for candidate in candidates
            for alias, owner in lookup.items()
            if candidate.startswith(f"{alias}-")
            and (not variants_only or VARIANT_SUFFIX.fullmatch(candidate[len(alias) + 1 :]))
        ]
        model_id = max(extended)[1] if extended else None
    return model_id


def apply_cursor_model_pins(model: str | None, catalog: dict[str, Any] | None = None) -> str | None:
    """Apply Cursor harness model rules: Claude refusal and the explicit allowlist."""
    if not model:
        return None

    text = str(model).strip()
    text_lower = text.casefold()
    if refusal := fast_variant_refusal("cursor", text):
        raise ModelCatalogError(f"CURSOR_MODEL_NOT_APPROVED: {refusal}")

    if is_cursor_auto_selector(text):
        return text

    source = catalog or load_model_catalog()
    model_id = canonical_model_id(text, source)
    is_claude = bool(model_id and source["models"][model_id]["family"] == "anthropic")
    # Native Claude CLI aliases are not all catalog aliases (notably Haiku).
    is_claude = is_claude or any(
        candidate.split("[", 1)[0].split("-", 1)[0] in {"claude", "opus", "sonnet", "fable", "haiku"}
        for candidate in _model_id_candidates(text_lower)
    )
    if is_claude:
        from lu_machinery.agent_runtime.adapters.claude import _default_claude_bin
        if _default_claude_bin():
            raise ModelCatalogError(
                f"CURSOR_CLAUDE_REFUSED: Claude models ({text}) must use the native Claude CLI "
                "while it is available. (operator decision #10205)"
            )

    allowed_pins = set(cursor_pinned_models(catalog))
    allowed_pins.update(CURSOR_APPROVED_WIRE_PINS)

    if not allowed_pins:
        raise ModelCatalogError(
            f"CURSOR_MODEL_NOT_APPROVED: model {text!r} is not an approved Cursor pin. "
            f"There is no approved Cursor model pin ({CURSOR_NO_APPROVED_PIN_CODE}); "
            "a new pin is an operator decision (GROK-CANCEL-1110)"
        )
    if text not in allowed_pins:
        raise ModelCatalogError(
            f"CURSOR_MODEL_NOT_APPROVED: model {text!r} is not an approved Cursor pin. "
            f"Approved pins: {sorted(allowed_pins)} (operator decision #10205)"
        )

    return text


def _cursor_role_pins(catalog: dict[str, Any]) -> tuple[str, ...]:
    """The approved Cursor Auto allowlist; empty while Cursor has no approved pin."""
    del catalog
    return CURSOR_AUTO_EXPECTED_ALLOWLIST


def routing_model(section: str, lane: str, field: str = "model_id") -> str:
    """Read a resolved catalog routing field from the one shared role projection."""
    source = load_model_catalog()
    value = source[section][lane][field]
    if not isinstance(value, str):
        raise ModelCatalogError(f"{section}.{lane}.{field} is not a resolved model")
    return value


def formal_review_wire(route: str, transport: str, catalog: dict[str, Any] | None = None) -> str:
    """Return one default formal reviewer's exact wire selector for this transport."""
    source = catalog if catalog is not None else load_model_catalog()
    defaults = _require_mapping(source.get("formal_cf_defaults"), "formal_cf_defaults")
    key = f"formal_cf_defaults.{route}"
    model = _require_string(_require_mapping(defaults.get(route), key).get("model_id"), f"{key}.model_id")
    wires = source["models"][model].get("routing_wire_ids", {})
    return _require_string(wires.get(transport), f"models.{model}.routing_wire_ids.{transport}")


def codex_dispatch_models(catalog: dict[str, Any] | None = None) -> frozenset[str]:
    """Models admitted for native Codex execution by the catalog."""
    source = catalog if catalog is not None else load_model_catalog()
    return frozenset(
        model_id for model_id, entry in source["models"].items()
        if entry["lifecycle"] in {"active", "fallback"} and "native_codex" in entry["transports"]
    )


def substitution_default_model(lane: str) -> str | None:
    """Role-backed substitution defaults; registry-only lanes migrate in PR 3c."""
    if lane == "cursor":
        seat = load_model_catalog()["orchestrator_seats"].get(lane)
        return seat["model_id"] if seat else None
    if lane in {"codex", "claude", "agy"}:
        return routing_model("formal_cf_defaults", lane)
    return None


@dataclass(frozen=True)
class BoundedExecutionPolicy:
    """The catalog's bounded-worker admission facts (``execution_routing.sol_advised_bounded``)."""

    advisor_model_id: str
    advisor_role: str
    advisor_route: str
    advisor_fence: str
    advisor_output_fields: tuple[str, ...]
    bounded_worker_model_id: str


def driver_brief_models(catalog: dict[str, Any] | None = None) -> frozenset[str]:
    """Active bounded implementers in the preferred-worker or mechanical-only class."""
    catalog = catalog or load_model_catalog()
    preferred = bounded_execution_policy(catalog).bounded_worker_model_id
    return frozenset(
        identity for identity, model in catalog["models"].items()
        if model["lifecycle"] == "active" and "bounded_implementation" in model["roles"]
        and (identity == preferred or "mechanical_only" in model["roles"])
    )


def bounded_execution_policy(catalog: dict[str, Any] | None = None) -> BoundedExecutionPolicy:
    """The validated bounded-worker policy: who advises, which models need an envelope, and what it holds."""
    catalog = catalog or load_model_catalog()
    route = catalog["execution_routing"]["sol_advised_bounded"]
    envelope = advisory_role_policy(BOUNDED_ADVISORY_ENVELOPE_ROLE, catalog)
    return BoundedExecutionPolicy(
        advisor_model_id=route["advisor"]["model_id"],
        advisor_role=envelope.role,
        advisor_route=envelope.route,
        advisor_fence=envelope.fence,
        advisor_output_fields=envelope.output_fields,
        bounded_worker_model_id=route["preferred_worker"]["model_id"],
    )


@dataclass(frozen=True)
class AdvisoryRolePolicy:
    """One ``advisory_roles`` entry: the typed object its advisor returns, and who may advise."""

    role: str
    route: str
    effort: str
    fence: str
    output_fields: tuple[str, ...]
    # Family -> the active models holding the role in that family.
    advisors: Mapping[str, tuple[str, ...]]

    @property
    def advisor_models(self) -> frozenset[str]:
        return frozenset(model for models in self.advisors.values() for model in models)


def advisory_role_policy(role: str, catalog: dict[str, Any] | None = None) -> AdvisoryRolePolicy:
    """The validated ``advisory_roles.<role>`` entry; KeyError when the catalog has no such role."""
    catalog = catalog or load_model_catalog()
    entry = (catalog.get(ADVISORY_ROLES_KEY) or {})[role]
    return AdvisoryRolePolicy(
        role=role,
        route=f"{ADVISORY_ROLES_KEY}.{role}",
        effort=entry["effort"],
        fence=entry["fence"],
        output_fields=tuple(entry["output_fields"]),
        advisors=_advisory_role_holders(catalog["models"], role),
    )


def cursor_pinned_models(catalog: dict[str, Any] | None = None) -> tuple[str, ...]:
    """The concrete Cursor pins that replace Auto: the seat pin first, then the rest of the allowlist."""
    source = catalog or load_model_catalog()
    seat = source["orchestrator_seats"].get("cursor")
    if not seat:
        return ()
    pin = seat["model_id"]

    def _gen():
        for model in seat["auto_allowlist"]:
            if model and model != pin:
                yield model

    return (pin, *_gen()) if pin else tuple(_gen())


def cursor_non_dispatch_model_refusal(model: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """Return a typed refusal unless ``model`` is a concrete approved Cursor pin.

    For Cursor paths outside delegate's admitted implementation dispatch (bridge
    review, consult, discuss and queued-ask drains): Auto is never admitted there,
    and a missing model is refused rather than defaulted, because the legacy
    default was Auto (operator decision 2026-09-30, #9274).
    """
    pins = cursor_pinned_models(catalog)
    if not pins:
        return (
            f"there is no approved Cursor model pin ({CURSOR_NO_APPROVED_PIN_CODE}); "
            "a new pin is an operator decision (GROK-CANCEL-1110)"
        )
    fix = f"pin {' or '.join(pins)} (operator decision 2026-09-30, #9274)"
    text = str(model or "").strip()
    if not text:
        return f"no concrete Cursor model is pinned ({CURSOR_MODEL_UNPINNED_CODE}); {fix}"
    if is_cursor_auto_selector(text):
        return (
            f"model {text!r} runs only a delegate-admitted write implementation dispatch "
            f"({CURSOR_AUTO_OUTSIDE_CODING_TASK_CODE}); {fix}"
        )
    try:
        apply_cursor_model_pins(text, catalog)
    except ModelCatalogError as exc:
        return f"model {text!r} is not an approved Cursor pin ({CURSOR_MODEL_NOT_APPROVED_CODE}); {fix}; {exc}"
    return None


def is_cursor_auto_selector(model: Any) -> bool:
    """Recognize Cursor selectors without depending on the installed runtime.

    Catalog lint and shell launchers also load this module before runtime
    installation. Keep this predicate aligned with runtime model_families.
    """
    text = str(model or "").strip().casefold()
    for prefix in ("cursor:", "cursor/"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    return text in {"auto", "default"}


def resolve_catalog_model_id(model: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """Resolve aliases, harness prefixes, effort suffixes and bracket overrides (one identity: ``canonical_model_id``)."""
    return canonical_model_id(model, catalog)


def runtime_model_matches_requested(
    requested_model: str, runtime_model: str, catalog: dict[str, Any] | None = None,
) -> bool:
    """Compare runtime attribution to an exact pin or its catalogued runtime IDs.

    This classifies substitution telemetry only; it does not grant review
    admission or replace the recorder's source-bound runtime attestation.
    """
    if requested_model == runtime_model:
        return True
    catalog = catalog or load_model_catalog()
    model_id = resolve_catalog_model_id(requested_model, catalog)
    return bool(model_id and runtime_model in catalog["models"][model_id].get("runtime_model_ids", []))


def effort_refusal(model: Any, effort: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """Refuse an explicit effort outside the model's catalog ``efforts`` list (operator 2026-11-17).

    A model without the field, an unknown model and an omitted effort return None:
    the adapter default applies and other gates own unknown ids. Never maps an effort.
    """
    if effort is None:
        return None
    catalog = catalog or load_model_catalog()
    model_id = resolve_catalog_model_id(str(model or "").strip(), catalog)
    allowed = catalog["models"].get(model_id, {}).get("efforts") if model_id else None
    if allowed is None or effort in allowed:
        return None
    return (f"model {model_id} does not offer effort {effort!r}; offered: {', '.join(allowed)} "
            f"(model catalog models.{model_id}.efforts)")


def driver_model_refusal(
    provider: str, model: str, effort: str | None = None, catalog: dict[str, Any] | None = None,
) -> str | None:
    """Why the catalog does not let ``model`` drive a ``provider`` lane, or None.

    The one rule for the launchers, the compaction check and a host override of ``driver_lanes.json``: an active
    model of the provider's family with the orchestration role, at an effort it offers.
    """
    catalog = catalog or load_model_catalog()
    seat = catalog["orchestrator_seats"].get(provider)
    claude = provider == "claude"  # not-a-parameter: a launcher kind; only Claude Code has the [1m] suffix
    spec = catalog["models"].get(model.removesuffix("[1m]") if claude else model)
    if (
        seat is None or spec is None or spec["lifecycle"] != "active" or "orchestration" not in spec["roles"]
        or spec["family"] != catalog["models"][seat["model_id"]]["family"]
    ):
        return f"model {model!r} is not certified for the {provider} driver."
    if effort and effort not in VALID_CODEX_EFFORTS:
        return f"unknown effort {effort!r}; expected one of {', '.join(sorted(VALID_CODEX_EFFORTS))}"
    return effort_refusal(model, effort or None, catalog)


def session_model_refusal(
    provider: str, model: str, effort: str | None = None, catalog: dict[str, Any] | None = None,
) -> str | None:
    """Why an interactive ``provider`` session may not run ``model``, or None. Only a seat with ``session_models`` limits it."""
    catalog = catalog or load_model_catalog()
    approved = catalog["orchestrator_seats"].get(provider, {}).get("session_models")
    if approved is not None and model not in approved:
        return f"{provider.capitalize()} model {model} rejected; approved models are {', '.join(approved)}."
    return effort_refusal(model, effort or None, catalog)


def configured_seat(provider: str, epic: str = "", alias: str = "default") -> tuple[str, str]:
    """The configured ``(model, effort)`` of a ``provider`` session on lane ``epic``, a selector such as ``infra.devops``.

    A Claude or Codex lane has its own row in ``driver_lanes.json``. Without a row, Claude takes the lead lane's and
    Codex the agent default. Gemini has one certified variant; Muse has the agent default. ``alias`` replaces the
    model by the one a Claude family name (``opus``) means. A missing value raises, never falls back.
    """
    from lu_machinery.config_layer.cli import config_values

    if provider == "gemini":  # not-a-parameter: a launcher kind, not an account
        seat = load_model_catalog()["orchestrator_seats"]["agy"]
        return f"{seat['model_id']}-{seat['effort']}", seat["effort"]
    from lu_machinery.ops.driver_lanes import load_registry
    from lu_machinery.orchestration.launcher_aliases import load_launcher_bindings

    lanes = [lane for lane in load_registry().lanes if lane.kind == provider]
    # Lane rows hold the selector as an operator types it; an alias finds the row of the lane it means.
    names = (epic, load_launcher_bindings().get(epic, ("", epic.removeprefix("infra.")))[1]) if epic else ()
    lane = next((lane for name in names for lane in lanes if lane.epic == name), None)
    if lane is None and provider == "claude":  # not-a-parameter: a launcher kind; the lead lane is a Claude lane
        lane = next((lane for lane in lanes if lane.lead), None)
        if lane is None:
            raise ModelCatalogError("driver_lanes.json: no lead Claude lane")
    if lane is not None:
        return (lane.model if alias == "default" else _claude_alias(alias)), lane.effort
    model, effort = config_values("agent_defaults.yaml", [f"agents.{provider}.default_{key}" for key in ("model", "effort")])
    return model, effort


def _claude_alias(alias: str) -> str:
    """The catalog id a launcher's Claude family name means: the model that claims it, else the family's newest."""
    from lu_machinery.dispatcher.providers.claude import model_id

    claims = [name for name, spec in load_model_catalog()["models"].items() if spec.get("launcher_alias") == alias]
    model = claims[0] if len(claims) == 1 else None if claims else model_id(alias)
    if not model:
        raise ModelCatalogError(f"no single catalog model for the alias {alias!r}")
    return model


def mode_refusal(model: Any, mode: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """Refuse a sandbox mode outside the model's catalog ``modes`` list.

    Astra 6.2's one use is an extra read-only security review (operator 2026-11-17), so its
    entry lists only read-only. An empty list closes the model, and its recorded work still resolves.
    A model without the field and an unknown model return None.
    """
    catalog = catalog or load_model_catalog()
    model_id = resolve_catalog_model_id(str(model or "").strip(), catalog)
    allowed = catalog["models"].get(model_id, {}).get("modes") if model_id else None
    if allowed is None or mode in allowed:
        return None
    if not allowed and "observed_name" in catalog["models"][model_id]:
        return (f"model {model_id} is not open yet: nobody has seen its name in the provider's own list. Enter it at "
                f"models.{model_id}.observed_name in the model catalog (docs/runbooks/grok-5.md)")
    if not allowed:
        return f"model {model_id} is closed: the model catalog allows it no mode (models.{model_id}.modes)"
    return (f"model {model_id} does not run in mode {mode!r}; allowed: {', '.join(allowed)} "
            f"(model catalog models.{model_id}.modes)")


def fast_variant_refusal(agent: Any, model: Any) -> str | None:
    """Refuse every fast variant on the Grok program and on Cursor, and of any Grok model elsewhere (#3980).

    It reads the requested spelling, before any identity lookup: ``canonical_model_id`` drops a bracket
    (``<id>[fast=true]``), which the Grok program accepts as a request for the fast variant.
    """
    text = str(model or "").strip()
    folded = text.casefold()
    if "fast" not in folded or not (str(agent or "").strip().casefold() in _FAST_LOCKED_AGENTS or "grok" in folded):
        return None
    return (f"FAST_MODEL_REFUSED: {text!r} is a fast variant. The fleet never runs a fast variant on the Grok program "
            "or on Cursor, and nothing replaces it. Name the standard model (decision of 2027-01-01, #3980)")


def grok_wire_model(model: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """The id ``grok --model`` takes for an exact catalog id, listed id or reported id; else None.

    Only whole spellings count: an effort suffix or a bracket is not dropped here, so none is lost on the way.
    """
    text = str(model or "").strip()
    catalog = catalog or load_model_catalog()
    for model_id, spec in catalog["models"].items():
        wire = spec.get("routing_wire_ids", {}).get("native_grok")
        if wire and text in (model_id, wire, *spec.get("runtime_model_ids", [])):
            return str(wire)
    return None


def grok_is_open() -> bool:
    """Whether the Grok program may run any catalog model now. An unreadable catalog runs none."""
    try:
        catalog = load_model_catalog()
    except (OSError, ValueError):
        return False
    return any(
        spec["lifecycle"] == "active" and "native_grok" in spec["transports"]
        and any(mode_refusal(model_id, mode, catalog) is None for mode in VALID_DISPATCH_MODES)
        for model_id, spec in catalog["models"].items()
    )


def retired_model_refusal(
    model: Any, catalog: dict[str, Any] | None = None, *, review_context: Mapping[str, Any] | None = None,
) -> str | None:
    """Refuse retired ids using the same canonical identity as review admission.

    Delegate, the runner and adapter model guards call this before side effects.
    Unknown ids return None; transport gates own them. An unknown spelling that extends a retired
    or red-team-only id (``claude-opus-5-6``, ``gemma-4-26b-a4b-it``) names no catalog model, but
    stays refused here as it was before identity stopped reading it as that model (C-4967).
    """
    text = str(model or "").strip()
    if not text:
        return None
    catalog = catalog or load_model_catalog()
    models = catalog["models"]
    model_id = resolve_catalog_model_id(text, catalog)
    if model_id is None:
        prefix = _catalog_match(text, catalog, variants_only=False)
        if prefix is None:
            return None
        if models[prefix]["lifecycle"] == "retired":
            return f"model {text!r} names no catalog model; its prefix {prefix} is retired in the model catalog"
        if models[prefix].get("red_team_only"):
            return f"model {text!r} names no catalog model; its prefix {prefix} is restricted to red-team review (#10437)"
        return None
    entry = models[model_id]
    if restriction := entry.get("red_team_only"):
        expiry = datetime.fromisoformat(restriction["expires_at"].replace("Z", "+00:00"))
        if datetime.now(UTC) >= expiry:
            return f"model {text!r} red-team exception expired at {restriction['expires_at']}"
        context = review_context or {}
        author_values = context.get("author_models", ())
        if isinstance(author_values, (str, bytes)) or author_values is None:
            author_values = (author_values,)
        # A missing, non-catalog, or model-less author is not the restricted
        # author. Dropping it would admit a branch that is not shown to be
        # that author's. A verified app bot has no model, so it is a gap too.
        author_gap = any(
            resolve_catalog_model_id(value, catalog) != restriction["author_model"] for value in author_values
        ) or bool(context.get("unknown_history")) or bool(context.get("app_bot_commits"))
        if (context.get("review_mode") != restriction["review_mode"] or context.get("review_profile") != restriction["review_profile"]
                or context.get("transport") != restriction["transport"]
                or resolve_catalog_model_id(context.get("author_model"), catalog) != restriction["author_model"]
                or author_gap
                or context.get("requested_role") not in (None, "", restriction["role"])):
            return f"model {text!r} is restricted to red-team code review of {restriction['author_model']}-authored PRs through {restriction['transport']} (#10437)"
        return None
    if entry["lifecycle"] != "retired":
        return None
    replacement = models[model_id].get("replaced_by")
    advice = f"use {replacement}" if replacement else "use an active catalog model"
    return f"model {text!r} is retired in the model catalog ({model_id}); {advice}"


def agy_review_selector_refusal(model: str, model_id: str, spec: Mapping[str, Any]) -> str | None:
    """A Gemini review seat pins one wire selector on AGY and the Gemini API, whatever variants the runtime knows."""
    wire_id = spec.get("routing_wire_ids", {}).get("agy")
    if spec["transports"] and set(spec["transports"]) <= {"agy", "opencode"} and wire_id and model not in (model_id, wire_id, *spec.get("aliases", ())):
        return f"REVIEW_SELECTOR_REFUSED: {model!r} is not the pinned AGY review selector {wire_id!r}"
    return None


def activity_role_refusal(
    model: Any, activity: str, catalog: dict[str, Any] | None = None, *,
    review_context: Mapping[str, Any] | None = None,
) -> str | None:
    """Refuse a model pin whose catalog ``roles`` admit no ``activity`` (#9583).

    ``activity`` is ``review`` (a review, critique or approval of record) or
    ``consult`` (an ACP ask, consult or discussion, which the review roles also
    admit); ``review_scheduler.activity_roles`` names the roles each admits. A
    retired model holds no role. Unknown ids return None; transport and
    resolver gates own them.
    """
    text = str(model or "").strip()
    if not text:
        return None
    catalog = catalog or load_model_catalog()
    model_id = resolve_catalog_model_id(text, catalog)
    if model_id is None:
        return None
    if refusal := retired_model_refusal(
        model_id, catalog, review_context=review_context if activity == REVIEW_ACTIVITY else None,
    ):
        return refusal
    activity_roles = catalog["review_scheduler"]["activity_roles"]
    admitted = set(activity_roles[REVIEW_ACTIVITY])
    if activity == CONSULT_ACTIVITY:
        admitted.discard("second_review")
        admitted |= set(activity_roles[CONSULT_ACTIVITY])
    elif activity != REVIEW_ACTIVITY:
        raise ValueError(f"unknown activity {activity!r}; expected one of {sorted(ACTIVITIES)}")
    spec = catalog["models"][model_id]
    roles = spec["roles"]
    if admitted.intersection(roles):
        if activity == REVIEW_ACTIVITY:
            return agy_review_selector_refusal(text, model_id, spec)
        return None
    work = "review, critique or approval" if activity == REVIEW_ACTIVITY else "ACP ask, consult or discussion"
    return (
        f"model {text!r} ({model_id}) holds no {work} role in the model catalog (roles: {', '.join(roles)}; "
        f"review_scheduler.activity_roles.{activity}, #9583)"
    )


def risk_reviewer_refusal(model: Any, risk: Any, catalog: dict[str, Any] | None = None) -> str | None:
    """Refuse a formal reviewer outside ``review_scheduler.risk_reviewer_models`` for ``risk`` (#9538, #9769).

    A risk with no listed models admits every model; this gate only narrows.
    """
    catalog = catalog or load_model_catalog()
    risk_key = str(risk or "").strip().casefold()
    allowed = ((catalog.get("review_scheduler") or {}).get("risk_reviewer_models") or {}).get(risk_key)
    if not allowed:
        return None
    model_id = resolve_catalog_model_id(str(model or "").strip(), catalog)
    if model_id in allowed:
        return None
    return (
        f"a formal review at {risk_key} risk is performed only by {', '.join(allowed)} "
        f"(operator decisions #9538, #9769); got {model_id or model!r}"
    )


def unknown_model_refusal(model: Any) -> str:
    """The one refusal wording for a model string that names no catalog model."""
    return f"model {model!r} is not in the model catalog"


def require_execution_model(
    model: str, *, transport: str, catalog: dict[str, Any] | None = None,
) -> str:
    """Reject frozen audit defaults before provider or configuration side effects.

    Historical model palettes remain readable; they do not authorize new runs.
    Retirement uses the canonical refusal path shared with fleet admission.
    """
    catalog = catalog or load_model_catalog()
    refusal = retired_model_refusal(model, catalog)
    if refusal:
        raise ModelCatalogError(refusal)
    model_id = resolve_catalog_model_id(model, catalog)
    if model_id is None:
        raise ModelCatalogError(unknown_model_refusal(model))
    _require_routable_model(catalog["models"], model_id, "execution model", deepseek_execution=True)
    entry = catalog["models"][model_id]
    if entry["family"] == "deepseek" and transport != "opencode":
        raise ModelCatalogError("DeepSeek coding requires the opencode transport by core.md P2")
    if entry["lifecycle"] not in {"active", "fallback"}:
        raise ModelCatalogError(f"model {model!r} is not admitted for execution")
    if transport not in entry["transports"]:
        raise ModelCatalogError(f"model {model!r} has no admitted {transport} transport")
    return model_id


def kimi_historical_labels(catalog: dict[str, Any] | None = None) -> frozenset[str]:
    """Casefolded ids and aliases of every retired Kimi catalog model.

    Admission still recognises a stored ``k3`` after transports are emptied.
    Other Moonshot models, including Composer, are not included.
    """
    models = (catalog or load_model_catalog())["models"]
    labels: set[str] = set()
    for model_id, model in models.items():
        if "kimi" not in str(model_id).casefold():
            continue
        labels.add(str(model_id).casefold())
        for alias in model.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                labels.add(alias.casefold())
    return frozenset(labels)


def glm_model_aliases(catalog: dict[str, Any] | None = None) -> dict[str, str]:
    """Return every supported GLM input alias mapped to its catalog model id."""
    models = (catalog or load_model_catalog())["models"]
    aliases: dict[str, str] = {}
    for model_id, model in models.items():
        if "glmcc" not in model.get("transports", []):
            continue
        aliases[model_id] = model_id
        aliases.update({alias: model_id for alias in model.get("aliases", [])})
    return aliases


def resolve_glm_model(model: str, catalog: dict[str, Any] | None = None) -> tuple[str, dict[str, str]]:
    """Resolve one GLM input alias to native and GLMCC route metadata."""
    source = catalog or load_model_catalog()
    if refusal := retired_model_refusal(model, source):
        raise ModelCatalogError(refusal)
    aliases = glm_model_aliases(source)
    try:
        model_id = aliases[model]
    except KeyError as exc:
        raise ModelCatalogError(f"unsupported GLM model {model!r}; allowed: {sorted(aliases)}") from exc
    return model_id, source["models"][model_id]["glm_routes"]


def _checkout_relative(relative: str) -> str:
    """The checkout-relative name of machinery file ``relative``.

    It starts with the package's directory name, the one checkout paths use, taken from this
    module's unresolved location, so neither a symlinked package nor a short import spelling
    changes it. This module does not import ``repo_root``: launchers and standalone catalog
    copies run it without ``common/``.
    """
    package = Path(os.path.abspath(__file__)).parents[1].name
    return f"{package}/{relative}"


def _main() -> int:
    """Expose catalog-backed model resolution for shell launchers."""
    import argparse
    import os

    # Named as it was started: by its import name under ``-m``, else by its file.
    entry = f"-m {__spec__.name}" if __spec__ is not None else os.fspath(__file__)
    related = _checkout_relative("config/model_catalog.yaml")
    parser = argparse.ArgumentParser(
        description=(
            "Resolve routing roles or GLM aliases and refuse retired models for shell launchers.\n"
            "Use for catalog admission and route lookup, not provider-health or quota probing."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python {entry} --resolve-glm-model glm --format glmcc\n"
            f"  .venv/bin/python {entry} --check-retired-model MODEL --driver claude --effort high\n"
            f"  .venv/bin/python {entry} --configured-seat claude --epic devops\n"
            f"  .venv/bin/python {entry} --resolve-role bounded_advisor\n"
            "Outputs: model id, tab-separated alias route fields, a seat's model and effort lines, or\n"
            "role-resolution JSON on stdout; no writes.\n"
            "Exit codes: 0 resolved or launcher-admitted; 2 refused model, invalid arguments or unknown route;\n"
            "4 model not certified for the driver.\n"
            f"Related: {related}."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--resolve-glm-model", metavar="ALIAS", help="GLM catalog alias to resolve, e.g. glm")
    group.add_argument("--resolve-role", metavar="ROLE", help="Stable routing role to inspect as JSON, e.g. bounded_advisor")
    group.add_argument(
        "--check-retired-model", metavar="MODEL",
        help="Launcher gate: refuse retired identities and mechanical-only pins; aliases/context suffixes resolve through the catalog",
    )
    group.add_argument(
        "--configured-seat", metavar="PROVIDER", choices=("claude", "codex", "gemini", "muse"),
        help="Print the configured model and effort of a launcher seat, one per line",
    )
    parser.add_argument("--epic", default="", help="Lane of --configured-seat, e.g. devops; default: no lane")
    parser.add_argument("--alias", default="default", help="Claude family name for --configured-seat, e.g. opus; default: the lane's model")
    seat = parser.add_mutually_exclusive_group()
    seat.add_argument("--driver", metavar="PROVIDER", help="With --check-retired-model: also require driver certification, e.g. codex")
    seat.add_argument("--session", metavar="PROVIDER", help="With --check-retired-model: also require an approved session model, e.g. codex")
    parser.add_argument("--effort", default="", help="Effort to check with --driver or --session, e.g. high; default: not checked")
    parser.add_argument(
        "--format", choices=("native", "glmcc"), default="native",
        help="Alias output: model id (native, default) or route fields (glmcc); roles always emit JSON",
    )
    parser.add_argument("--purpose", choices=("inspect", "launch"), default="inspect",
                        help="Role inspection or explicit launch argv construction (default: inspect; never executes)")
    parser.add_argument("--transport", help="Optional role transport filter, e.g. native_codex; default: all")
    parser.add_argument("--family", help="Optional role independence-family filter, e.g. openai; default: all")
    parser.add_argument("--role-context-file", type=Path, help="Optional role context JSON path; default: no requirements")
    parser.add_argument("--role-health-file", type=Path, help="Optional role health JSON path; default: unknown observation, v1 ranking")
    args = parser.parse_args()

    if args.resolve_role:
        import json

        from lu_machinery.common import json_depth

        try:
            context = json_depth.loads(args.role_context_file.read_text(), max_depth=512) if args.role_context_file else None
            health = json_depth.loads(args.role_health_file.read_text(), max_depth=512) if args.role_health_file else None
            resolution = resolve_role(args.resolve_role, purpose=args.purpose, transport=args.transport,
                                      family=args.family, context=context, health=health)
        except (ModelCatalogError, ValueError, OSError) as exc:
            parser.error(str(exc))
        print(json.dumps(resolution.to_dict(), indent=2))
    elif args.check_retired_model:
        try:
            refusal = retired_model_refusal(args.check_retired_model)
            identity = canonical_model_id(args.check_retired_model)
            if identity and "mechanical_only" in load_model_catalog()["models"][identity]["roles"]:
                refusal = "MECHANICAL_TASK_REFUSED: mechanical-only models cannot launch driver/interactive seats; use a typed dispatch (#9996)"
        except (ModelCatalogError, ValueError) as exc:
            parser.error(str(exc))
        code = 2
        if not refusal and args.driver:
            refusal, code = driver_model_refusal(args.driver, args.check_retired_model, args.effort), 4
        elif not refusal and args.session:
            refusal = session_model_refusal(args.session, args.check_retired_model, args.effort)
        if refusal:
            print(refusal, file=sys.stderr)
            return code
    elif args.configured_seat:
        try:
            print("\n".join(configured_seat(args.configured_seat, args.epic, args.alias)))
        except ValueError as exc:
            parser.error(str(exc))
    elif args.resolve_glm_model:
        try:
            model_id, routes = resolve_glm_model(args.resolve_glm_model)
        except (ModelCatalogError, ValueError) as exc:
            parser.error(str(exc))
        if args.format == "native":
            print(model_id)
        else:
            print(
                "\t".join(
                    (
                        routes["glmcc_alias"],
                        routes["platform_model_id"],
                        routes["coding_model_id"],
                        routes["context_profile"],
                    )
                )
            )
    return 0


def catalog_age_days(catalog: dict[str, Any], *, as_of: date | None = None) -> int:
    """Return non-negative catalog age; future review dates fail structurally."""
    today = as_of or date.today()
    reviewed = date.fromisoformat(str(catalog["reviewed_on"]))
    age = (today - reviewed).days
    if age < 0:
        raise ModelCatalogError(f"reviewed_on {reviewed.isoformat()} is in the future relative to {today.isoformat()}")
    return age


def catalog_is_stale(catalog: dict[str, Any], *, as_of: date | None = None) -> bool:
    return catalog_age_days(catalog, as_of=as_of) > int(catalog["refresh_after_days"])
