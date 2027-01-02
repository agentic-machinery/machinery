"""Schema validators for merged runtime configuration documents.

Every validator checks the merged result (packaged defaults plus any runtime
override) and raises :class:`ConfigOverrideError` naming the exact file and
dotted key path on any schema, type, range, or unknown-key violation.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from datetime import date as _date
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
    try:
        finite = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:  # an integer beyond the range of a float
        finite = False
    if not finite:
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


def _validate_brief_clauses(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "clauses"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    if root["schema_version"] != "brief-clauses.v1":
        _fail(file_path, "schema_version", "must be 'brief-clauses.v1'")
    clauses = _require_dict(root["clauses"], file_path, "clauses")
    if not clauses:
        _fail(file_path, "clauses", "expected at least one standard clause")
    for marker, body in clauses.items():
        if not isinstance(marker, str) or not re.fullmatch(r"[A-Z][A-Z-]+", marker):
            _fail(file_path, "clauses", "expected uppercase clause names")
        text = _require_str(body, file_path, f"clauses.{marker}")
        if text != text.strip() or not text.isprintable():
            _fail(file_path, f"clauses.{marker}", "expected one printable line without outer whitespace")


def _validate_contract_canary_accounts(data: Any, file_path: Path) -> None:
    from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS
    from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS
    from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS

    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "claude", "codex", "agy"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    if root["schema_version"] != "contract-canary-accounts.v1":
        _fail(file_path, "schema_version", "must be 'contract-canary-accounts.v1'")
    for route, labels in (("agy", AGY_ACCOUNT_LABELS), ("claude", CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS),
                          ("codex", CODEX_SUBSCRIPTION_ACCOUNTS)):
        if _require_str(root[route], file_path, route) not in labels:
            _fail(file_path, route, f"must be one of {', '.join(labels)}")


def _validate_coordinator_reporting(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "context_unknown_alert_seconds", "streams"})
    _check_keys(root, file_path, "", required=keys, allowed=keys | {"areas", "external_areas"})
    if root["schema_version"] != "coordinator-reporting.v1":
        _fail(file_path, "schema_version", "must be 'coordinator-reporting.v1'")
    _require_int(root["context_unknown_alert_seconds"], file_path, "context_unknown_alert_seconds", min_val=1)

    def _check_common(row: dict[str, Any], path: str, text_fields: tuple[str, ...]) -> None:
        for field in (*text_fields, *(f for f in ("next",) if f in row)):
            label = _require_str(row[field], file_path, f"{path}.{field}")
            if len(label) > 160 or not label.isprintable():
                _fail(file_path, f"{path}.{field}", "must be at most 160 printable characters")
        if "resting" in row:
            _require_bool(row["resting"], file_path, f"{path}.resting")
        if "owner" in row and _require_str(row["owner"], file_path, f"{path}.owner") not in {"cto", "none"}:
            _fail(file_path, f"{path}.owner", "must be 'cto' or 'none'")
        _require_int(row.get("silence_minutes", 60), file_path, f"{path}.silence_minutes", min_val=1, max_val=1440)

    required = frozenset({"epic", "name", "milestone"})
    seen: set[int] = set()
    for index, value in enumerate(_require_list(root["streams"], file_path, "streams")):
        path, row = f"streams[{index}]", _require_dict(value, file_path, f"streams[{index}]")
        _check_keys(row, file_path, path, required=required, allowed=required | {"silence_minutes", "answers_for", "area_name", "resting", "owner", "next"})
        epic = _require_int(row["epic"], file_path, f"{path}.epic", min_val=1)
        if epic in seen:
            _fail(file_path, f"{path}.epic", "duplicate stream epic")
        seen.add(epic)
        _check_common(row, path, ("name", "milestone", *(f for f in ("answers_for", "area_name") if f in row)))
    seen_areas: set[str] = set()
    if "areas" in root:
        area_req = frozenset({"id", "name", "answers_for", "repository", "ticket"})
        for index, value in enumerate(_require_list(root["areas"], file_path, "areas")):
            path, row = f"areas[{index}]", _require_dict(value, file_path, f"areas[{index}]")
            _check_keys(row, file_path, path, required=area_req, allowed=area_req | {"owner", "silence_minutes", "resting", "next"})
            slug = _require_str(row["id"], file_path, f"{path}.id")
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug) or slug in seen_areas:
                _fail(file_path, f"{path}.id", "must be a unique lowercase slug")
            seen_areas.add(slug)
            _require_str(row["repository"], file_path, f"{path}.repository")
            _require_int(row["ticket"], file_path, f"{path}.ticket", min_val=1)
            _check_common(row, path, ("name", "answers_for"))
    external_req = frozenset({"id", "name", "lead"})
    for index, value in enumerate(_require_list(root.get("external_areas", []), file_path, "external_areas")):
        path = f"external_areas[{index}]"
        row = _require_dict(value, file_path, path)
        _check_keys(row, file_path, path, required=external_req, allowed=external_req | {"next"})
        slug = _require_str(row["id"], file_path, f"{path}.id")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug) or slug in seen_areas:
            _fail(file_path, f"{path}.id", "must be a unique lowercase slug")
        seen_areas.add(slug)
        _check_common(row, path, ("name", "lead"))


def _validate_checkout_lock(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"inventory_s", "maintenance_s", "kill_grace_s"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    for key in keys:
        _require_int(root[key], file_path, key, min_val=1)


def _validate_advisory_watch(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    limits = ("task_hard_timeout_s", "task_ended_after_hours", "command_timeout_s", "github_timeout_s")
    keys = frozenset({"owner", "scan_every_minutes", "stale_after_minutes", "repos", *limits})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    _require_str(root["owner"], file_path, "owner")
    for key in limits:
        _require_int(root[key], file_path, key, min_val=1)
    every = root["scan_every_minutes"]
    interval = _require_int(every, file_path, "scan_every_minutes", min_val=1, max_val=60)  # not-a-parameter: #3321 requires an hourly scan
    _require_int(root["stale_after_minutes"], file_path, "stale_after_minutes", min_val=interval)
    for name, value in _require_dict(root["repos"], file_path, "repos").items():
        row = _require_dict(value, file_path, f"repos.{name}")
        _check_keys(row, file_path, f"repos.{name}", required=frozenset({"milestone"}), allowed=frozenset({"milestone", "parent"}))
        _require_str(row["milestone"], file_path, f"repos.{name}.milestone")
        if "parent" in row:
            _require_int(row["parent"], file_path, f"repos.{name}.parent", min_val=1)


def _validate_pool_pace(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "subscription_pools", "credit_pools"}),
        allowed=frozenset({"schema_version", "subscription_pools", "credit_pools", "unspent_headroom", "account_watch", "pacing",
                           "closed_pools"}),
    )
    if root["schema_version"] != "pool-pace.v1":
        _fail(file_path, "schema_version", f"must be 'pool-pace.v1', got {root['schema_version']!r}")
    if "unspent_headroom" in root:
        prefix = "unspent_headroom"
        thresholds = _require_dict(root[prefix], file_path, prefix)
        required_keys = frozenset({"material_leftover_pct", "urgent_reset_hours"})
        allowed_keys = required_keys | frozenset({"final_day_hours", "final_day_leftover_pct"})
        _check_keys(thresholds, file_path, prefix, required=required_keys, allowed=allowed_keys)
        _require_number(thresholds["material_leftover_pct"], file_path, f"{prefix}.material_leftover_pct",
                        exclusive_min=0, max_val=100)
        _require_number(thresholds["urgent_reset_hours"], file_path, f"{prefix}.urgent_reset_hours",
                        exclusive_min=0, max_val=24 * 31)
        has_final_hours = thresholds.get("final_day_hours") is not None
        has_final_leftover = thresholds.get("final_day_leftover_pct") is not None
        if has_final_hours != has_final_leftover:
            _fail(file_path, prefix, "final_day_hours and final_day_leftover_pct must be set together")
        if has_final_hours:
            _require_number(thresholds["final_day_hours"], file_path, f"{prefix}.final_day_hours",
                            exclusive_min=0, max_val=24 * 31)
            _require_number(thresholds["final_day_leftover_pct"], file_path, f"{prefix}.final_day_leftover_pct",
                            exclusive_min=0, max_val=100)
    for index, pool in enumerate(_require_list(root.get("closed_pools", []), file_path, "closed_pools")):
        _require_str(pool, file_path, f"closed_pools[{index}]")
    if "account_watch" in root:
        prefix = "account_watch"
        watch = _require_dict(root[prefix], file_path, prefix)
        _check_keys(watch, file_path, prefix, required=frozenset({"enabled"}),
                    allowed=frozenset({"enabled", "verdict_hold_seconds"}))
        _require_bool(watch["enabled"], file_path, f"{prefix}.enabled")
        if "verdict_hold_seconds" in watch:
            _require_number(watch["verdict_hold_seconds"], file_path, f"{prefix}.verdict_hold_seconds", exclusive_min=0)
    sub_pools = _require_dict(root["subscription_pools"], file_path, "subscription_pools")
    for pool_id, entry in sub_pools.items():
        prefix = f"subscription_pools.{pool_id}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(
            row,
            file_path,
            prefix,
            required=frozenset({"route", "reset_model", "window_hours"}),
            allowed=frozenset({"route", "reset_model", "window_hours", "deplete_within_hours",
                               "owner_reserve_pct", "spend_down", "reserved_for_reviews"}),
        )
        if "spend_down" in row:
            _require_bool(row["spend_down"], file_path, f"{prefix}.spend_down")
        if "reserved_for_reviews" in row:
            _require_bool(row["reserved_for_reviews"], file_path, f"{prefix}.reserved_for_reviews")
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
        if "owner_reserve_pct" in row and row["owner_reserve_pct"] is not None:
            _require_number(
                row["owner_reserve_pct"],
                file_path,
                f"{prefix}.owner_reserve_pct",
                min_val=0,
                max_val=100,
            )
            if row["owner_reserve_pct"] >= 100:
                _fail(file_path, f"{prefix}.owner_reserve_pct", "must be < 100")
    credit_pools = _require_dict(root["credit_pools"], file_path, "credit_pools")
    for pool_id, entry in credit_pools.items():
        prefix = f"credit_pools.{pool_id}"
        row = _require_dict(entry, file_path, prefix)
        _check_keys(
            row,
            file_path,
            prefix,
            required=frozenset({"account", "use", "route", "enabled", "amount", "unit", "reading", "renewal_anchor"}),
            allowed=frozenset({
                "account", "use", "route", "enabled", "amount", "unit", "reading", "renewal_anchor", "credit_auto_drain",
            }),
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
        if "credit_auto_drain" in row and row["credit_auto_drain"] is not None:
            drain_prefix = f"{prefix}.credit_auto_drain"
            drain = _require_dict(row["credit_auto_drain"], file_path, drain_prefix)
            drain_keys = frozenset({"enabled", "daily_usd_cap", "owner_approval_ref"})
            _check_keys(drain, file_path, drain_prefix, required=drain_keys, allowed=drain_keys)
            _require_bool(drain["enabled"], file_path, f"{drain_prefix}.enabled")
            _require_number(drain["daily_usd_cap"], file_path, f"{drain_prefix}.daily_usd_cap", exclusive_min=0)
            _require_str(drain["owner_approval_ref"], file_path, f"{drain_prefix}.owner_approval_ref")

    # Keep the API's route, reading and renewal constraints in one place. A
    # document it cannot use must never evict a previously accepted snapshot.
    from lu_machinery.api.subscriptions import PaceConfigError, parse_pace_config

    try:
        parse_pace_config(root)
    except PaceConfigError as exc:
        _fail(file_path, exc.field, "invalid pool pace model")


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


def _validate_review_size_budget(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "mode", "warn_code_lines", "block_code_lines", "warn_owned_files", "exclude"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    if root["schema_version"] != "review-size-budget.v1":
        _fail(file_path, "schema_version", "must be 'review-size-budget.v1'")
    if root["mode"] not in ("warn", "block"):
        _fail(file_path, "mode", "must be 'warn' or 'block'")
    warn = _require_int(root["warn_code_lines"], file_path, "warn_code_lines", min_val=1)
    _require_int(root["block_code_lines"], file_path, "block_code_lines", min_val=warn)
    _require_int(root["warn_owned_files"], file_path, "warn_owned_files", min_val=1)
    _require_str_list(root["exclude"], file_path, "exclude", allow_empty_list=True)


_REVIEW_TIER_LIST_KEYS = frozenset({"high", "ukrainian-content", "trivial", "low"})
_REVIEW_TIER_DEFAULT_VALUES = frozenset({"medium", "high"})


def _packaged_review_tiers() -> dict[str, Any] | None:
    """Return the packaged ``review_tiers.yaml`` baseline so runtime overrides can only narrow gates."""
    import yaml

    from lu_machinery.config_layer.loader import packaged_config_path

    tiers_path = packaged_config_path("review_tiers.yaml")
    if not tiers_path.is_file():
        return None
    raw = yaml.safe_load(tiers_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return None
    return raw


def _validate_review_tiers(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    table_keys = frozenset({"schema_version", "default", "tiers"})
    _check_keys(root, file_path, "", required=table_keys, allowed=table_keys)
    _require_int(root["schema_version"], file_path, "schema_version", min_val=2, max_val=2)
    default_tier = _require_str(root["default"], file_path, "default")
    if default_tier not in _REVIEW_TIER_DEFAULT_VALUES:
        _fail(
            file_path,
            "default",
            f"must be one of {sorted(_REVIEW_TIER_DEFAULT_VALUES)}, got {default_tier!r}",
        )
    tiers = _require_dict(root["tiers"], file_path, "tiers")
    _check_keys(
        tiers,
        file_path,
        "tiers",
        required=_REVIEW_TIER_LIST_KEYS,
        allowed=_REVIEW_TIER_LIST_KEYS,
    )
    validated_tiers: dict[str, list[str]] = {}
    for tier_name in sorted(_REVIEW_TIER_LIST_KEYS):
        items = _require_list(tiers[tier_name], file_path, f"tiers.{tier_name}")
        if not items:
            _fail(file_path, f"tiers.{tier_name}", "must be a non-empty list of path patterns")
        validated_tiers[tier_name] = [
            _require_str(pat, file_path, f"tiers.{tier_name}[{idx}]")
            for idx, pat in enumerate(items)
        ]
    packaged = _packaged_review_tiers()
    if packaged is not None:
        pkg_tiers = packaged.get("tiers")
        if isinstance(pkg_tiers, dict):
            for stricter in ("high", "ukrainian-content"):
                pkg_patterns = pkg_tiers.get(stricter)
                if isinstance(pkg_patterns, list):
                    missing = [p for p in pkg_patterns if p not in validated_tiers[stricter]]
                    if missing:
                        _fail(
                            file_path,
                            f"tiers.{stricter}",
                            f"runtime override may only narrow review tiers; cannot remove packaged {stricter!r} "
                            f"pattern(s): {missing[:3]}",
                        )
            for looser in ("trivial", "low"):
                pkg_patterns = pkg_tiers.get(looser)
                if isinstance(pkg_patterns, list):
                    pkg_set = set(pkg_patterns)
                    added = [p for p in validated_tiers[looser] if p not in pkg_set]
                    if added:
                        _fail(
                            file_path,
                            f"tiers.{looser}",
                            f"runtime override may only narrow review tiers; cannot widen {looser!r} "
                            f"with pattern(s): {added[:3]}",
                        )


_REVIEW_PARAM_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_REVIEW_PARAM_INT_KEYS = frozenset({
    "second_seat_divisor",
    "max_revise_rounds",
    "regeneration_factor",
    "review_failures_terminal_at",
    "unsupported_claim_lessons_to_operator",
    "settle_call_budget",
    "min_planted_per_dimension",
    "min_clean_lessons",
    "rolling_one_in",
    "interval_confidence_percent",
})
_REVIEW_PARAM_CHOICE_KEYS: dict[str, frozenset[str]] = {
    "interval_method_proportion": frozenset({"wilson"}),
    "interval_method_rate": frozenset({"poisson_exact"}),
    "paired_test": frozenset({"mcnemar_exact"}),
}
_REVIEW_PARAM_PATTERN_KEYS = frozenset({"gate_candidate_pattern"})
_REVIEW_PARAM_NULLABLE_FRACTION_KEYS = frozenset({"admission_threshold"})
_REVIEW_PARAM_ALL_KEYS = (
    _REVIEW_PARAM_INT_KEYS
    | frozenset(_REVIEW_PARAM_CHOICE_KEYS)
    | _REVIEW_PARAM_PATTERN_KEYS
    | _REVIEW_PARAM_NULLABLE_FRACTION_KEYS
)


def _validate_review_parameters(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    expected_root = frozenset({"parameters_schema"}) | _REVIEW_PARAM_ALL_KEYS
    _check_keys(root, file_path, "", required=expected_root, allowed=expected_root)
    _require_int(root["parameters_schema"], file_path, "parameters_schema", min_val=1, max_val=1)
    entry_keys = frozenset({"value", "decided", "basis"})
    for name in sorted(_REVIEW_PARAM_ALL_KEYS):
        entry = _require_dict(root[name], file_path, name)
        _check_keys(entry, file_path, name, required=entry_keys, allowed=entry_keys)
        decided = _require_str(entry["decided"], file_path, f"{name}.decided")
        if not _REVIEW_PARAM_DATE_RE.fullmatch(decided):
            _fail(file_path, f"{name}.decided", f"must be a YYYY-MM-DD date string, got {decided!r}")
        _require_str(entry["basis"], file_path, f"{name}.basis")
        value = entry["value"]
        if name in _REVIEW_PARAM_INT_KEYS:
            max_val = 99 if name == "interval_confidence_percent" else None
            _require_int(value, file_path, f"{name}.value", min_val=1, max_val=max_val)
        elif name in _REVIEW_PARAM_CHOICE_KEYS:
            choice = _require_str(value, file_path, f"{name}.value")
            if choice not in _REVIEW_PARAM_CHOICE_KEYS[name]:
                _fail(
                    file_path,
                    f"{name}.value",
                    f"must be one of {sorted(_REVIEW_PARAM_CHOICE_KEYS[name])}, got {choice!r}",
                )
        elif name in _REVIEW_PARAM_PATTERN_KEYS:
            pattern = _require_str(value, file_path, f"{name}.value")
            try:
                re.compile(pattern)
            except re.error as exc:
                _fail(file_path, f"{name}.value", f"is not a valid regular expression: {exc}")
        elif name in _REVIEW_PARAM_NULLABLE_FRACTION_KEYS and value is not None:
            _require_number(value, file_path, f"{name}.value", exclusive_min=0.0, max_val=1.0)


def _validate_routing_defaults(data: Any, file_path: Path) -> None:
    from lu_machinery.fleet import routing_policy

    known_lanes = routing_policy.SUBSCRIPTION_LANES | routing_policy.API_KEY_LANES

    def lane(value: Any, key: str) -> str:
        name = _require_str(value, file_path, key)
        if name not in known_lanes:
            _fail(file_path, key, f"unknown routing lane {name!r}")
        return name

    def lane_order(value: Any, key: str) -> list[str]:
        order = _require_list(value, file_path, key)
        if not order:
            _fail(file_path, key, "must have at least one lane")
        return [lane(item, f"{key}[{i}]") for i, item in enumerate(order)]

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
    _check_keys(roles, file_path, "roles", required=frozenset({"worker", "orchestrator"}))
    for role_name, entry in roles.items():
        row = _require_dict(entry, file_path, f"roles.{role_name}")
        lane_order(row.get("lanes"), f"roles.{role_name}.lanes")
    pair_ids: set[str] = set()
    for idx, item in enumerate(_require_list(root["pairs"], file_path, "pairs")):
        key = f"pairs[{idx}]"
        row = _require_dict(item, file_path, key)
        pair_id = _require_str(row.get("id"), file_path, f"{key}.id")
        if pair_id in pair_ids:
            _fail(file_path, f"{key}.id", "duplicate routing pair")
        pair_ids.add(pair_id)
        for seat in ("executor", "adviser"):
            lane(row.get(seat), f"{key}.{seat}")
    handoff = _require_dict(root["handoff"], file_path, "handoff")
    for kind in ("default", "language"):
        order = lane_order(handoff.get(kind), f"handoff.{kind}")
        if kind == "language" and not routing_policy.LANGUAGE_LANES.intersection(order):
            _fail(file_path, "handoff.language", "no eligible language successor")
    jobs = _require_dict(root["job_types"], file_path, "job_types")
    _check_keys(jobs, file_path, "job_types", required=frozenset({"implement", "orchestrate"}))
    for job, item in jobs.items():
        key = f"job_types.{job}"
        row = _require_dict(item, file_path, key)
        if _require_str(row.get("role"), file_path, f"{key}.role") not in roles:
            _fail(file_path, f"{key}.role", "unknown routing role")
        if row.get("pair") is not None and _require_str(row["pair"], file_path, f"{key}.pair") not in pair_ids:
            _fail(file_path, f"{key}.pair", "unknown routing pair")


def _validate_agent_budgets(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    if not root:
        _fail(file_path, "<root>", "must define at least one agent budget entry")

    def check_amounts(row: dict[str, Any], prefix: str) -> None:
        for key, value in row.items():
            field = f"{prefix}.{key}"
            if key in {"weekly_cap_usd", "promo_weekly_cap_usd", "monthly_cap_usd", "near_cap_usd",
                       "warm_usd", "dispatch_floor_usd"}:
                _require_number(value, file_path, field, min_val=0)
            elif isinstance(value, dict):
                check_amounts(value, field)
            elif key in ("starts_on", "promo_through"):
                _require_str(value, file_path, field)
            else:
                _fail(file_path, field, "unknown budget field")

    for agent_name, entry in root.items():
        if entry is not None:
            check_amounts(_require_dict(entry, file_path, agent_name), agent_name)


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
        required=frozenset({"schema_version", "models", "review_ladders", "review_scheduler", "agy", "muse_models"}),
        allowed=frozenset({
            "schema_version",
            "reviewed_on",
            "refresh_after_days",
            "agy",
            "muse_models",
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
    models = _require_dict(root["models"], file_path, "models")
    for model in _require_str_list(root["muse_models"], file_path, "muse_models"):
        if model not in models:
            _fail(file_path, "muse_models", f"unknown model {model!r}")
    agy = _require_dict(root["agy"], file_path, "agy")
    keys = frozenset({"legacy_aliases"})
    _check_keys(agy, file_path, "agy", required=keys, allowed=keys)
    for model, spec in models.items():
        row = _require_dict(spec, file_path, f"models.{model}")
        if "opencode_api" in row:
            key = f"models.{model}.opencode_api"
            api = _require_dict(row["opencode_api"], file_path, key)
            _require_str(api.get("name"), file_path, f"{key}.name")
            limit = _require_dict(api.get("limit"), file_path, f"{key}.limit")
            for field in ("context", "output"):
                _require_int(limit.get(field), file_path, f"{key}.limit.{field}", min_val=1)
            variants = _require_str_list(api.get("variants"), file_path, f"{key}.variants")
            if api.get("default_variant") not in variants:
                _fail(file_path, f"{key}.default_variant", "must be a supported variant")
        if "agy_selector" in row:
            _require_bool(row["agy_selector"], file_path, f"models.{model}.agy_selector")
    aliases = _require_dict(agy["legacy_aliases"], file_path, "agy.legacy_aliases")
    for label, slug in aliases.items():
        _require_str(label, file_path, "agy.legacy_aliases")
        _require_str(slug, file_path, f"agy.legacy_aliases.{label}")
    _require_dict(root["review_ladders"], file_path, "review_ladders")
    _require_dict(root["review_scheduler"], file_path, "review_scheduler")
    # Run the canonical catalog semantic validator so malformed overrides fail loudly.
    from lu_machinery.review.model_catalog import VALID_CODEX_EFFORTS, canonical_model_id, validate_catalog

    try:
        catalog = validate_catalog(root)
    except ValueError as exc:
        _fail(file_path, "model_catalog", str(exc))
    routing = _require_dict(catalog.get("execution_routing"), file_path, "execution_routing")
    _check_keys(routing, file_path, "execution_routing",
                required=frozenset({"short_rules", "agy_turn", "claude_advised", "lexical_review",
                                    "intake_triage", "codex_transport_health", "release_takeover", "planted_defects"}))
    for lane, family, transport, role in (
        ("agy_turn", "google", "agy", "orchestration"),
        ("intake_triage", "anthropic", "native_claude", "mechanical_classification"),
        ("codex_transport_health", "openai", "native_codex", "implementation"),
        ("claude_advised", "anthropic", "native_claude", "mechanical_only"),
    ):
        key = f"execution_routing.{lane}"
        route = _require_dict(routing[lane], file_path, key)
        pin = _require_str(route.get("model_id"), file_path, f"{key}.model_id")
        identity = canonical_model_id(pin, catalog)
        model_row = models.get(identity) if identity else None
        if (not model_row or model_row["family"] != family or model_row["lifecycle"] != "active"
                or transport not in model_row["transports"] or role not in model_row["roles"]
                or pin != (model_row.get("routing_wire_ids", {}).get(transport) if transport == "agy" else identity)):
            _fail(file_path, f"{key}.model_id", f"expected the active {transport} pin with role {role}")
    for lane in ("lexical_review", "codex_transport_health", "release_takeover", "planted_defects"):
        key = f"execution_routing.{lane}"
        route = _require_dict(routing[lane], file_path, key)
        effort = _require_str(route.get("effort"), file_path, f"{key}.effort")
        if effort not in VALID_CODEX_EFFORTS:
            _fail(file_path, f"{key}.effort", "unknown effort")
        if lane == "codex_transport_health" and effort not in models[route["model_id"]].get("efforts", ()):
            _fail(file_path, f"{key}.effort", "unsupported by the probe model")


def _validate_fleet_repos(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(root, file_path, "", required=frozenset({"version", "repos"}), allowed=frozenset({"version", "repos"}))
    _require_int(root["version"], file_path, "version", min_val=1)
    repos = _require_dict(root["repos"], file_path, "repos")
    if not repos:
        _fail(file_path, "repos", "must declare at least one repository")
    from lu_machinery.common.git_credentials import validated_repository_rows
    from lu_machinery.orchestration.fleet_repos import FleetRepoError, validated_trackers

    try:
        repos = validated_repository_rows(repos)
    except ValueError as exc:
        _fail(file_path, "repos", str(exc))
    for key, entry in repos.items():
        row = _require_dict(entry, file_path, f"repos.{key}")
        _require_str(row.get("github"), file_path, f"repos.{key}.github")
        _require_str(row.get("local_name"), file_path, f"repos.{key}.local_name")
        try:
            validated_trackers(key, row.get("trackers", {}))
        except FleetRepoError as exc:
            _fail(file_path, f"repos.{key}.trackers", str(exc))
        if "credits_map" in row and row["credits_map"] is not None:
            credits_map = _require_str(row["credits_map"], file_path, f"repos.{key}.credits_map")
            if (
                not credits_map.isascii()
                or credits_map != credits_map.strip()
                or credits_map.startswith("/")
                or "\\" in credits_map
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in credits_map)
                or any(part in {"", ".", ".."} for part in credits_map.split("/"))
            ):
                _fail(file_path, f"repos.{key}.credits_map", "must be a clean repo-relative POSIX path")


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
    from lu_machinery.orchestration.issue_stream_audit import _parse_repos, _parse_streams

    try:
        _parse_streams(root["streams"], allow_empty_epics=False, audit_only=False)
        _parse_repos(root)
    except ValueError as exc:
        _fail(file_path, "streams", str(exc))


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
    from lu_machinery.orchestration.validate_fleet_taxonomy import validate_assignments_data

    try:
        validate_assignments_data(root)
    except ValueError as exc:
        _fail(file_path, "assignments", str(exc))


def _validate_driver_lanes(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"schema_version", "lanes", "cto_note_max_chars"}),
        allowed=frozenset({
            "schema_version",
            "description",
            "guard_sender",
            "cto_note_max_chars",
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
        "cto_note_max_chars",
        "claude_handoff_pct",
        "codex_max_compactions",
        "codex_drop_pct",
        "handoff_renudge_seconds",
        "quit_retry_seconds",
        "handoff_alert_seconds",
        "human_active_seconds",
    ):
        if int_field in root:
            maximum = 100 if int_field in {"claude_handoff_pct", "codex_drop_pct"} else None
            _require_int(root[int_field], file_path, int_field, min_val=1, max_val=maximum)
    _require_list(root["lanes"], file_path, "lanes")
    from lu_machinery.ops.driver_lanes import parse_registry

    try:
        parse_registry(root)
    except ValueError as exc:
        _fail(file_path, "lanes", str(exc))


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
    from lu_machinery.lib.context_profiles import validate_registry

    try:
        validate_registry(root)
    except ValueError as exc:
        _fail(file_path, "profiles", str(exc))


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
    from lu_machinery.orchestration.validate_fleet_taxonomy import validate_taxonomy_data

    try:
        validate_taxonomy_data(root)
    except ValueError as exc:
        _fail(file_path, "areas", str(exc))


_SEAT_WAIT_KNOWN_SENDERS = frozenset({"exact", "orchestrator_task", "task_or_registered_slot", "registered_slot"})
_SEAT_WAIT_BODY_FORMATS = frozenset({"json", "text"})
_SEAT_WAIT_JOURNAL_TYPES = frozenset({
    "decision", "landed", "applied", "started", "stopped", "incident", "escalation", "correction", "note",
})


def _require_str_list(value: Any, file_path: Path, key: str, *, allow_empty_list: bool = False) -> list[str]:
    items = _require_list(value, file_path, key)
    if not allow_empty_list and not items:
        _fail(file_path, key, "must be a non-empty list")
    return [_require_str(item, file_path, f"{key}[{idx}]") for idx, item in enumerate(items)]


def _validate_seat_wait(value: Any, file_path: Path) -> None:
    section = _require_dict(value, file_path, "seat_wait")
    _check_keys(
        section,
        file_path,
        "seat_wait",
        required=frozenset({"file_routine_mail", "min_ack_delay_seconds", "journal", "routine_mail_rules"}),
        allowed=frozenset({
            "file_routine_mail",
            "min_ack_delay_seconds",
            "poll_interval_seconds",
            "max_body_bytes",
            "lease_seconds",
            "journal",
            "routine_mail_rules",
        }),
    )
    _require_bool(section["file_routine_mail"], file_path, "seat_wait.file_routine_mail")
    min_ack = _require_number(
        section["min_ack_delay_seconds"], file_path, "seat_wait.min_ack_delay_seconds", min_val=0, max_val=3600,
    )
    if "poll_interval_seconds" in section:
        _require_number(
            section["poll_interval_seconds"],
            file_path,
            "seat_wait.poll_interval_seconds",
            exclusive_min=0,
            max_val=60,
        )
    if "max_body_bytes" in section:
        _require_int(section["max_body_bytes"], file_path, "seat_wait.max_body_bytes", min_val=64, max_val=1048576)
    lease_seconds = 300
    if "lease_seconds" in section:
        lease_seconds = _require_int(
            section["lease_seconds"], file_path, "seat_wait.lease_seconds", min_val=30, max_val=3600,
        )
    if lease_seconds <= min_ack:
        _fail(file_path, "seat_wait.lease_seconds", "must be greater than min_ack_delay_seconds")

    journal = _require_dict(section["journal"], file_path, "seat_wait.journal")
    _check_keys(
        journal,
        file_path,
        "seat_wait.journal",
        required=frozenset({"project", "type"}),
        allowed=frozenset({"project", "type"}),
    )
    _require_str(journal["project"], file_path, "seat_wait.journal.project")
    journal_type = _require_str(journal["type"], file_path, "seat_wait.journal.type")
    if journal_type not in _SEAT_WAIT_JOURNAL_TYPES:
        _fail(file_path, "seat_wait.journal.type", f"unknown journal type {journal_type!r}")

    rules = _require_list(section["routine_mail_rules"], file_path, "seat_wait.routine_mail_rules")
    seen_names: set[str] = set()
    for idx, raw_rule in enumerate(rules):
        prefix = f"seat_wait.routine_mail_rules[{idx}]"
        rule = _require_dict(raw_rule, file_path, prefix)
        _check_keys(
            rule,
            file_path,
            prefix,
            required=frozenset({"name", "known_sender", "kinds", "body_format"}),
            allowed=frozenset({
                "name",
                "senders",
                "sender_prefixes",
                "known_sender",
                "kinds",
                "correlation_ids",
                "correlation_id_prefixes",
                "body_format",
                "body_prefix",
                "body_first_line_any_contains",
                "body_exclude_substrings",
                "json_exact_keys",
                "json_string_fields",
                "json_string_or_list_fields",
                "json_equals",
                "json_empty_fields",
                "journal_project",
                "journal_type",
            }),
        )
        name = _require_str(rule["name"], file_path, f"{prefix}.name")
        if name in seen_names:
            _fail(file_path, f"{prefix}.name", f"duplicate rule name {name!r}")
        seen_names.add(name)

        known_sender = _require_str(rule["known_sender"], file_path, f"{prefix}.known_sender")
        if known_sender not in _SEAT_WAIT_KNOWN_SENDERS:
            _fail(file_path, f"{prefix}.known_sender", f"unknown known_sender mode {known_sender!r}")
        senders = _require_str_list(rule["senders"], file_path, f"{prefix}.senders") if "senders" in rule else []
        sender_prefixes = (
            _require_str_list(rule["sender_prefixes"], file_path, f"{prefix}.sender_prefixes")
            if "sender_prefixes" in rule
            else []
        )
        if known_sender == "exact" and not senders:
            _fail(file_path, f"{prefix}.senders", "required when known_sender is 'exact'")
        if known_sender != "registered_slot" and not senders and not sender_prefixes:
            _fail(file_path, prefix, "must specify senders or sender_prefixes")

        _require_str_list(rule["kinds"], file_path, f"{prefix}.kinds")
        if "correlation_ids" in rule:
            _require_str_list(rule["correlation_ids"], file_path, f"{prefix}.correlation_ids")
        if "correlation_id_prefixes" in rule:
            _require_str_list(rule["correlation_id_prefixes"], file_path, f"{prefix}.correlation_id_prefixes")

        body_format = _require_str(rule["body_format"], file_path, f"{prefix}.body_format")
        if body_format not in _SEAT_WAIT_BODY_FORMATS:
            _fail(file_path, f"{prefix}.body_format", f"unknown body_format {body_format!r}")
        if body_format == "json":
            for text_key in ("body_prefix", "body_first_line_any_contains", "body_exclude_substrings"):
                if text_key in rule:
                    _fail(file_path, f"{prefix}.{text_key}", "not allowed when body_format is 'json'")
            if "json_exact_keys" not in rule:
                _fail(file_path, f"{prefix}.json_exact_keys", "required when body_format is 'json'")
            exact_keys = set(_require_str_list(rule["json_exact_keys"], file_path, f"{prefix}.json_exact_keys"))
            if "json_string_fields" in rule:
                for field_name in _require_str_list(
                    rule["json_string_fields"], file_path, f"{prefix}.json_string_fields", allow_empty_list=True,
                ):
                    if field_name not in exact_keys:
                        _fail(file_path, f"{prefix}.json_string_fields", f"field {field_name!r} not in json_exact_keys")
            if "json_string_or_list_fields" in rule:
                for field_name in _require_str_list(
                    rule["json_string_or_list_fields"],
                    file_path,
                    f"{prefix}.json_string_or_list_fields",
                    allow_empty_list=True,
                ):
                    if field_name not in exact_keys:
                        _fail(
                            file_path,
                            f"{prefix}.json_string_or_list_fields",
                            f"field {field_name!r} not in json_exact_keys",
                        )
            if "json_equals" in rule:
                equals = _require_dict(rule["json_equals"], file_path, f"{prefix}.json_equals")
                for eq_key, eq_val in equals.items():
                    key_str = _require_str(eq_key, file_path, f"{prefix}.json_equals")
                    if key_str not in exact_keys:
                        _fail(file_path, f"{prefix}.json_equals.{key_str}", "key not in json_exact_keys")
                    _require_str(eq_val, file_path, f"{prefix}.json_equals.{key_str}", allow_empty=True)
            if "json_empty_fields" in rule:
                for field_name in _require_str_list(
                    rule["json_empty_fields"], file_path, f"{prefix}.json_empty_fields",
                ):
                    if field_name not in exact_keys:
                        _fail(file_path, f"{prefix}.json_empty_fields", f"field {field_name!r} not in json_exact_keys")
        else:
            for json_key in (
                "json_exact_keys",
                "json_string_fields",
                "json_string_or_list_fields",
                "json_equals",
                "json_empty_fields",
            ):
                if json_key in rule:
                    _fail(file_path, f"{prefix}.{json_key}", "not allowed when body_format is 'text'")
            if "body_prefix" in rule:
                _require_str(rule["body_prefix"], file_path, f"{prefix}.body_prefix")
            if "body_first_line_any_contains" in rule:
                _require_str_list(
                    rule["body_first_line_any_contains"], file_path, f"{prefix}.body_first_line_any_contains",
                )
            if "body_exclude_substrings" in rule:
                _require_str_list(
                    rule["body_exclude_substrings"], file_path, f"{prefix}.body_exclude_substrings",
                )

        if "journal_project" in rule:
            _require_str(rule["journal_project"], file_path, f"{prefix}.journal_project")
        if "journal_type" in rule:
            rule_jtype = _require_str(rule["journal_type"], file_path, f"{prefix}.journal_type")
            if rule_jtype not in _SEAT_WAIT_JOURNAL_TYPES:
                _fail(file_path, f"{prefix}.journal_type", f"unknown journal type {rule_jtype!r}")


def _validate_fleet_communications(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"version", "message_plane", "endpoints"}),
        allowed=frozenset({"version", "message_plane", "formal_review_eligibility_source", "endpoints", "seat_wait",
                           "t3_worker_feed", "worker_silence_s"}),
    )
    _require_int(root["version"], file_path, "version", min_val=1)
    plane = _require_dict(root["message_plane"], file_path, "message_plane")
    mode = str(plane.get("default_mode")).strip().lower()
    if mode not in {"0", "false", "off", "disabled", "shadow", "dual_write", "dual-write", "dualwrite", "authority"}:
        _fail(file_path, "message_plane.default_mode", "unknown message plane mode")
    _require_list(root["endpoints"], file_path, "endpoints")
    from lu_machinery.fleet_comms.endpoints import parse_endpoint_registry

    try:
        parse_endpoint_registry(root)
    except (ValueError, KeyError, TypeError) as exc:
        _fail(file_path, "endpoints", str(exc))
    if "seat_wait" in root:
        _validate_seat_wait(root["seat_wait"], file_path)
    if "worker_silence_s" in root:
        _require_int(root["worker_silence_s"], file_path, "worker_silence_s", min_val=60, max_val=86400)  # not-a-parameter: validation range
    if "t3_worker_feed" in root:
        feed = _require_dict(root["t3_worker_feed"], file_path, "t3_worker_feed")
        keys = frozenset({"recent_hours", "max_failed", "max_done"})
        _check_keys(feed, file_path, "t3_worker_feed", required=keys, allowed=keys)
        _require_number(feed["recent_hours"], file_path, "t3_worker_feed.recent_hours", exclusive_min=0)
        for key in ("max_failed", "max_done"):
            _require_int(feed[key], file_path, f"t3_worker_feed.{key}", min_val=0)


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
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({"pins"}),
        allowed=frozenset({"pins", "cli_health_schedule"}),
    )
    if "cli_health_schedule" in root:
        sched = _require_dict(root["cli_health_schedule"], file_path, "cli_health_schedule")
        _check_keys(
            sched,
            file_path,
            "cli_health_schedule",
            required=frozenset({"interval_s", "margin_s"}),
            allowed=frozenset({"interval_s", "margin_s"}),
        )
        _require_int(sched.get("interval_s"), file_path, "cli_health_schedule.interval_s", min_val=1)
        _require_int(sched.get("margin_s"), file_path, "cli_health_schedule.margin_s", min_val=0)
    pins = _require_list(root["pins"], file_path, "pins")
    if not pins:
        _fail(file_path, "pins", "empty pin list")
    for idx, item in enumerate(pins):
        row = _require_dict(item, file_path, f"pins[{idx}]")
        _require_str(row.get("name"), file_path, f"pins[{idx}].name")
        if "pinned" in row:
            _require_str(row["pinned"], file_path, f"pins[{idx}].pinned")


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
    from lu_machinery.fleet.ignored_task_output import parse_succession_streams

    try:
        parse_succession_streams(root)
    except ValueError as exc:
        _fail(file_path, "streams", str(exc))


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
    from lu_machinery.orchestration.launcher_aliases import AliasRowError, parse_launcher_bindings

    try:
        parse_launcher_bindings(data)
    except AliasRowError as exc:
        _fail(file_path, f"line:{exc.line}", str(exc))



_RESERVE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}:(?:read-only|orchestrator|workspace-write|danger)$")
_WORKER_MEM_CAP_MODES = frozenset({"read-only", "workspace-write", "danger", "orchestrator"})
_ADMISSION_KEYS = frozenset({
    "queue_starts",
    "max_live_write_workers",
    "write_scaler",
    "max_live_orchestrators",
    "max_children_per_turn",
    "max_review_children_per_turn",
    "max_live_write_workers_per_meter",
    "max_live_write_workers_per_meter_unknown",
    "min_meter_launch_interval_s",
    "min_mem_available_gib",
    "max_load_per_cpu",
    "worker_mem_reserve_gib",
    "worker_mem_reserve_matrix_gib",
    "worker_mem_cap_gib",
    "worker_tasks_max",
    "worker_oom_kill_limit",
    "class_peaks",
    "memory_psi",
    "decay",
    "test_slot_mem_gib",
    "pool_burst_margin_gib",
    "write_admission_headroom_gib",
    "max_test_slot_queue",
    "disk",
    "release_hold_s",
    "release_wait_s",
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
    # A v1 replacement or last-good file from before the trial inherits packaged shadow settings.
    _check_keys(adm, file_path, "admission", required=_ADMISSION_KEYS, allowed=_ADMISSION_KEYS | {"server_full"})
    if "server_full" in adm:
        trial = _require_dict(adm["server_full"], file_path, "admission.server_full")
        keys = frozenset({"enforce", "load_per_cpu", "cpu_avg10", "cpu_avg60", "io_full_avg60"})
        _check_keys(trial, file_path, "admission.server_full", required=keys, allowed=keys)
        if type(trial["enforce"]) is not bool:
            _fail(file_path, "admission.server_full.enforce", "must be true or false")
        for key in keys - {"enforce"}:
            _require_number(trial[key], file_path, f"admission.server_full.{key}", min_val=0,
                            max_val=None if key == "load_per_cpu" else 100)  # not-a-parameter: PSI percentages
    if not isinstance(adm["queue_starts"], bool):
        _fail(file_path, "admission.queue_starts", "must be true or false")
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
        adm["max_review_children_per_turn"],
        file_path,
        "admission.max_review_children_per_turn",
        min_val=1,
        max_val=6,
    )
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
    # Below this a harness cannot start: a provider and its supervisor alone hold up to about 100 tasks.
    _require_int(adm["worker_tasks_max"], file_path, "admission.worker_tasks_max", min_val=256)  # not-a-parameter: validation floor
    _require_int(adm["worker_oom_kill_limit"], file_path, "admission.worker_oom_kill_limit", min_val=1)
    worker_caps = _require_dict(adm["worker_mem_cap_gib"], file_path, "admission.worker_mem_cap_gib")
    _check_keys(
        worker_caps,
        file_path,
        "admission.worker_mem_cap_gib",
        required=_WORKER_MEM_CAP_MODES,
        allowed=_WORKER_MEM_CAP_MODES,
    )
    for mode_name in sorted(_WORKER_MEM_CAP_MODES):
        _require_number(
            worker_caps[mode_name],
            file_path,
            f"admission.worker_mem_cap_gib.{mode_name}",
            exclusive_min=0.0,
            max_val=1024.0,
        )
    class_peaks = _require_dict(adm["class_peaks"], file_path, "admission.class_peaks")
    _check_keys(
        class_peaks,
        file_path,
        "admission.class_peaks",
        required=frozenset({"worker_class_peak_percentile", "test_slot_peak_percentile", "window_days", "min_samples"}),
        allowed=frozenset({"worker_class_peak_percentile", "test_slot_peak_percentile", "window_days", "min_samples"}),
    )
    _require_number(
        class_peaks["worker_class_peak_percentile"],
        file_path,
        "admission.class_peaks.worker_class_peak_percentile",
        exclusive_min=0.0,
        max_val=100.0,
    )
    _require_number(
        class_peaks["test_slot_peak_percentile"],
        file_path,
        "admission.class_peaks.test_slot_peak_percentile",
        exclusive_min=0.0,
        max_val=100.0,
    )
    _require_int(class_peaks["window_days"], file_path, "admission.class_peaks.window_days", min_val=1)
    _require_int(class_peaks["min_samples"], file_path, "admission.class_peaks.min_samples", min_val=1)
    memory_psi = _require_dict(adm["memory_psi"], file_path, "admission.memory_psi")
    _check_keys(
        memory_psi,
        file_path,
        "admission.memory_psi",
        required=frozenset({"max_avg10", "max_avg60", "max_sample_age_s"}),
        allowed=frozenset({"max_avg10", "max_avg60", "max_sample_age_s"}),
    )
    _require_number(
        memory_psi["max_avg10"],
        file_path,
        "admission.memory_psi.max_avg10",
        min_val=0.0,
        max_val=100.0,
    )
    _require_number(
        memory_psi["max_avg60"],
        file_path,
        "admission.memory_psi.max_avg60",
        min_val=0.0,
        max_val=100.0,
    )
    _require_number(
        memory_psi["max_sample_age_s"],
        file_path,
        "admission.memory_psi.max_sample_age_s",
        exclusive_min=0.0,
        max_val=60.0,
    )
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
    _require_number(adm["pool_burst_margin_gib"], file_path, "admission.pool_burst_margin_gib", min_val=0.0)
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
    _require_number(adm["release_wait_s"], file_path, "admission.release_wait_s", min_val=0.0)
    disk_alert = _require_dict(adm["disk_alert"], file_path, "admission.disk_alert")
    _check_keys(
        disk_alert,
        file_path,
        "admission.disk_alert",
        required=frozenset({"interval_s", "retry_s"}),
        allowed=frozenset({"interval_s", "retry_s"}),
    )
    _require_number(disk_alert["interval_s"], file_path, "admission.disk_alert.interval_s", exclusive_min=0.0)
    _require_number(disk_alert["retry_s"], file_path, "admission.disk_alert.retry_s", exclusive_min=0.0)


def _account_aliases(row: dict[str, Any], home: str, bound: list[str], path: Path, key: str) -> dict[str, Any]:
    labels = {home, *bound}
    if len(labels) != len(bound) + 1 or any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name) for name in bound):
        _fail(path, f"{key}.bound_accounts", "expected distinct account labels excluding the host home")
    aliases = _require_dict(row.get("aliases", {}), path, f"{key}.aliases")
    for alias, target in aliases.items():
        if (not isinstance(alias, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", alias)
                or alias in labels or not isinstance(target, str) or target not in labels):
            _fail(path, f"{key}.aliases", "expected distinct aliases pointing to canonical labels")
    return aliases


def _validate_agent_defaults(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    _check_keys(
        root,
        file_path,
        "",
        required=frozenset({
            "schema_version",
            "accounts",
            "agents",
            "opencode",
            "ukrainian_seats",
            "ai_llm",
            "bridge",
            "codex_home",
            "agent_aliases",
        }),
        allowed=frozenset({
            "schema_version",
            "accounts",
            "agents",
            "opencode",
            "ukrainian_seats",
            "ai_llm",
            "bridge",
            "codex_home",
            "agent_aliases",
            "efforts",
            "acpx",
        }),
    )
    _require_int(root["schema_version"], file_path, "schema_version", min_val=1, max_val=1)

    accounts = _require_dict(root["accounts"], file_path, "accounts")
    _check_keys(
        accounts,
        file_path,
        "accounts",
        required=frozenset({"claude", "codex", "agy"}),
        allowed=frozenset({"claude", "codex", "agy"}),
    )

    claude_acc = _require_dict(accounts["claude"], file_path, "accounts.claude")
    _check_keys(
        claude_acc,
        file_path,
        "accounts.claude",
        required=frozenset({"default", "subscription_labels", "api_key_labels"}),
        allowed=frozenset({"default", "subscription_labels", "api_key_labels"}),
    )
    claude_subs = [
        _require_str(v, file_path, f"accounts.claude.subscription_labels[{i}]")
        for i, v in enumerate(_require_list(claude_acc["subscription_labels"], file_path, "accounts.claude.subscription_labels"))
    ]
    if "a" not in claude_subs:
        _fail(file_path, "accounts.claude.subscription_labels", "must include the host home")
    claude_api_keys = [
        _require_str(v, file_path, f"accounts.claude.api_key_labels[{i}]")
        for i, v in enumerate(_require_list(claude_acc["api_key_labels"], file_path, "accounts.claude.api_key_labels"))
    ]
    if set(claude_subs) & set(claude_api_keys):
        _fail(file_path, "accounts.claude.subscription_labels", "subscriptions must be disjoint from API keys")
    claude_default = _require_str(claude_acc["default"], file_path, "accounts.claude.default")
    if claude_default not in claude_subs:
        _fail(
            file_path,
            "accounts.claude.default",
            f"must be a subscription label in {claude_subs} (API-key labels are never a default), got {claude_default!r}",
        )

    codex_acc = _require_dict(accounts["codex"], file_path, "accounts.codex")
    _check_keys(
        codex_acc,
        file_path,
        "accounts.codex",
        required=frozenset({"default", "bound_accounts", "subscription_accounts", "aliases"}),
        allowed=frozenset({"default", "bound_accounts", "subscription_accounts", "aliases"}),
    )
    codex_bound = [
        _require_str(v, file_path, f"accounts.codex.bound_accounts[{i}]")
        for i, v in enumerate(_require_list(codex_acc["bound_accounts"], file_path, "accounts.codex.bound_accounts"))
    ]
    codex_all = {"sub", *codex_bound}
    codex_subs = [
        _require_str(v, file_path, f"accounts.codex.subscription_accounts[{i}]")
        for i, v in enumerate(_require_list(codex_acc["subscription_accounts"], file_path, "accounts.codex.subscription_accounts"))
    ]
    if not codex_subs or not set(codex_subs) <= codex_all or len(set(codex_subs)) != len(codex_subs):
        _fail(file_path, "accounts.codex.subscription_accounts", "expected distinct configured routes")
    codex_aliases = _account_aliases(codex_acc, "sub", codex_bound, file_path, "accounts.codex")
    codex_default = _require_str(codex_acc["default"], file_path, "accounts.codex.default")
    canonical_codex_default = codex_aliases.get(codex_default, codex_default)
    if canonical_codex_default not in codex_subs:
        _fail(
            file_path,
            "accounts.codex.default",
            f"must be a subscription label in {codex_subs} (API-key routes are never a default), got {codex_default!r}",
        )

    agy_acc = _require_dict(accounts["agy"], file_path, "accounts.agy")
    _check_keys(
        agy_acc,
        file_path,
        "accounts.agy",
        required=frozenset({"default", "bound_accounts"}),
        allowed=frozenset({"default", "bound_accounts", "aliases"}),
    )
    agy_bound = [
        _require_str(v, file_path, f"accounts.agy.bound_accounts[{i}]")
        for i, v in enumerate(_require_list(agy_acc["bound_accounts"], file_path, "accounts.agy.bound_accounts"))
    ]
    agy_aliases = _account_aliases(agy_acc, "a", agy_bound, file_path, "accounts.agy")
    agy_all = {"a", *agy_bound}
    agy_default = _require_str(agy_acc["default"], file_path, "accounts.agy.default")
    if agy_aliases.get(agy_default, agy_default) not in agy_all:
        _fail(file_path, "accounts.agy.default", f"must be one of {sorted(agy_all)}, got {agy_default!r}")

    from lu_machinery.review.model_catalog import fast_variant_refusal

    agents = _require_dict(root["agents"], file_path, "agents")
    required_agents = {"claude", "codex", "gemini", "grok", "deepseek", "cursor", "agy", "opencode"}
    missing_agents = sorted(required_agents - set(agents))
    if missing_agents:
        _fail(file_path, "agents", f"missing required agent entries: {missing_agents}")
    active_catalog_models = _active_packaged_catalog_models()
    valid_efforts = set(_require_str_list(root.get("efforts"), file_path, "efforts"))
    shadows = _require_dict(root.get("acpx"), file_path, "acpx")
    for seat, raw_entry in shadows.items():
        prefix = f"acpx.{seat}"
        if seat in agents or not seat.startswith("acpx-") or not seat.endswith("-shadow"):
            _fail(file_path, prefix, "expected a direct-only ACP seat")
        row = _require_dict(raw_entry, file_path, prefix)
        _check_keys(
            row, file_path, prefix,
            required=frozenset({"default_model"}),
            allowed=frozenset({"default_model", "adapter_default_model", "argv_model", "fixed_effort"}),
        )
        if "adapter_default_model" in row:
            _require_str(row["adapter_default_model"], file_path, f"{prefix}.adapter_default_model")
            if row["default_model"] is not None:
                _fail(file_path, f"{prefix}.default_model", "an adapter-only pin requires a null registry model")
        else:
            _require_str(row["default_model"], file_path, f"{prefix}.default_model")
        if "argv_model" in row:
            _require_str(row["argv_model"], file_path, f"{prefix}.argv_model")
        if "fixed_effort" in row and _require_str(row["fixed_effort"], file_path, f"{prefix}.fixed_effort") not in valid_efforts:
            _fail(file_path, f"{prefix}.fixed_effort", f"must be one of {sorted(valid_efforts)}")
    for agent_name, raw_entry in agents.items():
        prefix = f"agents.{agent_name}"
        row = _require_dict(raw_entry, file_path, prefix)
        req_fields = {"default_model"}
        if agent_name == "codex":
            req_fields.add("probe_effort")
        if agent_name == "grok":
            req_fields.update(("allowed_models", "supported_efforts"))
        if agent_name in {"deepseek", "glm"}:
            req_fields.add("wire_models")
        _check_keys(
            row, file_path, prefix,
            required=frozenset(req_fields),
            allowed=frozenset(req_fields | {"default_effort", "allowed_models", "wire_models", "adapter_default_model"}),
        )
        _require_str(row["default_model"], file_path, f"{prefix}.default_model")
        for field in ("default_model", "adapter_default_model", "allowed_models"):
            # No default may lead to a fast variant (#3980). The catalog checks its own spellings.
            if refusal := next(filter(None, (fast_variant_refusal(agent_name, name) for name in (
                    row[field] if isinstance(row.get(field), list) else [row.get(field)]))), None):
                _fail(file_path, f"{prefix}.{field}", refusal)
        supported = valid_efforts
        if "supported_efforts" in row:
            supported = set(_require_str_list(row["supported_efforts"], file_path, f"{prefix}.supported_efforts"))
            if not supported <= valid_efforts:
                _fail(file_path, f"{prefix}.supported_efforts", "contains an unknown effort")
        for field in ("default_effort", "probe_effort"):
            if field in row and _require_str(row[field], file_path, f"{prefix}.{field}") not in supported:
                _fail(file_path, f"{prefix}.{field}", f"must be one of {sorted(supported)}")
        if "allowed_models" in row:
            allowed = _require_list(row["allowed_models"], file_path, f"{prefix}.allowed_models")
            if not allowed:
                _fail(file_path, f"{prefix}.allowed_models", "must be a non-empty list of model IDs")
            for idx, m in enumerate(allowed):
                mid = _require_str(m, file_path, f"{prefix}.allowed_models[{idx}]")
                if active_catalog_models is not None:
                    cat_row = active_catalog_models.get(mid)
                    if cat_row is None or (agent_name == "grok" and cat_row.get("family") != "xai"):
                        _fail(
                            file_path,
                            f"{prefix}.allowed_models[{idx}]",
                            f"model {mid!r} is not an active eligible {agent_name} model in model_catalog.yaml",
                        )
        if "wire_models" in row:
            wires = _require_dict(row["wire_models"], file_path, f"{prefix}.wire_models")
            if not wires:
                _fail(file_path, f"{prefix}.wire_models", "must be a non-empty mapping")
            for k, v in wires.items():
                _require_str(v, file_path, f"{prefix}.wire_models.{k}")
        if "adapter_default_model" in row:
            _require_str(row["adapter_default_model"], file_path, f"{prefix}.adapter_default_model")

    for provider in ("glm", "deepseek"):
        seat = f"acpx-{provider}-shadow"
        if seat in shadows and provider in agents and shadows[seat]["default_model"] not in agents[provider]["wire_models"]:
            _fail(file_path, f"acpx.{seat}.default_model", f"missing route in agents.{provider}.wire_models")

    opencode = _require_dict(root["opencode"], file_path, "opencode")
    _check_keys(
        opencode,
        file_path,
        "opencode",
        required=frozenset({"default_endpoint", "models", "openrouter_providers", "openrouter_variant", "savant_default_effort", "effort_variants"}),
        allowed=frozenset({"default_endpoint", "models", "openrouter_providers", "openrouter_variant", "savant_default_effort", "effort_variants"}),
    )
    variants = _require_dict(opencode["effort_variants"], file_path, "opencode.effort_variants")
    if set(variants) != valid_efforts:
        _fail(file_path, "opencode.effort_variants", "must map each configured effort")
    for effort, variant in variants.items():
        _require_str(variant, file_path, f"opencode.effort_variants.{effort}")
    oc_models = _require_dict(opencode["models"], file_path, "opencode.models")
    if not oc_models:
        _fail(file_path, "opencode.models", "must define at least one endpoint model")
    for ep, model in oc_models.items():
        _require_str(model, file_path, f"opencode.models.{ep}")
    default_ep = _require_str(opencode["default_endpoint"], file_path, "opencode.default_endpoint")
    if default_ep not in oc_models:
        _fail(file_path, "opencode.default_endpoint", f"must reference an endpoint in opencode.models, got {default_ep!r}")
    or_providers = _require_list(opencode["openrouter_providers"], file_path, "opencode.openrouter_providers")
    if not or_providers:
        _fail(file_path, "opencode.openrouter_providers", "must be a non-empty list")
    for idx, prov in enumerate(or_providers):
        prov_str = _require_str(prov, file_path, f"opencode.openrouter_providers[{idx}]")
        if not prov_str.endswith("/us") or len(prov_str) <= 3:
            _fail(
                file_path,
                f"opencode.openrouter_providers[{idx}]",
                f"OpenRouter provider must be on the US egress allow-list ('<provider>/us'), got {prov_str!r}",
            )
    _require_str(opencode["openrouter_variant"], file_path, "opencode.openrouter_variant")
    _require_str(opencode["savant_default_effort"], file_path, "opencode.savant_default_effort")

    uk_seats = _require_dict(root["ukrainian_seats"], file_path, "ukrainian_seats")
    _check_keys(
        uk_seats,
        file_path,
        "ukrainian_seats",
        required=frozenset({"anthropic_model"}),
        allowed=frozenset({"anthropic_model"}),
    )
    uk_anth = _require_str(uk_seats["anthropic_model"], file_path, "ukrainian_seats.anthropic_model")
    if active_catalog_models is not None:
        uk_row = active_catalog_models.get(uk_anth)
        uk_roles = uk_row.get("roles") if isinstance(uk_row, dict) else None
        if (
            uk_row is None
            or uk_row.get("family") != "anthropic"
            or not isinstance(uk_roles, list)
            or "ukrainian_review" not in uk_roles
        ):
            _fail(
                file_path,
                "ukrainian_seats.anthropic_model",
                f"model {uk_anth!r} must be an active anthropic model with role 'ukrainian_review' in model_catalog.yaml",
            )

    ai_llm = _require_dict(root["ai_llm"], file_path, "ai_llm")
    _check_keys(
        ai_llm,
        file_path,
        "ai_llm",
        required=frozenset({"claude_model_ladder", "claude_effort", "agy_gemini_model"}),
        allowed=frozenset({"claude_model_ladder", "claude_effort", "agy_gemini_model"}),
    )
    ladder = _require_list(ai_llm["claude_model_ladder"], file_path, "ai_llm.claude_model_ladder")
    if not ladder:
        _fail(file_path, "ai_llm.claude_model_ladder", "must be a non-empty list of model IDs")
    for idx, m in enumerate(ladder):
        _require_str(m, file_path, f"ai_llm.claude_model_ladder[{idx}]")
    _require_str(ai_llm["agy_gemini_model"], file_path, "ai_llm.agy_gemini_model")

    def require_effort(value: Any, key: str) -> None:
        if _require_str(value, file_path, key) not in valid_efforts:
            _fail(file_path, key, f"must be one of {sorted(valid_efforts)}")

    require_effort(ai_llm["claude_effort"], "ai_llm.claude_effort")

    bridge = _require_dict(root["bridge"], file_path, "bridge")
    bridge_keys = frozenset({"deep_review_effort", "glm_advisory_effort"})
    _check_keys(bridge, file_path, "bridge", required=bridge_keys, allowed=bridge_keys)
    for key in sorted(bridge_keys):
        require_effort(bridge[key], f"bridge.{key}")

    codex_home = _require_dict(root["codex_home"], file_path, "codex_home")
    home_keys = frozenset({"config", "profiles"})
    _check_keys(codex_home, file_path, "codex_home", required=home_keys, allowed=home_keys)
    home_config = _require_dict(codex_home["config"], file_path, "codex_home.config")
    config_keys = frozenset({"model", "model_reasoning_effort", "agents"})
    _check_keys(home_config, file_path, "codex_home.config", required=config_keys, allowed=config_keys)
    subagents = _require_dict(home_config["agents"], file_path, "codex_home.config.agents")
    subagent_keys = frozenset({"default_subagent_model", "default_subagent_reasoning_effort"})
    _check_keys(subagents, file_path, "codex_home.config.agents", required=subagent_keys, allowed=subagent_keys)
    _require_str(home_config["model"], file_path, "codex_home.config.model")
    require_effort(home_config["model_reasoning_effort"], "codex_home.config.model_reasoning_effort")
    _require_str(subagents["default_subagent_model"], file_path, "codex_home.config.agents.default_subagent_model")
    require_effort(
        subagents["default_subagent_reasoning_effort"], "codex_home.config.agents.default_subagent_reasoning_effort"
    )
    profiles = _require_dict(codex_home["profiles"], file_path, "codex_home.profiles")
    if not profiles:
        _fail(file_path, "codex_home.profiles", "must define at least one profile role")
    profile_keys = frozenset({"model", "effort", "sandbox"})
    for name, raw_profile in profiles.items():
        prefix = f"codex_home.profiles.{name}"
        profile = _require_dict(raw_profile, file_path, prefix)
        _check_keys(profile, file_path, prefix, required=profile_keys, allowed=profile_keys)
        _require_str(profile["model"], file_path, f"{prefix}.model")
        require_effort(profile["effort"], f"{prefix}.effort")
        if profile["sandbox"] not in ("read-only", "workspace-write"):
            _fail(file_path, f"{prefix}.sandbox", "must be 'read-only' or 'workspace-write'")

    aliases = _require_dict(root["agent_aliases"], file_path, "agent_aliases")
    # Provider command names are reserved even when a provider is disabled.
    canonical_providers = {"codex", "claude", "cursor", "grok", "agy", "muse", "opencode"}  # not-a-parameter: reserved CLI identities
    for alias, target in aliases.items():
        if alias in canonical_providers:
            _fail(
                file_path,
                f"agent_aliases.{alias}",
                f"alias must not shadow canonical provider name {alias!r}",
            )
        _require_str(target, file_path, f"agent_aliases.{alias}")


def packaged_catalog_models() -> dict[str, dict[str, Any]] | None:
    """Return the model rows of the packaged ``model_catalog.yaml``, which no override changes."""
    import yaml

    from lu_machinery.config_layer.loader import packaged_config_path

    cat_path = packaged_config_path("model_catalog.yaml")
    if not cat_path.is_file():
        return None
    text = cat_path.read_text(encoding="utf-8")
    raw = yaml.load(text, Loader=yaml.CSafeLoader) if getattr(yaml, "CSafeLoader", None) is not None else yaml.safe_load(text)
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), dict):
        return None
    return {str(model_id): entry for model_id, entry in raw["models"].items() if isinstance(entry, dict)}


def _active_packaged_catalog_models() -> dict[str, dict[str, Any]] | None:
    """Return the active rows of the packaged catalog."""
    models = packaged_catalog_models()
    if models is None:
        return None
    return {model_id: entry for model_id, entry in models.items() if entry.get("lifecycle") == "active"}


def _validate_tool_readiness(data: Any, file_path: Path) -> None:
    from lu_machinery.ops.tool_readiness import ReadinessError, parse_config

    try:
        parse_config(data)
    except ReadinessError as exc:
        _fail(file_path, str(exc), "invalid tool readiness configuration")


def _validate_job_routing(data: Any, file_path: Path) -> None:
    table = _require_dict(data, file_path, "<root>")
    if table.get("schema_version") != "job-routing.v1":
        _fail(file_path, "schema_version", "expected job-routing.v1")
    routes = _require_dict(table.get("routes"), file_path, "routes")
    for model, route in routes.items():
        agent = _require_dict(route, file_path, f"routes.{model}").get("agent")
        _require_str(agent, file_path, f"routes.{model}.agent")
        efforts = route.get("efforts", {})
        for kind, effort in _require_dict(efforts, file_path, f"routes.{model}.efforts").items():
            _require_str(effort, file_path, f"routes.{model}.efforts.{kind}")
            if kind not in _require_dict(table.get("jobs"), file_path, "jobs"):
                _fail(file_path, f"routes.{model}.efforts.{kind}", "expected a job kind of this table")
    _require_str_list(table.get("never"), file_path, "never")
    credit = _require_dict(table.get("credit_preference"), file_path, "credit_preference")
    _require_str_list(credit.get("models"), file_path, "credit_preference.models")
    _require_str(credit.get("pool"), file_path, "credit_preference.pool")
    for index, value in enumerate(_require_list(table.get("pool_limits"), file_path, "pool_limits")):
        key = f"pool_limits[{index}]"
        limit = _require_dict(value, file_path, key)
        _require_str(limit.get("model"), file_path, f"{key}.model")
        _require_str_list(limit.get("only"), file_path, f"{key}.only")
    jobs = _require_dict(table.get("jobs"), file_path, "jobs")
    for kind, value in jobs.items():
        key = f"jobs.{kind}"
        job = _require_dict(value, file_path, key)
        if kind == "code_review" and job == {"via": "reviewer_resolver"}:
            continue
        _require_str_list(job.get("modes"), file_path, f"{key}.modes")
        tiers = _require_list(job.get("tiers"), file_path, f"{key}.tiers")
        if not tiers:
            _fail(file_path, f"{key}.tiers", "expected at least one tier")
        for index, tier in enumerate(tiers):
            models = _require_str_list(tier, file_path, f"{key}.tiers[{index}]")
            if not all(model in routes for model in models):
                _fail(file_path, f"{key}.tiers[{index}]", "each model needs a route")


def _require_iso_date(value: Any, file_path: Path, key: str) -> str:
    text = _require_str(value, file_path, key)
    if not _REVIEW_PARAM_DATE_RE.fullmatch(text):
        _fail(file_path, key, f"must be a YYYY-MM-DD date string, got {text!r}")
    try:
        _date.fromisoformat(text)
    except ValueError as exc:
        _fail(file_path, key, f"invalid calendar date {text!r}: {exc}")
    return text


def _validate_model_prices(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    root_keys = frozenset({
        "schema_version",
        "claude_multipliers",
        "credit_estimates",
        "cost_report",
        "models",
    })
    _check_keys(root, file_path, "", required=root_keys, allowed=root_keys)
    if root["schema_version"] != "model-prices.v1":
        _fail(file_path, "schema_version", "expected model-prices.v1")

    multipliers = _require_dict(root["claude_multipliers"], file_path, "claude_multipliers")
    mult_keys = frozenset({"speed", "geo"})
    _check_keys(multipliers, file_path, "claude_multipliers", required=mult_keys, allowed=mult_keys)
    for section, required_key in (("speed", "standard"), ("geo", "global")):
        prefix = f"claude_multipliers.{section}"
        table = _require_dict(multipliers[section], file_path, prefix)
        if required_key not in table:
            _fail(file_path, f"{prefix}.{required_key}", "missing required multiplier key")
        for label, factor in table.items():
            _require_str(label, file_path, prefix)
            _require_number(factor, file_path, f"{prefix}.{label}", exclusive_min=0)

    estimates = _require_dict(root["credit_estimates"], file_path, "credit_estimates")
    est_keys = frozenset({
        "reserve_usd",
        "codex_grant_date",
        "codex_alert_fraction",
        "gemini_alert_fraction",
        "codex_route",
        "opencode_credit_routes",
        "credit_pool_accounts",
    })
    _check_keys(estimates, file_path, "credit_estimates", required=est_keys, allowed=est_keys)
    reserves = _require_dict(estimates["reserve_usd"], file_path, "credit_estimates.reserve_usd")
    modes = frozenset({"read-only", "workspace-write"})
    _check_keys(reserves, file_path, "credit_estimates.reserve_usd", required=modes, allowed=modes)
    for mode, amount in reserves.items():
        _require_number(amount, file_path, f"credit_estimates.reserve_usd.{mode}", exclusive_min=0)
    _require_iso_date(estimates["codex_grant_date"], file_path, "credit_estimates.codex_grant_date")
    for frac_key in ("codex_alert_fraction", "gemini_alert_fraction"):
        val = _require_number(estimates[frac_key], file_path, f"credit_estimates.{frac_key}", exclusive_min=0)
        if val >= 1:
            _fail(file_path, f"credit_estimates.{frac_key}", f"must be < 1, got {val}")

    codex_route = _require_dict(estimates["codex_route"], file_path, "credit_estimates.codex_route")
    route_keys = frozenset({
        "agent",
        "account",
        "recorded_accounts",
        "shared_opencode_provider",
        "shared_openai_account",
    })
    _check_keys(codex_route, file_path, "credit_estimates.codex_route", required=route_keys, allowed=route_keys)
    for field in ("agent", "account", "shared_opencode_provider", "shared_openai_account"):
        _require_str(codex_route[field], file_path, f"credit_estimates.codex_route.{field}")
    _require_str_list(codex_route["recorded_accounts"], file_path, "credit_estimates.codex_route.recorded_accounts")

    oc_routes = _require_dict(
        estimates["opencode_credit_routes"], file_path, "credit_estimates.opencode_credit_routes",
    )
    if not oc_routes:
        _fail(file_path, "credit_estimates.opencode_credit_routes", "must define at least one route")
    oc_route_keys = frozenset({"agent", "account"})
    for provider_name, raw_route in oc_routes.items():
        prefix = f"credit_estimates.opencode_credit_routes.{provider_name}"
        row = _require_dict(raw_route, file_path, prefix)
        _check_keys(row, file_path, prefix, required=oc_route_keys, allowed=oc_route_keys)
        _require_str(row["agent"], file_path, f"{prefix}.agent")
        _require_str(row["account"], file_path, f"{prefix}.account")

    pool_accounts = _require_dict(
        estimates["credit_pool_accounts"], file_path, "credit_estimates.credit_pool_accounts",
    )
    if not pool_accounts:
        _fail(file_path, "credit_estimates.credit_pool_accounts", "must define at least one agent")
    for agent_name, raw_labels in pool_accounts.items():
        agent_prefix = f"credit_estimates.credit_pool_accounts.{agent_name}"
        labels = _require_dict(raw_labels, file_path, agent_prefix)
        if not labels:
            _fail(file_path, agent_prefix, "must define at least one dispatch label")
        for label_name, recorded in labels.items():
            _require_str_list(recorded, file_path, f"{agent_prefix}.{label_name}")

    report_cfg = _require_dict(root["cost_report"], file_path, "cost_report")
    report_keys = frozenset({"prompt_bloat_threshold_chars"})
    _check_keys(report_cfg, file_path, "cost_report", required=report_keys, allowed=report_keys)
    _require_int(
        report_cfg["prompt_bloat_threshold_chars"],
        file_path,
        "cost_report.prompt_bloat_threshold_chars",
        min_val=1,
    )

    models = _require_dict(root["models"], file_path, "models")
    if not models:
        _fail(file_path, "models", "must define at least one model price")
    reserved = frozenset({"default", "unknown"})
    req_model_keys = frozenset({"date", "source", "input", "output"})
    opt_rate_keys = ("cached_input", "cache_write", "cache_write_5m", "cache_write_1h")
    opt_flag_keys = ("tiered_context", "advised", "fast_mode")
    allowed_model_keys = req_model_keys | frozenset(opt_rate_keys) | frozenset(opt_flag_keys) | frozenset({
        "long_context",
        "aliases",
    })
    lc_required = frozenset({"threshold_input_tokens", "input", "cached_input", "output"})
    lc_allowed = lc_required | frozenset({"cache_write"})
    seen_names: dict[str, str] = {}
    for model_id in models:
        clean_id = _require_str(model_id, file_path, f"models.{model_id}")
        if clean_id in reserved:
            _fail(file_path, f"models.{model_id}", f"reserved name {clean_id!r} cannot be given a price")
        seen_names[clean_id] = clean_id
    for model_id, raw_entry in models.items():
        prefix = f"models.{model_id}"
        entry = _require_dict(raw_entry, file_path, prefix)
        _check_keys(entry, file_path, prefix, required=req_model_keys, allowed=allowed_model_keys)
        _require_iso_date(entry["date"], file_path, f"{prefix}.date")
        _require_str(entry["source"], file_path, f"{prefix}.source")
        _require_number(entry["input"], file_path, f"{prefix}.input", min_val=0)
        _require_number(entry["output"], file_path, f"{prefix}.output", min_val=0)
        for rate_key in opt_rate_keys:
            if rate_key in entry:
                _require_number(entry[rate_key], file_path, f"{prefix}.{rate_key}", min_val=0)
        for flag_key in opt_flag_keys:
            if flag_key in entry:
                _require_bool(entry[flag_key], file_path, f"{prefix}.{flag_key}")
        if "aliases" in entry:
            aliases = _require_str_list(entry["aliases"], file_path, f"{prefix}.aliases")
            for idx, alias in enumerate(aliases):
                if alias in reserved:
                    _fail(file_path, f"{prefix}.aliases[{idx}]", f"reserved name {alias!r} cannot be an alias")
                owner = seen_names.get(alias)
                if owner is not None:
                    _fail(file_path, f"{prefix}.aliases[{idx}]", f"alias {alias!r} already belongs to {owner!r}")
                seen_names[alias] = model_id
        if "long_context" in entry:
            lc_prefix = f"{prefix}.long_context"
            lc = _require_dict(entry["long_context"], file_path, lc_prefix)
            _check_keys(lc, file_path, lc_prefix, required=lc_required, allowed=lc_allowed)
            _require_int(lc["threshold_input_tokens"], file_path, f"{lc_prefix}.threshold_input_tokens", min_val=1)
            for rate_key in ("input", "cached_input", "output"):
                _require_number(lc[rate_key], file_path, f"{lc_prefix}.{rate_key}", min_val=0)
            if "cache_write" in lc:
                _require_number(lc["cache_write"], file_path, f"{lc_prefix}.cache_write", min_val=0)


def _validate_monitor_schedule(data: Any, file_path: Path) -> None:
    # Per section: its whole-number keys, then its other keys.
    fields = {
        "visibility": ((), ("stale_after_s", "future_skew_s")),
        "routing_budget": ((), ("stale_after_s",)),
        "milestones": (("pending_retry_after_s",), ("stale_after_s",)),
        "lesson_report": (("port", "max_bytes"), ("refresh_s", "stale_after_s", "timeout_s")),
        "issues": (
            ("max_open", "parallel_reads", "core_sends_per_hour", "search_sends_per_hour", "title_searches_per_run",
             "title_memo_max"),
            ("refresh_s", "stale_after_s", "timeout_s", "title_memo_s"),
        ),
        "meters": (("max_bytes", "history_hours"), ("refresh_s", "stale_after_s", "timeout_s")),
        "workers": ((), ("stale_after_s",)),
        "metrics": ((), ("interval_s", "stale_after_s", "timeout_s")),
        "host_load": ((), ("interval_s", "timeout_s")),
        "server_test_slots": ((), ("interval_s", "timeout_s")),
        "repo_leftovers": ((), ("timeout_s",)),
        "store": (("read_busy_timeout_ms", "write_busy_timeout_ms", "empty_retry_after_s"), ()),
        "collector": (
            ("concurrency", "malloc_arena_max", "core_sends_per_hour"),
            ("heartbeat_interval_s", "heartbeat_stale_after_s", "child_poll_s", "event_batch_timeout_s",
             "model_batch_timeout_s"),
        ),
    }
    root = _require_dict(data, file_path, "<root>")
    names = frozenset({"schema_version", "snapshots", *fields})
    _check_keys(root, file_path, "", required=names, allowed=names)
    if root["schema_version"] != "monitor-schedule.v1":
        _fail(file_path, "schema_version", "expected monitor-schedule.v1")
    for name, (integers, numbers) in fields.items():
        row = _require_dict(root[name], file_path, name)
        keys = frozenset({*integers, *numbers, *(("restart_backoff_s",) if name == "collector" else ())})
        _check_keys(row, file_path, name, required=keys, allowed=keys)
        for key in integers:
            _require_int(row[key], file_path, f"{name}.{key}", min_val=1)
        for key in numbers:
            _require_number(row[key], file_path, f"{name}.{key}", exclusive_min=0)
        interval = row.get("refresh_s", row.get("interval_s"))
        if interval is not None and "stale_after_s" in row and row["stale_after_s"] <= interval:
            _fail(file_path, f"{name}.stale_after_s", f"must be greater than the interval, {interval}")
    collector = root["collector"]
    if collector["heartbeat_stale_after_s"] <= collector["heartbeat_interval_s"]:
        _fail(file_path, "collector.heartbeat_stale_after_s", "must be greater than heartbeat_interval_s")
    backoff = _require_list(collector["restart_backoff_s"], file_path, "collector.restart_backoff_s")
    if not backoff:
        _fail(file_path, "collector.restart_backoff_s", "expected at least one delay")
    for index, value in enumerate(backoff):
        _require_number(value, file_path, f"collector.restart_backoff_s[{index}]", exclusive_min=0)
    shared = ("visibility", "routing_budget", "milestones")
    keys = frozenset({"interval_s", "stale_after_s", "timeout_s"})
    for name, value in _require_dict(root["snapshots"], file_path, "snapshots").items():
        prefix = f"snapshots.{name}"
        row = _require_dict(value, file_path, prefix)
        _check_keys(row, file_path, prefix, required=keys, allowed=keys)
        interval = _require_number(row["interval_s"], file_path, f"{prefix}.interval_s", exclusive_min=0)
        _require_number(row["timeout_s"], file_path, f"{prefix}.timeout_s", exclusive_min=0)
        stale = row["stale_after_s"]
        if isinstance(stale, str):
            if stale not in shared:
                _fail(file_path, f"{prefix}.stale_after_s", f"expected a number or one of {', '.join(shared)}")
            stale = root[stale]["stale_after_s"]
        if _require_number(stale, file_path, f"{prefix}.stale_after_s") <= interval:
            _fail(file_path, f"{prefix}.stale_after_s", f"must be greater than interval_s, {interval}")
    if root["lesson_report"]["port"] > 65535:  # not-a-parameter: the TCP port range
        _fail(file_path, "lesson_report.port", "expected a TCP port")


def _validate_provider_limits(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    names = frozenset({"schema_version", "refresh_s", "stale_after_s", "read_timeout_s", "notice", "accounts", "models"})
    _check_keys(root, file_path, "", required=names, allowed=names)
    if root["schema_version"] != "provider-limits.v1":
        _fail(file_path, "schema_version", "expected provider-limits.v1")
    refresh = _require_number(root["refresh_s"], file_path, "refresh_s", exclusive_min=0)
    if _require_number(root["stale_after_s"], file_path, "stale_after_s") <= refresh:
        _fail(file_path, "stale_after_s", f"must be greater than refresh_s, {refresh}")
    # The collector ends the whole job after 120 seconds; the last request and the notice need 34 of them.
    _require_number(root["read_timeout_s"], file_path, "read_timeout_s", exclusive_min=0, max_val=80)  # not-a-parameter: see above
    notice = _require_dict(root["notice"], file_path, "notice")
    keys = frozenset({"enabled", "recipient", "hours_before_end", "left_over_pct"})
    _check_keys(notice, file_path, "notice", required=keys, allowed=keys)
    _require_bool(notice["enabled"], file_path, "notice.enabled")
    _require_str(notice["recipient"], file_path, "notice.recipient")
    _require_number(notice["hours_before_end"], file_path, "notice.hours_before_end", exclusive_min=0)
    _require_number(notice["left_over_pct"], file_path, "notice.left_over_pct", min_val=0, max_val=100)  # not-a-parameter: a percentage
    for name, label in _require_dict(root["accounts"], file_path, "accounts").items():
        _require_str(label, file_path, f"accounts.{name}")
    owners: dict[str, int] = {}
    keys = frozenset({"model", "meter_name", "requests_per_day", "limit_read_on"})
    for index, value in enumerate(_require_list(root["models"], file_path, "models")):
        prefix = f"models[{index}]"
        row = _require_dict(value, file_path, prefix)
        _check_keys(row, file_path, prefix, required=keys, allowed=keys)
        for key in ("model", "meter_name"):
            # The names go into the filter of the provider's meter.
            if not re.fullmatch(r"[a-z0-9.-]+", _require_str(row[key], file_path, f"{prefix}.{key}")):
                _fail(file_path, f"{prefix}.{key}", "expected a model name")
            if owners.setdefault(row[key], index) != index:
                _fail(file_path, f"{prefix}.{key}", f"models[{owners[row[key]]}] has this name already")
        _require_int(row["requests_per_day"], file_path, f"{prefix}.requests_per_day", min_val=1)
        _require_iso_date(row["limit_read_on"], file_path, f"{prefix}.limit_read_on")
    if not root["accounts"]:
        _fail(file_path, "accounts", "expected at least one account")
    if not 1 <= len(owners) <= 100:  # not-a-parameter: the provider takes at most 100 names in one filter
        _fail(file_path, "models", "expected 1 to 100 different names")


def _validate_health_round(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    hours = ("min_hours_last_day", "min_hours_before")
    keys = frozenset({"schema_version", "card", "timeout_s", "max_lines", "catalog_notice_days", "default_owner", "readings", *hours})
    _check_keys(root, file_path, "", required=keys, allowed=keys | {"owner_sign_in_seats"})
    for server, seat in _require_dict(root.get("owner_sign_in_seats", {}), file_path, "owner_sign_in_seats").items():
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", server) or seat != "cto":
            _fail(file_path, "owner_sign_in_seats", "expected a placement server label mapped to cto")
    if root["schema_version"] != "health-round.v1":
        _fail(file_path, "schema_version", "expected health-round.v1")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+#[1-9][0-9]*", _require_str(root["card"], file_path, "card")):
        _fail(file_path, "card", "expected owner/repository#number")
    _require_number(root["timeout_s"], file_path, "timeout_s", exclusive_min=0)
    for count_key in ("max_lines", "catalog_notice_days"):
        _require_int(root[count_key], file_path, count_key, min_val=1)
    _require_str(root["default_owner"], file_path, "default_owner")
    for hour_key in hours:
        _require_int(root[hour_key], file_path, hour_key, min_val=1)
    if not _require_dict(root["readings"], file_path, "readings"):
        _fail(file_path, "readings", "expected at least one reading")
    for name, value in root["readings"].items():
        key = f"readings.{name}"
        fields = frozenset({"title", "query", "limit"})
        _check_keys(_require_dict(value, file_path, key), file_path, key, required=fields, allowed=fields)
        _require_str(value["title"], file_path, f"{key}.title")
        _require_str(value["query"], file_path, f"{key}.query")
        _require_number(value["limit"], file_path, f"{key}.limit", exclusive_min=1)


def _validate_path_grants(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "max_paths_per_task", "protected_words", "repositories"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    if root["schema_version"] != "path-grants.v1":
        _fail(file_path, "schema_version", "expected path-grants.v1")
    _require_int(root["max_paths_per_task"], file_path, "max_paths_per_task", min_val=1)
    _require_str_list(root["protected_words"], file_path, "protected_words")
    for repo, value in _require_dict(root["repositories"], file_path, "repositories").items():
        key = f"repositories.{repo}"
        repository = _require_dict(value, file_path, key)
        both = frozenset({"guard_list", "rules"})
        _check_keys(repository, file_path, key, required=both, allowed=both)
        _require_str(repository["guard_list"], file_path, f"{key}.guard_list")
        for name, entry in _require_dict(repository["rules"], file_path, f"{key}.rules").items():
            prefix = f"{key}.rules.{name}"
            rule = _require_dict(entry, file_path, prefix)
            place = next((name for name in ("files", "trees") if name in rule), "directories")
            kind = frozenset({place} if place == "files" else {place, "prefix", "suffix"})
            _check_keys(rule, file_path, prefix, required=kind, allowed=kind | {"approved"})
            if "approved" in rule:
                _require_bool(rule["approved"], file_path, f"{prefix}.approved")
            for path in _require_str_list(rule[place], file_path, prefix):
                if any(part in {"", ".", ".."} for part in path.split("/")) or any(char in path for char in "*?[\\"):
                    _fail(file_path, prefix, "expected literal repository-relative paths")
            if "suffix" in rule and rule["suffix"] not in {".md", ".py", ".test.ts", ".test.tsx"}:
                _fail(file_path, f"{prefix}.suffix", "expected .md, .py, .test.ts or .test.tsx")


def _validate_branch_sweep(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "salvage_after_days"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    if root["schema_version"] != "branch-sweep.v1":
        _fail(file_path, "schema_version", "expected branch-sweep.v1")
    _require_int(root["salvage_after_days"], file_path, "salvage_after_days", min_val=1)


def _validate_t3_seats(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({
        "lease_seconds", "renew_seconds", "proof_seconds", "read_seconds", "hook_seconds", "command_seconds", "json_depth",
        "seat_memory_mb", "stop_seconds", "quiet_seconds", "failed_seconds", "end_seconds",
    })
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    for name in keys:
        _require_int(root[name], file_path, name, min_val=1)
    if root["read_seconds"] * 2 >= root["proof_seconds"]:
        _fail(file_path, "read_seconds", "both T3 reads must fit in the proof window")
    if root["renew_seconds"] + root["proof_seconds"] >= root["lease_seconds"]:
        _fail(file_path, "renew_seconds", "renewal and proof must fit within the lease")
    if root["hook_seconds"] >= root["proof_seconds"]:
        _fail(file_path, "hook_seconds", "hook must time out within the proof window")
    if root["quiet_seconds"] <= root["lease_seconds"]:
        _fail(file_path, "quiet_seconds", "a quiet turn is reported only after more than one lease")
    if root["end_seconds"] <= 3 * root["stop_seconds"] + 7 * root["command_seconds"]:
        _fail(file_path, "end_seconds", "the way back needs time for one try with a hanging user manager")


def _validate_task_log_retention(data: Any, file_path: Path) -> None:
    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "compression", "task_storage"})
    _check_keys(root, file_path, "", required=keys, allowed=keys | {"retire_refusals", "refused_age_days"})
    if "retire_refusals" in root:
        _require_bool(root["retire_refusals"], file_path, "retire_refusals")
    if "refused_age_days" in root:
        _require_number(root["refused_age_days"], file_path, "refused_age_days", min_val=1)
    if root["schema_version"] != "task-log-retention.v1":
        _fail(file_path, "schema_version", "expected task-log-retention.v1")
    compression = _require_dict(root["compression"], file_path, "compression")
    comp_keys = frozenset({"min_age_days", "min_bytes"})
    _check_keys(compression, file_path, "compression", required=comp_keys, allowed=comp_keys | {"compress_tracker_logs"})
    if "compress_tracker_logs" in compression:
        _require_bool(compression["compress_tracker_logs"], file_path, "compression.compress_tracker_logs")
    _require_number(compression["min_age_days"], file_path, "compression.min_age_days", min_val=1)
    _require_int(compression["min_bytes"], file_path, "compression.min_bytes", min_val=0)
    task_storage = _require_dict(root["task_storage"], file_path, "task_storage")
    _check_keys(task_storage, file_path, "task_storage", required=frozenset({"limit_bytes"}), allowed=frozenset({"limit_bytes"}))
    _require_int(task_storage["limit_bytes"], file_path, "task_storage.limit_bytes", min_val=1)


def _validate_alert_owners(data: Any, file_path: Path) -> None:
    from lu_machinery.api.occupancy_sanitize import opaque_host_id

    root = _require_dict(data, file_path, "<root>")
    keys = frozenset({"schema_version", "owners", "subjects"})
    _check_keys(root, file_path, "", required=keys, allowed=keys)
    if root["schema_version"] != "alert-owners.v1":
        _fail(file_path, "schema_version", "expected alert-owners.v1")
    for alertname, owner in _require_dict(root["owners"], file_path, "owners").items():
        _require_str(alertname, file_path, f"owners.{alertname}")
        _require_str(owner, file_path, f"owners.{alertname}")
    subjects = _require_dict(root["subjects"], file_path, "subjects")
    kinds = frozenset({"host", "source", "unit", "category", "reason"})
    _check_keys(subjects, file_path, "subjects", required=kinds, allowed=kinds)
    for kind in sorted(kinds):
        for raw, display in _require_dict(subjects[kind], file_path, f"subjects.{kind}").items():
            _require_str(raw, file_path, f"subjects.{kind}.{raw}")
            value = _require_str(display, file_path, f"subjects.{kind}.{raw}")
            if kind == "host" and not opaque_host_id(value):
                _fail(file_path, f"subjects.host.{raw}", "expected a neutral opaque host id")


def _validate_no_admin_repositories(data: Any, file_path: Path) -> None:
    repos = _require_dict(data, file_path, "<root>")
    if not repos:
        _fail(file_path, "<root>", "expected at least one lesson repository")
    for key, slug in repos.items():
        if not re.fullmatch(r"[a-z0-9._-]+", key):
            _fail(file_path, key, "expected a lowercase fleet key")
        if not re.fullmatch(r"[a-z0-9._-]+/[a-z0-9._-]+", _require_str(slug, file_path, key)):
            _fail(file_path, key, "expected a lowercase owner/repository")


_BUILTIN_SCHEMAS: dict[str, ValidatorFn] = {
    "admission_limits.json": _validate_admission_limits,
    "advisory_watch.yaml": _validate_advisory_watch,
    "agent_budgets.yaml": _validate_agent_budgets,
    "agent_defaults.yaml": _validate_agent_defaults,
    "agent_fallback_substitutions.yaml": _validate_agent_fallback_substitutions,
    "agent_runtime_failover.yaml": _validate_agent_runtime_failover,
    "alert_owners.yaml": _validate_alert_owners,
    "area_assignments.yaml": _validate_area_assignments,
    "backup-allowlist.json": _validate_backup_allowlist,
    "branch_sweep.yaml": _validate_branch_sweep,
    "brief_clauses.yaml": _validate_brief_clauses,
    "checkout_lock.yaml": _validate_checkout_lock,
    "code_owners.yaml": _validate_code_owners,
    "context_profiles.yaml": _validate_context_profiles,
    "contract_canary_accounts.yaml": _validate_contract_canary_accounts,
    "coordinator_reporting.yaml": _validate_coordinator_reporting,
    "credit_lanes.yaml": _validate_credit_lanes,
    "driver_lanes.json": _validate_driver_lanes,
    "fleet_communications.yaml": _validate_fleet_communications,
    "fleet_repos.yaml": _validate_fleet_repos,
    "fleet_taxonomy.yaml": _validate_fleet_taxonomy,
    "health_round.yaml": _validate_health_round,
    "issue_streams.yaml": _validate_issue_streams,
    "job_routing.yaml": _validate_job_routing,
    "launcher_stream_aliases.tsv": _validate_launcher_stream_aliases,
    "model_catalog.yaml": _validate_model_catalog,
    "model_prices.yaml": _validate_model_prices,
    "monitor_schedule.yaml": _validate_monitor_schedule,
    "no_admin_repositories.json": _validate_no_admin_repositories,
    "npm-audit-ignore.yaml": _validate_audit_ignore,
    "path_grants.yaml": _validate_path_grants,
    "pip-audit-ignore.yaml": _validate_audit_ignore,
    "pool_pace.yaml": _validate_pool_pace,
    "provider_limits.yaml": _validate_provider_limits,
    "red-ci-known-failures.yaml": _validate_red_ci_known_failures,
    "reliability_checklist.yaml": _validate_reliability_checklist,
    "review_budget_policy.yaml": _validate_review_budget_policy,
    "review_parameters.yaml": _validate_review_parameters,
    "review_size_budget.yaml": _validate_review_size_budget,
    "review_tiers.yaml": _validate_review_tiers,
    "routing_defaults.yaml": _validate_routing_defaults,
    "stack_pins.yaml": _validate_stack_pins,
    "t3_seats.yaml": _validate_t3_seats,
    "task_log_retention.yaml": _validate_task_log_retention,
    "terminal_abandon_succession.yaml": _validate_terminal_abandon_succession,
    "tool_readiness.yaml": _validate_tool_readiness,
}
_REGISTRY.update(_BUILTIN_SCHEMAS)


def validate_config(name: str, data: Any, file_path: Path) -> None:
    """Validate merged configuration ``data`` for ``name``; raises ``ConfigOverrideError`` on failure."""
    validator = _REGISTRY.get(name)
    if validator is not None:
        validator(data, file_path)
    elif file_path.suffix.lower() in {".yaml", ".yml", ".json"} and not isinstance(data, (dict, list)):
        _fail(file_path, "<root>", f"expected structured mapping or list, got {type(data).__name__}")


_LANES_PINNED = "launcher identities and commands are pinned to the installed registry"


def _validate_lane_override(base: list[dict[str, Any]], merged: list[dict[str, Any]], path: Path) -> None:
    """A host may give a lane another certified model, an effort it offers, or another known account; no more (#3170 D1)."""
    from lu_machinery.config_layer.loader import load_config, resolve_override_dir
    from lu_machinery.review.model_catalog import driver_model_refusal, validate_catalog

    if [lane["name"] for lane in merged] != [lane["name"] for lane in base]:
        _fail(path, "lanes", _LANES_PINNED)
    # The catalog and accounts of the same directory: `check --override-dir` judges the set that will be installed.
    directory = None if resolve_override_dir()[0] == path.parent else path.parent
    catalog = validate_catalog(load_config("model_catalog.yaml", override_dir=directory).data)
    accounts = load_config("agent_defaults.yaml", override_dir=directory).data["accounts"]
    known = {"claude": accounts["claude"]["subscription_labels"], "codex": accounts["codex"]["subscription_accounts"]}
    absent = object()  # An added field is a change even when its value is null.
    for original, lane in zip(base, merged, strict=True):
        where = f"lanes.{lane['name']}"
        for field in lane.keys() | original.keys():
            if field not in {"model", "effort", "account"} and lane.get(field, absent) != original.get(field, absent):
                _fail(path, f"{where}.{field}", _LANES_PINNED)
        if refusal := driver_model_refusal(lane["kind"], lane["model"], lane["effort"], catalog):
            _fail(path, f"{where}.model", refusal)
        if lane.get("account", absent) != original.get("account", absent) and lane.get("account") not in known[lane["kind"]]:
            _fail(path, f"{where}.account", f"unknown {lane['kind']} account {lane.get('account')!r}")


def validate_override_authority(name: str, base: Any, merged: Any, path: Path) -> None:
    """A settings edit cannot redefine credentials, command execution or eligibility."""
    if name == "agent_defaults.yaml":
        # Claude still has a fixed binding reader. Paid routes cannot become subscriptions.
        original_accounts, accounts = base["accounts"], merged["accounts"]
        if not set(accounts["claude"]["subscription_labels"]) <= set(original_accounts["claude"]["subscription_labels"]):
            _fail(path, "accounts.claude.subscription_labels", "unsupported Claude subscription")
        codex = original_accounts["codex"]
        paid = set(codex["bound_accounts"]) - set(codex["subscription_accounts"])
        if paid.intersection(accounts["codex"]["subscription_accounts"]):
            _fail(path, "accounts.codex.subscription_accounts", "API-key routes are explicit only")
        for provider in ("codex", "agy"):
            if set(original_accounts[provider]["bound_accounts"]).intersection(accounts[provider].get("aliases", {})):
                _fail(path, f"accounts.{provider}.aliases", "cannot redirect a recorded account")
        # A replace override must supply every setting a packaged adapter consumes.
        for section in ("agents", "acpx"):
            for agent, original in base[section].items():
                if agent not in merged[section]:
                    _fail(path, f"{section}.{agent}", "missing required agent")
                _check_keys(merged[section][agent], path, f"{section}.{agent}", required=frozenset(original))
    elif name == "fleet_repos.yaml":
        from lu_machinery.orchestration.fleet_repos import MonitorProjectError, parse_monitor_project

        if merged["repos"].keys() != base["repos"].keys():
            _fail(path, "repos", "repository membership is pinned to the installed allowlist")
        monitor_keys: set[str] = set()
        for index, (key, row) in enumerate(merged["repos"].items()):
            original = base["repos"][key]
            for field in (row.keys() | original.keys()) - {"monitor"}:
                if field not in row or field not in original or row[field] != original[field]:
                    _fail(path, f"repos.{key}.{field}", "only Monitor presentation is live-settable")
            if "monitor" in row:
                try:
                    project = parse_monitor_project(row["monitor"], index)
                except MonitorProjectError as exc:
                    _fail(path, f"repos.{key}.monitor", str(exc))
                if project is not None:
                    if project.key in monitor_keys:
                        _fail(path, f"repos.{key}.monitor.key", "duplicate_monitor_key")
                    monitor_keys.add(project.key)
    elif name == "fleet_communications.yaml":
        if merged.get("formal_review_eligibility_source") != base.get("formal_review_eligibility_source"):
            _fail(path, "formal_review_eligibility_source", "review eligibility comes from the model catalog")
        endpoints = {row["name"]: row for row in base["endpoints"]}
        if {row["name"] for row in merged["endpoints"]} != endpoints.keys():
            _fail(path, "endpoints", "endpoint membership is pinned to the installed package")
        for index, row in enumerate(merged["endpoints"]):
            original = endpoints[row["name"]]
            for field in (row.keys() | original.keys()) - {"default_ttl_seconds", "concurrency_limit"}:
                if row.get(field) != original.get(field):
                    _fail(path, f"endpoints[{index}].{field}", "endpoint identity and eligibility are pinned")
            for field in ("default_ttl_seconds", "concurrency_limit"):
                if original[field] == 0 and row[field] != 0:
                    _fail(path, f"endpoints[{index}].{field}", "disabled endpoint cannot be enabled")
                _require_int(row[field], path, f"endpoints[{index}].{field}", min_val=min(1, original[field]))
    elif name == "agent_budgets.yaml":
        for agent in ("deepseek", "openrouter"):
            amounts = _require_dict(merged.get(agent), path, agent)
            for key in ("near_cap_usd", "warm_usd", "dispatch_floor_usd"):
                _require_number(amounts.get(key), path, f"{agent}.{key}", min_val=0)
    elif name == "credit_lanes.yaml" and merged["lanes"] != base["lanes"]:
        _fail(path, "lanes", "model eligibility is pinned to the installed policy")
    elif name == "driver_lanes.json":
        if merged.get("guard_sender") != base.get("guard_sender"):
            _fail(path, "guard_sender", _LANES_PINNED)
        _validate_lane_override(base["lanes"], merged["lanes"], path)
    elif name == "monitor_schedule.yaml":
        if merged["snapshots"].keys() != base["snapshots"].keys():
            _fail(path, "snapshots", "the snapshots are pinned to the installed package")
        for key, limit in base["visibility"].items():
            if merged["visibility"][key] > limit:
                _fail(path, f"visibility.{key}", f"a host may lower the public proof bound of {limit}, never raise it")
    elif name == "stack_pins.yaml":
        original_pins = {row["name"]: row for row in base["pins"]}
        if len(merged["pins"]) != len(original_pins) or {row["name"] for row in merged["pins"]} != original_pins.keys():
            _fail(path, "pins", "the monitored components are pinned to the installed package")
        for index, row in enumerate(merged["pins"]):
            if row.get("cli_health") != original_pins[row["name"]].get("cli_health"):
                _fail(path, f"pins[{index}].cli_health", "CLI commands are pinned to the installed package")
    elif name == "branch_sweep.yaml" and merged["salvage_after_days"] < base["salvage_after_days"]:
        _fail(path, "salvage_after_days", "cannot shorten packaged salvage retention")
    elif name == "task_log_retention.yaml":
        base_age = base["compression"]["min_age_days"]
        if merged["compression"]["min_age_days"] < base_age:
            _fail(
                path,
                "compression.min_age_days",
                f"runtime override cannot lower compression age floor below packaged {base_age}",
            )
        base_limit = base["task_storage"]["limit_bytes"]
        if merged["task_storage"]["limit_bytes"] > base_limit:
            _fail(path, "task_storage.limit_bytes", f"runtime override cannot raise storage limit above packaged {base_limit}")
