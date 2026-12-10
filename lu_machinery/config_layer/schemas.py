"""Schema validators for merged runtime configuration documents.

Every validator checks the merged result (packaged defaults plus any runtime
override) and raises :class:`ConfigOverrideError` naming the exact file and
dotted key path on any schema, type, range, or unknown-key violation.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NoReturn

from lu_machinery.config_layer.loader import ConfigOverrideError

ValidatorFn = Callable[[Any, Path], None]
_REGISTRY: dict[str, ValidatorFn] = {}


def register_schema(name: str, validator: ValidatorFn) -> None:
    """Register a schema validator for packaged config filename ``name``."""
    _REGISTRY[name] = validator


def _fail(file_path: Path, key: str, message: str) -> NoReturn:
    raise ConfigOverrideError(file_path, key, message)


def _require_dict(value: Any, file_path: Path, key: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(file_path, key, f"expected a mapping, got {type(value).__name__}")
    return value


def _require_list(value: Any, file_path: Path, key: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(file_path, key, f"expected a list, got {type(value).__name__}")
    return value


def _require_str(value: Any, file_path: Path, key: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(file_path, key, f"expected a string, got {type(value).__name__}")
    if not allow_empty and not value.strip():
        _fail(file_path, key, "must be a non-empty string")
    return value


def _require_bool(value: Any, file_path: Path, key: str) -> bool:
    if not isinstance(value, bool):
        _fail(file_path, key, f"expected a boolean, got {type(value).__name__}")
    return value


def _require_int(
    value: Any,
    file_path: Path,
    key: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(file_path, key, f"expected an integer, got {type(value).__name__}")
    if min_val is not None and value < min_val:
        _fail(file_path, key, f"must be >= {min_val}, got {value}")
    if max_val is not None and value > max_val:
        _fail(file_path, key, f"must be <= {max_val}, got {value}")
    return value


def _require_number(
    value: Any,
    file_path: Path,
    key: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
    exclusive_min: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _fail(file_path, key, f"expected a finite number, got {value!r}")
    num = float(value)
    if exclusive_min is not None and num <= exclusive_min:
        _fail(file_path, key, f"must be > {exclusive_min}, got {num}")
    if min_val is not None and num < min_val:
        _fail(file_path, key, f"must be >= {min_val}, got {num}")
    if max_val is not None and num > max_val:
        _fail(file_path, key, f"must be <= {max_val}, got {num}")
    return num


def _check_keys(
    mapping: Mapping[str, Any],
    file_path: Path,
    prefix: str,
    *,
    required: frozenset[str] = frozenset(),
    allowed: frozenset[str] | None = None,
) -> None:
    keys = set(mapping.keys())
    for missing in sorted(required - keys):
        key_path = f"{prefix}.{missing}" if prefix else missing
        _fail(file_path, key_path, "missing required key")
    if allowed is not None:
        for unknown in sorted(keys - allowed):
            key_path = f"{prefix}.{unknown}" if prefix else unknown
            _fail(file_path, key_path, f"unknown key {unknown!r}")


def _validate_pool_pace(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "subscription_pools", "credit_pools"}),
        allowed=frozenset({"schema_version", "subscription_pools", "credit_pools"}),
    )
    if root["schema_version"] != "pool-pace.v1":
        _fail(file_path, "schema_version", f"must be 'pool-pace.v1', got {root['schema_version']!r}")
    sub_pools = _require_dict(root["subscription_pools"], file_path, "subscription_pools")
    for pool_id, entry in sub_pools.items():
        prefix = f"subscription_pools.{pool_id}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(
            row,
            file_path,
            prefix,
            required=frozenset({"route", "reset_model", "window_hours"}),
            allowed=frozenset({"route", "reset_model", "window_hours", "deplete_within_hours"}),
        )
        route = _require_dict(row["route"], file_path, f"{prefix}.route")
        _check_keys(
            route,
            file_path,
            f"{prefix}.route",
            required=frozenset({"agent", "account"}),
            allowed=frozenset({"agent", "account"}),
        )
        _require_str(route["agent"], file_path, f"{prefix}.route.agent")
        _require_str(route["account"], file_path, f"{prefix}.route.account")
        reset_model = _require_str(row["reset_model"], file_path, f"{prefix}.reset_model")
        if reset_model not in {"fixed_anchor", "rolling"}:
            _fail(file_path, f"{prefix}.reset_model", f"must be 'fixed_anchor' or 'rolling', got {reset_model!r}")
        window_hours = _require_number(row["window_hours"], file_path, f"{prefix}.window_hours", exclusive_min=0, max_val=24 * 31)
        if "deplete_within_hours" in row and row["deplete_within_hours"] is not None:
            _require_number(
                row["deplete_within_hours"],
                file_path,
                f"{prefix}.deplete_within_hours",
                exclusive_min=0,
                max_val=window_hours,
            )
    credit_pools = _require_dict(root["credit_pools"], file_path, "credit_pools")
    for pool_id, entry in credit_pools.items():
        prefix = f"credit_pools.{pool_id}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(
            row,
            file_path,
            prefix,
            required=frozenset({"account", "use", "route", "enabled", "amount", "unit", "reading", "renewal_anchor"}),
            allowed=frozenset({"account", "use", "route", "enabled", "amount", "unit", "reading", "renewal_anchor"}),
        )
        _require_str(row["account"], file_path, f"{prefix}.account")
        use = _require_str(row["use"], file_path, f"{prefix}.use")
        if use not in {"dispatch", "api_batch"}:
            _fail(file_path, f"{prefix}.use", f"must be 'dispatch' or 'api_batch', got {use!r}")
        _require_bool(row["enabled"], file_path, f"{prefix}.enabled")
        if row["route"] is not None:
            route = _require_dict(row["route"], file_path, f"{prefix}.route")
            _require_str(route.get("agent"), file_path, f"{prefix}.route.agent")
            _require_str(route.get("account"), file_path, f"{prefix}.route.account")
        if row["amount"] is not None:
            _require_number(row["amount"], file_path, f"{prefix}.amount", exclusive_min=0)
        unit = _require_str(row["unit"], file_path, f"{prefix}.unit")
        if unit not in {"USD", "credits"}:
            _fail(file_path, f"{prefix}.unit", f"must be 'USD' or 'credits', got {unit!r}")


def _validate_credit_lanes(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "near_cap_remaining_pct", "credit_max_age_s", "rate_limit_window_s", "reset_hold_hours", "lanes"}),
        allowed=frozenset({"schema_version", "near_cap_remaining_pct", "credit_max_age_s", "rate_limit_window_s", "reset_hold_hours", "lanes"}),
    )
    if root["schema_version"] != "credit-lanes.v1":
        _fail(file_path, "schema_version", f"must be 'credit-lanes.v1', got {root['schema_version']!r}")
    _require_number(root["near_cap_remaining_pct"], file_path, "near_cap_remaining_pct", min_val=0.0, max_val=100.0)
    _require_number(root["credit_max_age_s"], file_path, "credit_max_age_s", exclusive_min=0.0)
    _require_number(root["rate_limit_window_s"], file_path, "rate_limit_window_s", exclusive_min=0.0)
    _require_number(root["reset_hold_hours"], file_path, "reset_hold_hours", min_val=0.0)
    lanes = _require_dict(root["lanes"], file_path, "lanes")
    for lane_id, entry in lanes.items():
        prefix = f"lanes.{lane_id}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(row, file_path, prefix, required=frozenset({"allowed_models"}), allowed=frozenset({"allowed_models"}))
        models = _require_list(row["allowed_models"], file_path, f"{prefix}.allowed_models")
        if not models:
            _fail(file_path, f"{prefix}.allowed_models", "must be a non-empty list of model IDs")
        for idx, item in enumerate(models):
            _require_str(item, file_path, f"{prefix}.allowed_models[{idx}]")


def _validate_review_budget_policy(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "repositories"}),
        allowed=frozenset({"version", "repositories", "default_review_rounds", "recent_review_window_days"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1, max_val=1)
    if "default_review_rounds" in root:
        _require_int(root["default_review_rounds"], file_path, "default_review_rounds", min_val=1, max_val=5)
    if "recent_review_window_days" in root:
        _require_int(root["recent_review_window_days"], file_path, "recent_review_window_days", min_val=1, max_val=90)
    repos = _require_dict(root["repositories"], file_path, "repositories")
    for slug, entry in repos.items():
        prefix = f"repositories.{slug}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(row, file_path, prefix, required=frozenset({"review_rounds", "basis"}), allowed=frozenset({"review_rounds", "basis"}))
        _require_int(row["review_rounds"], file_path, f"{prefix}.review_rounds", min_val=1, max_val=5)
        _require_str(row["basis"], file_path, f"{prefix}.basis")


def _validate_review_tiers(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "default", "tiers"}),
        allowed=frozenset({"schema_version", "default", "tiers", "release_version_files"}),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1)
    default_tier = _require_str(root["default"], file_path, "default")
    valid_tiers = {"trivial", "low", "medium", "high", "ukrainian-content"}
    if default_tier not in valid_tiers:
        _fail(file_path, "default", f"must be one of {sorted(valid_tiers)}, got {default_tier!r}")
    tiers = _require_dict(root["tiers"], file_path, "tiers")
    for tier_name, patterns in tiers.items():
        if tier_name not in valid_tiers:
            _fail(file_path, f"tiers.{tier_name}", f"unknown review tier {tier_name!r}")
        items = _require_list(patterns, file_path, f"tiers.{tier_name}")
        for idx, pat in enumerate(items):
            _require_str(pat, file_path, f"tiers.{tier_name}[{idx}]")
    if "release_version_files" in root and root["release_version_files"] is not None:
        _require_dict(root["release_version_files"], file_path, "release_version_files")


def _validate_review_parameters(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    if "parameters_schema" not in root:
        _fail(file_path, "parameters_schema", "missing required key")
    _require_int(root["parameters_schema"], file_path, "parameters_schema", min_val=1, max_val=1)
    for key, val in root.items():
        if key == "parameters_schema":
            continue
        entry = _require_dict(val, file_path, key)
        _check_keys(entry, file_path, key, required=frozenset({"value", "decided", "basis"}))
        _require_str(entry["decided"], file_path, f"{key}.decided")
        _require_str(entry["basis"], file_path, f"{key}.basis")


def _validate_routing_defaults(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "apply_orchestrator_defaults", "roles", "pairs", "handoff", "job_types"}),
        allowed=frozenset({"schema_version", "apply_orchestrator_defaults", "roles", "pairs", "handoff", "job_types"}),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1)
    _require_bool(root["apply_orchestrator_defaults"], file_path, "apply_orchestrator_defaults")
    roles = _require_dict(root["roles"], file_path, "roles")
    for role_name, entry in roles.items():
        row = _require_dict(entry, file_path, f"roles.{role_name}")
        lanes = _require_list(row.get("lanes"), file_path, f"roles.{role_name}.lanes")
        for idx, lane in enumerate(lanes):
            _require_str(lane, file_path, f"roles.{role_name}.lanes[{idx}]")
    _require_list(root["pairs"], file_path, "pairs")
    _require_dict(root["handoff"], file_path, "handoff")
    _require_dict(root["job_types"], file_path, "job_types")


def _validate_agent_budgets(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    if not root:
        _fail(file_path, "<root>", "must define at least one agent budget entry")
    for agent_name, entry in root.items():
        if entry is None:
            continue
        row = _require_dict(entry, file_path, agent_name)
        for sub_k, sub_v in row.items():
            if isinstance(sub_v, dict):
                for leaf_k, leaf_v in sub_v.items():
                    if isinstance(leaf_v, bool):
                        _fail(file_path, f"{agent_name}.{sub_k}.{leaf_k}", "boolean not allowed for budget value")
            elif isinstance(sub_v, bool):
                _fail(file_path, f"{agent_name}.{sub_k}", "boolean not allowed for budget value")


def _validate_agent_fallback_substitutions(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"dispatch_fallbacks", "substitutions"}),
        allowed=frozenset({"dispatch_fallbacks", "substitutions", "worker_resource_policy"}),
    )
    fallbacks = _require_dict(root["dispatch_fallbacks"], file_path, "dispatch_fallbacks")
    for src, dst in fallbacks.items():
        _require_str(dst, file_path, f"dispatch_fallbacks.{src}")
    _require_list(root["substitutions"], file_path, "substitutions")


def _validate_agent_runtime_failover(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(root, file_path, "", required=frozenset({"chains"}), allowed=frozenset({"chains", "default_cooldown_ttl_s"}))
    if "default_cooldown_ttl_s" in root:
        _require_number(root["default_cooldown_ttl_s"], file_path, "default_cooldown_ttl_s", exclusive_min=0)
    chains = _require_dict(root["chains"], file_path, "chains")
    for lane, entry in chains.items():
        prefix = f"chains.{lane}"
        row = _require_dict(entry, file_path, prefix)
        if "cooldown_ttl_s" in row:
            _require_number(row["cooldown_ttl_s"], file_path, f"{prefix}.cooldown_ttl_s", exclusive_min=0)
        routes = _require_list(row.get("routes"), file_path, f"{prefix}.routes")
        if not routes:
            _fail(file_path, f"{prefix}.routes", "must contain at least one route")
        for idx, route in enumerate(routes):
            r = _require_dict(route, file_path, f"{prefix}.routes[{idx}]")
            _require_str(r.get("provider"), file_path, f"{prefix}.routes[{idx}].provider")


def _validate_model_catalog(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "models", "review_ladders", "review_scheduler"}),
        allowed=frozenset({
            "schema_version",
            "reviewed_on",
            "refresh_after_days",
            "quality_tiers",
            "policy",
            "review_scheduler",
            "execution_routing",
            "advisory_roles",
            "models",
            "review_candidates",
            "orchestrator_seats",
            "formal_cf_defaults",
            "review_ladders",
            "usage_pools",
            "budget_substitution_models",
            "routing_schema_version",
            "seats",
            "roles",
        }),
    )
    _require_str(root["schema_version"], file_path, "schema_version")
    _require_dict(root["models"], file_path, "models")
    _require_dict(root["review_ladders"], file_path, "review_ladders")
    _require_dict(root["review_scheduler"], file_path, "review_scheduler")
    # Run the canonical catalog semantic validator so malformed overrides fail loudly.
    from lu_machinery.review.model_catalog import validate_catalog

    try:
        validate_catalog(root)
    except ValueError as exc:
        _fail(file_path, "model_catalog", str(exc))


def _validate_fleet_repos(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(root, file_path, "", required=frozenset({"version", "repos"}), allowed=frozenset({"version", "repos"}))
    _require_int(root["version"], file_path, "version", min_val=1)
    repos = _require_dict(root["repos"], file_path, "repos")
    if not repos:
        _fail(file_path, "repos", "must declare at least one repository")
    for key, entry in repos.items():
        row = _require_dict(entry, file_path, f"repos.{key}")
        _require_str(row.get("github"), file_path, f"repos.{key}.github")
        _require_str(row.get("local_name"), file_path, f"repos.{key}.local_name")


def _validate_issue_streams(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "repos", "streams"}),
        allowed=frozenset({"schema_version", "repos", "streams"}),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1)
    _require_dict(root["repos"], file_path, "repos")
    _require_dict(root["streams"], file_path, "streams")


def _validate_area_assignments(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "assignments"}),
        allowed=frozenset({"schema_version", "assignments", "external_recipients"}),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1)
    _require_dict(root["assignments"], file_path, "assignments")
    if "external_recipients" in root:
        _require_list(root["external_recipients"], file_path, "external_recipients")


def _validate_driver_lanes(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "lanes"}),
        allowed=frozenset({
            "schema_version",
            "description",
            "guard_sender",
            "claude_handoff_pct",
            "codex_max_compactions",
            "codex_drop_pct",
            "handoff_renudge_seconds",
            "quit_retry_seconds",
            "handoff_alert_seconds",
            "human_active_seconds",
            "lanes",
        }),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1)
    for int_field in (
        "claude_handoff_pct",
        "codex_max_compactions",
        "codex_drop_pct",
        "handoff_renudge_seconds",
        "quit_retry_seconds",
        "handoff_alert_seconds",
        "human_active_seconds",
    ):
        if int_field in root:
            _require_int(root[int_field], file_path, int_field, min_val=1)
    _require_list(root["lanes"], file_path, "lanes")


def _validate_context_profiles(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "profiles"}),
        allowed=frozenset({"version", "profiles"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1)
    _require_dict(root["profiles"], file_path, "profiles")


def _validate_fleet_taxonomy(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "areas"}),
        allowed=frozenset({"schema_version", "areas"}),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1)
    _require_dict(root["areas"], file_path, "areas")


def _validate_fleet_communications(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "message_plane", "endpoints"}),
        allowed=frozenset({"version", "message_plane", "formal_review_eligibility_source", "endpoints"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1)
    _require_dict(root["message_plane"], file_path, "message_plane")
    _require_list(root["endpoints"], file_path, "endpoints")


def _validate_code_owners(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "main_owner", "areas"}),
        allowed=frozenset({"version", "main_owner", "areas"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1)
    _require_str(root["main_owner"], file_path, "main_owner")
    _require_list(root["areas"], file_path, "areas")


def _validate_reliability_checklist(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "items"}),
        allowed=frozenset({"version", "items"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1)
    _require_list(root["items"], file_path, "items")


def _validate_stack_pins(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(root, file_path, "", required=frozenset({"pins"}), allowed=frozenset({"pins"}))
    _require_list(root["pins"], file_path, "pins")


def _validate_terminal_abandon_succession(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema", "streams"}),
        allowed=frozenset({"schema", "streams"}),
    )
    _require_str(root["schema"], file_path, "schema")
    _require_dict(root["streams"], file_path, "streams")


def _validate_agents_yaml(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(root, file_path, "", required=frozenset({"agents"}), allowed=frozenset({"agents"}))
    agents = _require_dict(root["agents"], file_path, "agents")
    for agent_name, entry in agents.items():
        prefix = f"agents.{agent_name}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(
            row,
            file_path,
            prefix,
            required=frozenset({"bridge_command", "process_pattern"}),
            allowed=frozenset({"bridge_command", "process_pattern"}),
        )
        _require_str(row["bridge_command"], file_path, f"{prefix}.bridge_command")
        _require_str(row["process_pattern"], file_path, f"{prefix}.process_pattern")


def _validate_backup_allowlist(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "keep", "drop"}),
        allowed=frozenset({"version", "keep", "drop"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1)
    _require_list(root["keep"], file_path, "keep")
    _require_list(root["drop"], file_path, "drop")


def _validate_audit_ignore(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"vulnerabilities"}),
        allowed=frozenset({"vulnerabilities"}),
    )
    _require_list(root["vulnerabilities"], file_path, "vulnerabilities")


def _validate_red_ci_known_failures(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "entries"}),
        allowed=frozenset({"schema_version", "registry_version", "entries"}),
    )
    _require_str(root["schema_version"], file_path, "schema_version")
    _require_list(root["entries"], file_path, "entries")


def _validate_launcher_stream_aliases(data: Any, file_path: Path) -> None:
    if not isinstance(data, str):
        _fail(file_path, "<root>", f"expected TSV text, got {type(data).__name__}")
    for line_no, raw in enumerate(data.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) < 2 or any(not p.strip() for p in parts[:2]):
            _fail(file_path, f"line:{line_no}", "expected at least two non-empty tab-separated columns")


_RESERVE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}:(?:read-only|orchestrator|workspace-write|danger)$")
_CHANNEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ADMISSION_KEYS = frozenset({
    "max_live_write_workers",
    "write_scaler",
    "max_live_orchestrators",
    "max_children_per_turn",
    "max_live_write_workers_per_meter",
    "max_live_write_workers_per_meter_unknown",
    "min_meter_launch_interval_s",
    "min_mem_available_gib",
    "max_load_per_cpu",
    "worker_mem_reserve_gib",
    "worker_mem_reserve_matrix_gib",
    "class_peaks",
    "decay",
    "test_slot_mem_gib",
    "write_admission_headroom_gib",
    "max_test_slot_queue",
    "disk",
    "release_hold_s",
    "disk_alert",
})


def _validate_admission_limits(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "admission"}),
        allowed=frozenset({"schema_version", "admission"}),
    )
    if root["schema_version"] != "admission-limits.v1":
        _fail(file_path, "schema_version", f"must be 'admission-limits.v1', got {root['schema_version']!r}")
    adm = _require_dict(root["admission"], file_path, "admission")
    _check_keys(adm, file_path, "admission", required=_ADMISSION_KEYS, allowed=_ADMISSION_KEYS)
    _require_int(adm["max_live_write_workers"], file_path, "admission.max_live_write_workers", min_val=0)
    scaler = adm["write_scaler"]
    if scaler is not None:
        scaler_map = _require_dict(scaler, file_path, "admission.write_scaler")
        _check_keys(
            scaler_map,
            file_path,
            "admission.write_scaler",
            required=frozenset({"floor", "ceiling", "cadence_s"}),
            allowed=frozenset({"floor", "ceiling", "cadence_s"}),
        )
        floor = _require_int(scaler_map["floor"], file_path, "admission.write_scaler.floor", min_val=1)
        ceiling = _require_int(scaler_map["ceiling"], file_path, "admission.write_scaler.ceiling", min_val=1)
        if floor > ceiling:
            _fail(
                file_path,
                "admission.write_scaler.floor",
                f"must be <= ceiling ({ceiling}), got {floor}",
            )
        _require_int(scaler_map["cadence_s"], file_path, "admission.write_scaler.cadence_s", min_val=1, max_val=3600)
    _require_int(adm["max_live_orchestrators"], file_path, "admission.max_live_orchestrators", min_val=0)
    _require_int(adm["max_children_per_turn"], file_path, "admission.max_children_per_turn", min_val=0)
    _require_int(
        adm["max_live_write_workers_per_meter"],
        file_path,
        "admission.max_live_write_workers_per_meter",
        min_val=0,
    )
    _require_int(
        adm["max_live_write_workers_per_meter_unknown"],
        file_path,
        "admission.max_live_write_workers_per_meter_unknown",
        min_val=1,
    )
    _require_number(adm["min_meter_launch_interval_s"], file_path, "admission.min_meter_launch_interval_s", min_val=0.0)
    _require_number(adm["min_mem_available_gib"], file_path, "admission.min_mem_available_gib", min_val=0.0)
    _require_number(adm["max_load_per_cpu"], file_path, "admission.max_load_per_cpu", min_val=0.0)
    _require_number(adm["worker_mem_reserve_gib"], file_path, "admission.worker_mem_reserve_gib", min_val=0.0)
    matrix = _require_dict(adm["worker_mem_reserve_matrix_gib"], file_path, "admission.worker_mem_reserve_matrix_gib")
    for key, val in matrix.items():
        if not isinstance(key, str) or not _RESERVE_KEY_RE.fullmatch(key):
            _fail(
                file_path,
                f"admission.worker_mem_reserve_matrix_gib.{key}",
                f"key {key!r} must match '<provider>:<mode>'",
            )
        _require_number(val, file_path, f"admission.worker_mem_reserve_matrix_gib.{key}", min_val=0.0)
    class_peaks = _require_dict(adm["class_peaks"], file_path, "admission.class_peaks")
    _check_keys(
        class_peaks,
        file_path,
        "admission.class_peaks",
        required=frozenset({"percentile", "window_days", "min_samples"}),
        allowed=frozenset({"percentile", "window_days", "min_samples"}),
    )
    _require_number(
        class_peaks["percentile"],
        file_path,
        "admission.class_peaks.percentile",
        exclusive_min=0.0,
        max_val=100.0,
    )
    _require_int(class_peaks["window_days"], file_path, "admission.class_peaks.window_days", min_val=1)
    _require_int(class_peaks["min_samples"], file_path, "admission.class_peaks.min_samples", min_val=1)
    decay = _require_dict(adm["decay"], file_path, "admission.decay")
    _check_keys(
        decay,
        file_path,
        "admission.decay",
        required=frozenset({"warmup_s", "peak_window_s", "margin", "floor_gib"}),
        allowed=frozenset({"warmup_s", "peak_window_s", "margin", "floor_gib"}),
    )
    _require_number(decay["warmup_s"], file_path, "admission.decay.warmup_s", min_val=0.0)
    _require_int(decay["peak_window_s"], file_path, "admission.decay.peak_window_s", min_val=1)
    _require_number(decay["margin"], file_path, "admission.decay.margin", min_val=1.0)
    _require_number(decay["floor_gib"], file_path, "admission.decay.floor_gib", min_val=0.0)
    _require_number(adm["test_slot_mem_gib"], file_path, "admission.test_slot_mem_gib", min_val=0.0)
    _require_number(adm["write_admission_headroom_gib"], file_path, "admission.write_admission_headroom_gib", min_val=0.0)
    _require_int(adm["max_test_slot_queue"], file_path, "admission.max_test_slot_queue", min_val=0)
    disk = _require_dict(adm["disk"], file_path, "admission.disk")
    _check_keys(
        disk,
        file_path,
        "admission.disk",
        required=frozenset({"alert_pct", "reap_pct", "refuse_pct"}),
        allowed=frozenset({"alert_pct", "reap_pct", "refuse_pct"}),
    )
    _require_number(disk["alert_pct"], file_path, "admission.disk.alert_pct", min_val=0.0, max_val=100.0)
    reap_pct = _require_number(disk["reap_pct"], file_path, "admission.disk.reap_pct", min_val=0.0, max_val=100.0)
    refuse_pct = _require_number(disk["refuse_pct"], file_path, "admission.disk.refuse_pct", min_val=0.0, max_val=100.0)
    if reap_pct >= refuse_pct:
        _fail(
            file_path,
            "admission.disk.reap_pct",
            f"must be strictly below refuse_pct ({refuse_pct:g}), got {reap_pct:g}",
        )
    _require_number(
        adm["release_hold_s"],
        file_path,
        "admission.release_hold_s",
        exclusive_min=0.0,
        max_val=3600.0,
    )
    disk_alert = _require_dict(adm["disk_alert"], file_path, "admission.disk_alert")
    _check_keys(
        disk_alert,
        file_path,
        "admission.disk_alert",
        required=frozenset({"interval_s", "retry_s", "channel", "publish_timeout_s"}),
        allowed=frozenset({"interval_s", "retry_s", "channel", "publish_timeout_s"}),
    )
    _require_number(disk_alert["interval_s"], file_path, "admission.disk_alert.interval_s", exclusive_min=0.0)
    _require_number(disk_alert["retry_s"], file_path, "admission.disk_alert.retry_s", exclusive_min=0.0)
    channel = _require_str(disk_alert["channel"], file_path, "admission.disk_alert.channel")
    if not _CHANNEL_NAME_RE.fullmatch(channel):
        _fail(file_path, "admission.disk_alert.channel", f"invalid channel name {channel!r}")
    _require_number(
        disk_alert["publish_timeout_s"],
        file_path,
        "admission.disk_alert.publish_timeout_s",
        exclusive_min=0.0,
    )


_BUILTIN_SCHEMAS: dict[str, ValidatorFn] = {
    "admission_limits.yaml": _validate_admission_limits,
    "agent_budgets.yaml": _validate_agent_budgets,
    "agent_fallback_substitutions.yaml": _validate_agent_fallback_substitutions,
    "agent_runtime_failover.yaml": _validate_agent_runtime_failover,
    "agents.yaml": _validate_agents_yaml,
    "area_assignments.yaml": _validate_area_assignments,
    "backup-allowlist.json": _validate_backup_allowlist,
    "code_owners.yaml": _validate_code_owners,
    "context_profiles.yaml": _validate_context_profiles,
    "credit_lanes.yaml": _validate_credit_lanes,
    "driver_lanes.json": _validate_driver_lanes,
    "fleet_communications.yaml": _validate_fleet_communications,
    "fleet_repos.yaml": _validate_fleet_repos,
    "fleet_taxonomy.yaml": _validate_fleet_taxonomy,
    "issue_streams.yaml": _validate_issue_streams,
    "launcher_stream_aliases.tsv": _validate_launcher_stream_aliases,
    "model_catalog.yaml": _validate_model_catalog,
    "npm-audit-ignore.yaml": _validate_audit_ignore,
    "pip-audit-ignore.yaml": _validate_audit_ignore,
    "pool_pace.yaml": _validate_pool_pace,
    "red-ci-known-failures.yaml": _validate_red_ci_known_failures,
    "reliability_checklist.yaml": _validate_reliability_checklist,
    "review_budget_policy.yaml": _validate_review_budget_policy,
    "review_parameters.yaml": _validate_review_parameters,
    "review_tiers.yaml": _validate_review_tiers,
    "routing_defaults.yaml": _validate_routing_defaults,
    "stack_pins.yaml": _validate_stack_pins,
    "terminal_abandon_succession.yaml": _validate_terminal_abandon_succession,
}
_REGISTRY.update(_BUILTIN_SCHEMAS)


def validate_config(name: str, data: Any, file_path: Path) -> None:
    """Validate merged configuration ``data`` for ``name``; raises ``ConfigOverrideError`` on failure."""
    validator = _REGISTRY.get(name)
    if validator is not None:
        validator(data, file_path)
    elif file_path.suffix.lower() in {".yaml", ".yml", ".json"} and not isinstance(data, (dict, list)):
        _fail(file_path, "<root>", f"expected structured mapping or list, got {type(data).__name__}")
