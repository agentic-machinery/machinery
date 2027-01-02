"""State API router, machinery half: routing and GitHub budgets plus the agent manifest.

Mounted at /api/state/ in main.py. The curriculum endpoints under the same
prefix (summary, pipeline, preparation, coverage, scores, builds, issues) are
product routes in ``scripts.project_api.state_router`` (Monitor split, C-4687).

Endpoints:
  GET /api/state/routing-budget       Per-agent capacity burn + routing recommendation
  GET /api/state/pace/v1              Compact per-account weekly/5h pace from cache
  GET /api/state/manifest             Cold-start component index
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import stat
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cache, partial
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery import state_paths
from lu_machinery.agent_identity import normalize_seat, seat_read_aliases
from lu_machinery.agent_runtime.acp_health import probe_acp_health
from lu_machinery.agent_runtime.agy_accounts import (
    AGY_ACCOUNT_POOLS,
    AGY_ACCOUNT_USAGE_KEYS,
    AGY_CLAUDE_GPT_LANES,
    AGY_CLAUDE_GPT_POOLS,
    agy_accounts_configured,
    agy_pool,
)
from lu_machinery.agent_runtime.attempt_boundary import (
    CLAUDE_ACCOUNT_LABELS,
    CLAUDE_API_KEY_ACCOUNT_LABELS,
    CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
    ClaudeAccountRefused,
    resolve_dispatch_claude_account,
)
from lu_machinery.agent_runtime.usage import (
    _usage_read_names,
    summarize_fleet_burn,
    summarize_lane_runtime,
)
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path, product_root, state_root
from lu_machinery.common.task_store_paths import collector_task_batch, read_monitor_task
from lu_machinery.config_layer.loader import ConfigLayerError, read_runtime_yaml
from lu_machinery.dispatcher import pool_pace as dispatch_pace
from lu_machinery.fleet import capacity_pick, credit_lane, prepaid_status
from lu_machinery.fleet.claude_account_lane import CLAUDE_FORMAL_REVIEW_HEALTH, FORMAL_REVIEW_HEALTH_FIELDS
from lu_machinery.fleet.prepaid_status import (
    CODEX_API_ESTIMATE_SOURCE,
    codex_api_credit_estimate,
    gemini_api_credit_estimates,
)
from lu_machinery.fleet.reset_reserve import (
    RESET_CREDIT_REASONS,
    RESET_CREDIT_SOURCES,
    RESET_OBSERVATIONS,
    codex_is_threatened,
    codex_reset_reserve_eligible,
    load_reset_reserve,
)
from lu_machinery.fleet.routing_policy import API_KEY_LANES
from lu_machinery.research.registry import research_manifest_component
from lu_machinery.telemetry.cost_report import CostRecord, load_cost_records

from . import account_logins, panel_values, pool_burn_attribution, state_helpers, subscription_usage, subscriptions
from . import delegate_router as delegate_api

_ORIG_CODEX_API_CREDIT_ESTIMATE = codex_api_credit_estimate
_ORIG_GEMINI_API_CREDIT_ESTIMATES = gemini_api_credit_estimates
_ORIG_ITER_TASK_RECORD_STATS = prepaid_status.iter_task_record_stats
_CREDIT_ESTIMATE_CACHE_TTL_S = 120.0


def _credit_tasks_stamp(tasks_dir: Path) -> tuple[int, int]:
    """Stamp ``archive/`` mtime when present (avoid busting 120 s archive cache on active task writes)."""
    archive_dir = tasks_dir / "archive"
    try:
        archive_mtime = os.stat(archive_dir).st_mtime_ns
    except OSError:
        archive_mtime = 0
    if archive_mtime:
        return 0, archive_mtime
    try:
        root_mtime = os.stat(tasks_dir).st_mtime_ns
    except OSError:
        root_mtime = 0
    return root_mtime, 0


def _cached_credit_estimate(
    kind: str,
    tasks_dir: Path,
    now: datetime,
    fn: Callable[..., Any],
    orig: Callable[..., Any],
) -> Any:
    """Cache full-archive API credit estimates for 120 s via ``state_helpers`` (cleared on ``cache_invalidate``)."""
    if fn is not orig or prepaid_status.iter_task_record_stats is not _ORIG_ITER_TASK_RECORD_STATS:
        return fn(tasks_dir, now=now)
    stamp = _credit_tasks_stamp(tasks_dir)
    cache_key = f"credit-estimate:{kind}:{os.fspath(tasks_dir)}:{stamp[0]}:{stamp[1]}"
    result = state_helpers.cache_get_or_compute(
        cache_key,
        _CREDIT_ESTIMATE_CACHE_TTL_S,
        lambda: fn(tasks_dir, now=now),
    )
    return copy.deepcopy(result)
from .claude_account_usage import ROW_REASON_CODES, revalidated_routing_budget_fields
from .claude_account_usage import routing_budget_fields as claude_account_routing_fields
from .codexbar_usage import (
    compute_weekly_pace_delta_pct,
    get_api_account_data,
    get_cursor_lane_usage,
    get_provider_usage_data,
    persist_provider_snapshot,  # noqa: F401 — tests monkeypatch via state_router
    refresh_api_account_data,
    refresh_provider_usage_data,
    trigger_background_refresh,
)
from .lane_health import AGY_GEMINI_POOL, LaneHealthScan, scan_lane_health
from .model_stats_rows import retired_subscription_model
from .monitor_context import MonitorContext, get_ctx
from .panel_values import isoformat_z as _isoformat_z
from .project_state_store import REPORT_TTL_SECONDS, get_freshest_lane_usage
from .resilience import request_timeout_s
from .rules_router import rules_hash
from .runtime_router import (
    _public_logins,
    _public_subscriptions,
    local_body_read_access_refusal,
    local_body_read_refusal_response,
    summarize_runtime_usage,
)
from .session_router import session_hash
from .state_helpers import (
    cache_get_or_compute,
    cache_get_or_compute_async,
    cache_get_stored,
    cache_invalidate,
    cache_set,
    ctx_scoped_ttl_key,
    schedule_cache_refresh,
)
from .subscription_usage import (
    _api_account_cache_ttl_s,
    compute_usage_pace,
    suppress_on_demand_refresh,
)
from .telemetry.response import add_json_telemetry, session_id_from_request


def _probe_freshness_label(cb_data: Mapping[str, Any]) -> str:
    """Published probe freshness: the probe's own label, never ``fresh`` for a missing one (#9740 A6)."""
    freshness = cb_data.get("freshness")
    if isinstance(freshness, str) and freshness:
        return freshness
    return "stale_last_good" if cb_data.get("stale") else "unavailable"


def _capacity_used_pct(cb_data: dict[str, Any] | None) -> float | None:
    """Resolve the authoritative used-% for a lane (weekly or Cursor Auto monthly)."""
    if not isinstance(cb_data, dict):
        return None
    weekly = cb_data.get("weekly_used_pct")
    if isinstance(weekly, (int, float)) and not isinstance(weekly, bool):
        return float(weekly)
    provider_windows = cb_data.get("provider_windows")
    if isinstance(provider_windows, dict):
        auto = provider_windows.get("auto")
        if isinstance(auto, dict) and isinstance(auto.get("used_pct"), (int, float)):
            return float(auto["used_pct"])
    primary = cb_data.get("primary_used_pct")
    if isinstance(primary, (int, float)) and not isinstance(primary, bool):
        return float(primary)
    return None


def _fleet_burn_has_activity(fleet_burn: dict[str, Any] | None) -> bool:
    if not isinstance(fleet_burn, dict):
        return False
    windows = fleet_burn.get("windows")
    if not isinstance(windows, dict):
        return False
    for block in windows.values():
        if not isinstance(block, dict):
            continue
        counts = block.get("counts")
        if isinstance(counts, dict) and int(counts.get("total") or 0) > 0:
            return True
    return False


router = APIRouter(tags=["state"])

SUBSCRIPTION_LANES = ("claude", "codex", "gemini", "grok", "cursor")
API_LANES = ("openrouter", "deepseek")
AGENT_NAMES = SUBSCRIPTION_LANES  # only subscription lanes participate in CodexBar window checks
ROUTING_BUDGET_TTL_S = 15.0
# Inspect in-place task changes and diagnostic error text at most every 5 s
# while polled, matching the active worker snapshot cadence. Directory-entry
# changes and expiry still request a recompute immediately.
ROUTING_BUDGET_TASK_CHECK_INTERVAL_S = 5.0
# Past this age a stored snapshot must not authorize a lane. Same bound the
# payload already publishes as diagnostics.stale_threshold_s.
ROUTING_BUDGET_MAX_AGE_S = 900.0
# A read with nothing stored waits this long while the startup warmup's first
# routing-budget attempt runs, then answers the typed warming 503 (#829, #832).
# Short, so request setup and delivery under startup load still fit the 2 s
# client timeout of the dispatch pool selector.
ROUTING_BUDGET_STARTUP_COLD_WAIT_S = 0.5
# On a running server a cold read waits for its computation until this long
# before the request timeout, so its typed 503 is never cut off by the 504.
ROUTING_BUDGET_RESPONSE_RESERVE_S = 3.0
ROUTING_BUDGET_WARMING_RETRY_AFTER_S = 2
_ROUTING_BUDGET_SNAPSHOT_MAX_BYTES = 1024 * 1024


def _ctx_cache_key(ctx: MonitorContext, *parts: object) -> str:
    """Cache key scoped to one MonitorContext root (process-global TTL cache)."""
    return ctx_scoped_ttl_key(ctx, *parts)


_ORIG_SUMMARIZE_FLEET_BURN = summarize_fleet_burn
_FLEET_BURN_CACHE_MAX = 64
_FLEET_BURN_CACHE_TTL_S = 30.0
_FLEET_BURN_CACHE: OrderedDict[
    tuple[str, str], tuple[tuple[tuple[str, int, int, int, int], ...], float, dict[str, Any]]
] = OrderedDict()
_FLEET_BURN_CACHE_LOCK = threading.Lock()


def _scan_usage_dir_stamps(usage_dir: Path) -> dict[str, tuple[tuple[str, int, int, int, int], ...]] | None:
    """One directory listing of ``usage_<prefix>-*.jsonl`` stat stamps; None forces an uncached read."""
    if not usage_dir.exists():
        return {}
    if not usage_dir.is_dir() or not os.access(usage_dir, os.R_OK | os.X_OK):
        return None
    grouped: dict[str, list[tuple[str, int, int, int, int]]] = {}
    try:
        with os.scandir(usage_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.startswith("usage_") or not name.endswith(".jsonl"):
                    continue
                dash = name.find("-", 6)
                if dash <= 6:
                    continue
                prefix = name[6:dash]
                st = entry.stat(follow_symlinks=True)
                grouped.setdefault(prefix, []).append((name, st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino))
    except OSError:
        return None
    return {prefix: tuple(sorted(items)) for prefix, items in grouped.items()}


def _cached_fleet_burn(
    lane: str,
    usage_dir: Path,
    *,
    now_ts: float | None = None,
    explicit_now: bool = False,
    dir_stamps: dict[str, tuple[tuple[str, int, int, int, int], ...]] | None = None,
) -> dict[str, Any]:
    """Stat-validated cache for ``summarize_fleet_burn`` to avoid reparsing all historical JSONL every refresh."""
    if summarize_fleet_burn is not _ORIG_SUMMARIZE_FLEET_BURN:
        return summarize_fleet_burn(lane, usage_dir=usage_dir)
    if dir_stamps is None:
        dir_stamps = _scan_usage_dir_stamps(usage_dir)
    if dir_stamps is None:
        return summarize_fleet_burn(lane, usage_dir=usage_dir)
    lane_stamps = tuple(
        item
        for prefix in _usage_read_names(lane)
        for item in dir_stamps.get(prefix, ())
    )
    cur_ts = state_helpers._ttl_clock() if now_ts is None else now_ts
    key = (os.fspath(usage_dir), lane)
    with _FLEET_BURN_CACHE_LOCK:
        cached = _FLEET_BURN_CACHE.get(key)
        if cached is not None:
            cached_stamps, cached_ts, cached_val = cached
            fresh = (cur_ts == cached_ts) if explicit_now else (abs(cur_ts - cached_ts) < _FLEET_BURN_CACHE_TTL_S)
            if cached_stamps == lane_stamps and fresh:
                _FLEET_BURN_CACHE.move_to_end(key)
                return copy.deepcopy(cached_val)
    result = summarize_fleet_burn(lane, usage_dir=usage_dir)
    with _FLEET_BURN_CACHE_LOCK:
        _FLEET_BURN_CACHE[key] = (lane_stamps, cur_ts, copy.deepcopy(result))
        _FLEET_BURN_CACHE.move_to_end(key)
        while len(_FLEET_BURN_CACHE) > _FLEET_BURN_CACHE_MAX:
            _FLEET_BURN_CACHE.popitem(last=False)
    return result


def _parse_iso_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _read_agent_budgets_file(path: Path) -> tuple[dict[str, Any], list[str]]:
    try:
        loaded = read_runtime_yaml(path) or {}
    except (OSError, ConfigLayerError, yaml.YAMLError) as exc:
        return {}, [f"budget config unavailable: {type(exc).__name__}"]
    if not isinstance(loaded, dict):
        return {}, ["budget config unavailable: root is not a mapping"]
    return loaded, []


def _load_agent_budgets(budget_config_path: Path | None = None) -> tuple[dict[str, Any], list[str]]:
    if budget_config_path is None:
        budget_config_path = machinery_path("config/agent_budgets.yaml")
    return _read_agent_budgets_file(budget_config_path)


def _load_budget_extras(budgets: dict[str, Any]) -> dict[str, Any]:
    """Load optional extras like reset threshold (default 6h per sensible default for 'imminent')."""
    if not isinstance(budgets, dict):
        return {"reset_imminent_hours": 6}
    val = budgets.get("reset_imminent_threshold_hours", 6)
    try:
        hours = int(val)
    except (TypeError, ValueError):
        hours = 6
    return {"reset_imminent_hours": max(1, min(48, hours))}


def _agent_key(raw_agent: str | None) -> str | None:
    """Map a usage-record agent string onto a subscription lane.

    Permanent alias: historical ``grok-build`` usage rows dual-READ into the
    canonical ``grok`` subscription bucket so budget burn is not orphaned.
    """
    agent = (raw_agent or "").lower().strip()
    if not agent:
        return None
    # Inline permanent native-seat alias so dual-READ cannot depend on import
    # path resolution order between `api.*` and `scripts.api.*` during tests.
    if agent in {"grok", "grok-build"} or agent.startswith("grok ") or agent.startswith("grok("):
        return "grok"
    canonical = normalize_seat(agent)
    if canonical in AGENT_NAMES:
        return canonical
    for lane in AGENT_NAMES:
        if agent in seat_read_aliases(lane):
            return lane
    for name in AGENT_NAMES:
        if agent == name or agent.startswith(f"{name} ") or agent.startswith(f"{name}("):
            return name
    return None


def _record_has_cost(record: CostRecord) -> bool:
    cost_usd = getattr(record, "cost_usd_est", None)
    if cost_usd is None:
        return False
    return (
        float(cost_usd) > 0
        or int(getattr(record, "prompt_tokens_est", 0) or 0) > 0
        or int(getattr(record, "response_tokens_est", 0) or 0) > 0
    )


def _sum_agent_spend(
    records: list[CostRecord],
    *,
    agent: str,
    since: datetime, codex_account: str | None = None,
) -> tuple[float, int]:
    spent = 0.0
    missing = 0
    for record in records:
        if not _spend_row_counts(record, agent, codex_account):
            continue
        if getattr(record, "mtime", datetime.min.replace(tzinfo=UTC)) < since:
            continue
        if not _record_has_cost(record):
            missing += 1
            continue
        spent += float(getattr(record, "cost_usd_est", 0.0) or 0.0)
    return spent, missing


def _status_from_burn(burn_pct: float | None, *, has_cap: bool = True) -> str:
    if not has_cap:
        return "unknown"
    if burn_pct is None:
        return "pre_launch"
    if burn_pct < 50:
        return "cool"
    if burn_pct < 75:
        return "warm"
    if burn_pct <= 90:
        return "hot"
    return "near_cap"


def _burn_pct(spent_usd: float | None, cap_usd: float | None) -> float | None:
    if spent_usd is None or not cap_usd:
        return None
    return round((spent_usd / cap_usd) * 100, 1)


def _round_money(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


def _format_pct(value: float | str | None) -> str:
    if value is None or isinstance(value, str):
        return str(value) if value is not None else "unknown"
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _days_until(today: date, target: date | None) -> int | None:
    if target is None:
        return None
    return (target - today).days


def _next_weekly_reset(current_time: datetime) -> str:
    """Compute next ISO weekly reset boundary (treated as Monday 00:00Z for rolling weekly caps)."""
    today = current_time.date()
    # weekday: Mon=0 ... Sun=6; next Monday is (7 - wd) %7 , 0 means today if Mon
    days_ahead = (7 - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7  # if exactly Monday, next is +7
    reset_dt = datetime.combine(today + timedelta(days=days_ahead), datetime.min.time(), tzinfo=UTC)
    return _isoformat_z(reset_dt)


def _snapshot_is_stale(
    current_time: datetime, records: list[CostRecord], threshold_s: float = 900.0
) -> tuple[bool, float | None]:
    """Return (is_stale, age_s) based on most recent record mtime vs now.
    15min=900s default per AC. If no records, not 'stale' but 'empty' handled separately.
    """
    if not records:
        return False, None
    latest = max(
        (getattr(r, "mtime", datetime.min.replace(tzinfo=UTC)) or datetime.min.replace(tzinfo=UTC) for r in records),
        default=None,
    )
    if latest is None:
        return False, None
    age = (current_time - latest).total_seconds()
    return age > threshold_s, round(age, 1)


def _in_flight_by_agent(
    tasks_dir: Path | None = None, *, ctx: MonitorContext | None = None, task_generation: list[str] | None = None,
    by_pool: dict[str, int] | None = None,
) -> dict[str, int] | None:
    """Count active delegate tasks, optionally scoped to a MonitorContext tasks dir.
    When *tasks_dir* is set, preserve the same PID-liveness semantics as
    ``delegate_api.active_delegate_tasks`` (dead ``running`` PIDs → zombie, not in-flight).
    None when active work cannot be observed (missing tasks dir, read failure):
    unknown load, never published as measured zeros (#9740 F5).
    *by_pool*, when given, receives the same tasks counted by subscription pool
    (:func:`_in_flight_pool_key`); it stays empty when the result is None.
    """
    in_flight = {agent: 0 for agent in (*AGENT_NAMES, "deepseek")}
    try:
        if tasks_dir is not None:
            # The indexed collector treats a missing directory as empty. Check
            # observability first so an unreadable plane remains unknown here.
            try:
                batch = collector_task_batch(tasks_dir)
                if batch is not None:
                    error = batch.directories()[tasks_dir].failures.get(tasks_dir)
                    if isinstance(error, FileNotFoundError):
                        raise FileNotFoundError(tasks_dir)
                    if error is not None:
                        return None
                else:
                    with os.scandir(tasks_dir):
                        pass
            except FileNotFoundError:
                if task_generation is not None:
                    task_generation.append("missing")
                return None
            cache_ctx = ctx if ctx is not None and tasks_dir == ctx.roots.batch_state_dir / "tasks" else None
            tasks = delegate_api.active_delegate_tasks(
                ctx=cache_ctx, tasks_dir=tasks_dir, task_generation=task_generation,
            )["tasks"]
        else:
            tasks = delegate_api.active_delegate_tasks()["tasks"]
    except Exception:
        return None
    for task in tasks:
        agent = normalize_seat(str(task.get("agent") or ""))
        if agent:
            key = _in_flight_agent_key(agent, task, tasks_dir)
            in_flight[key] = in_flight.get(key, 0) + 1
            if by_pool is not None:
                pool = _in_flight_pool_key(agent, task, tasks_dir)
                if pool is not None:
                    by_pool[pool] = by_pool.get(pool, 0) + 1
    return in_flight


def _attach_credit_states(
    agents: dict[str, Any], *, current_time: datetime, snapshot_stale: bool, usage_dir: Path | None
) -> None:
    """Publish each lane's credit-period state as the additive ``agents.<lane>.credit`` field (#9517).

    The raw quota ``status`` keeps its vocabulary; consumers that act on credit
    (the recommendation below, the reviewer resolver) read this field. The state
    is :func:`credit_lane.lane_credit_state`; an unreadable policy publishes
    ``policy_error`` for the built-in credit lanes (plan state applies).
    """
    try:
        policy: credit_lane.CreditPolicy | None = credit_lane.load_policy()
        policy_error = ""
    except ValueError as exc:
        policy, policy_error = None, str(exc)
    for lane, info in agents.items():
        if not isinstance(info, dict):
            continue
        info["credit"] = (
            credit_lane.lane_credit_state(
                lane, info, policy, now=current_time, snapshot_stale=snapshot_stale, usage_dir=usage_dir
            )
            if policy is not None
            else credit_lane.policy_error_state(lane, policy_error)
        )


def _attach_routing_facts(
    agents: dict[str, Any], *, current_time: datetime | None, snapshot_stale: bool, usage_dir: Path | None
) -> None:
    """Publish each lane's shared routing facts (lane inventory) as ``agents.<lane>.routing_facts`` (#9740).

    Display and audit only: consumers recompute the facts from the record
    through :func:`credit_lane.routing_facts` rather than trusting this copy.
    """
    for lane, info in agents.items():
        if not isinstance(info, dict):
            continue
        info["routing_facts"] = credit_lane.routing_facts(
            lane,
            info,
            model=None,
            snapshot_metadata={"stale": snapshot_stale},
            now=current_time,
            usage_dir=usage_dir,
        ).summary()


def _credit_relief_models(
    lane: str,
    info: dict[str, Any] | None,
    *,
    current_time: datetime | None = None,
    is_stale: bool | None = False,
    usage_dir: Path | None = None,
) -> tuple[str, ...] | None:
    """The credit-period allowlist when the owner grants the lane credit relief as verified capacity, else None.

    The decision is :func:`credit_lane.routing_facts` over the complete lane
    record, never the published ``credit`` leaf (#9740): the raw balance and
    its fetch time, probe freshness, runtime evidence, eligibility, health and
    NEED_LOGIN all count, as they do for the picker, resolver and wave gate.
    """
    facts = credit_lane.routing_facts(
        lane,
        info if isinstance(info, dict) else None,
        model=None,
        snapshot_metadata={"stale": is_stale},
        now=current_time,
        usage_dir=usage_dir,
    )
    if facts.credit_relief and facts.capacity == credit_lane.CAPACITY_VERIFIED:
        return facts.credit_models or ()
    return None


def _recommend_agent(
    agents: dict[str, Any],
    warnings: list[str],
    *,
    current_time: datetime | None = None,
    reset_imminent_hours: int = 6,
    is_stale: bool | None = False,
    records_loaded: int = 0,
    authoritative_data_available: bool = False,
    usage_dir: Path | None = None,
    in_flight: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Recommend a code worker using picker order, health and empty/stale guards.

    When both the ledger and CodexBar are empty, suppress the primary rec. A
    fresh CodexBar overlay is authoritative even when the local USD ledger is
    empty.
    Imminent resets produce advisory warnings only (N hours configurable).
    Reset-imminent ranking and the #9172 agentic-pool preference were removed
    in favor of the shared capacity-picker order.
    A lane past its plan cap whose published credit state is
    ``credit_balance_present`` is a candidate after every cool and warm
    plan-backed lane (#9517); its raw status is not rewritten.

    Shared routing facts (#9740): a lane whose only evidence against it is a
    pace deficit read from a stale snapshot is ``UNKNOWN — stale/advisory``
    here (never ``hot``, never verified capacity); a hot label the owner
    clears (#9040) takes the owner's status. AVOID lanes are dropped before
    health preference. Among usable lanes, established health is preferred;
    unknown health is used only when none has established health, with a
    warning, and is never reported as healthy. If all lanes are AVOID, no
    worker is recommended; the all-hot/near-cap inline contingency remains.
    ``is_stale`` None is a
    snapshot whose staleness is missing: the owner reads it as unknown, never
    fresh.

    Resource ordering is owned by ``capacity_pick.build_pick_order``. Use
    tightest plan headroom and the producer's observed load, preserving None
    when load is unknown; separate pools and raw burn do not override it.
    Monitor does not load write-success records: one-band demotions apply
    only to picker rows explicitly supplied with those records.
    """
    # Use the picker's live inventory and shared-subscription mirror: Gemini
    # telemetry belongs to AGY, while GLM must never supply Cursor quota.
    # API-credit routes stay outside subscription pace order and only serve as
    # fallback when no subscription lane is usable.
    raw_agents = dict(agents)
    agents = credit_lane.shared_usage_agents(raw_agents)
    lane_inventory = {}
    for lane in (*capacity_pick.CODE_LANES, *API_KEY_LANES):
        info, quota_source = capacity_pick._mirror_retired_quota(agents, lane, agents.get(lane, {}))
        if (lane in agents or quota_source) and info.get("eligible", True):
            lane_inventory[lane] = info
    merged_grok_cursor = (
        "grok" in lane_inventory
        and "cursor" in lane_inventory
        and credit_lane.grok_cursor_bindings_verified(raw_agents.get("grok"), raw_agents.get("cursor"))
    )
    if merged_grok_cursor:
        lane_inventory["cursor"] = credit_lane.merge_grok_cursor_record(
            lane_inventory["grok"], lane_inventory["cursor"]
        )
        lane_inventory.pop("grok", None)
    agents = lane_inventory
    effective_in_flight = dict(in_flight) if in_flight is not None else None
    if merged_grok_cursor and effective_in_flight is not None:
        effective_in_flight["cursor"] = credit_lane.sum_in_flight(
            effective_in_flight.get("cursor", 0), effective_in_flight.get("grok", 0)
        )  # type: ignore[assignment]
        effective_in_flight.pop("grok", None)
    if is_stale:
        warnings.append("snapshot stale (>15min old data) — advisory only, verify manually before trusting numbers")

    if records_loaded == 0 and not authoritative_data_available:
        return {
            "primary_agent_for_code": None,
            "rationale": "Budget snapshot empty/absent (records_loaded=0); confident primary-lane recommendation suppressed per pinned design constraint. Use model-assignment.md + /api/orient runtime.headroom instead.",
            "warnings": [*warnings, "empty snapshot — no recommendation emitted"],
        }

    def health_of(lane_name: str) -> str:
        return credit_lane.health_fact(agents.get(lane_name))[0]

    def is_healthy(lane_name: str) -> bool:
        return health_of(lane_name) == credit_lane.HEALTHY

    facts_by_lane: dict[str, credit_lane.RoutingFacts] = {}

    def owner_facts(lane_name: str) -> credit_lane.RoutingFacts:
        if lane_name not in facts_by_lane:
            facts_by_lane[lane_name] = credit_lane.routing_facts(
                lane_name,
                agents.get(lane_name),
                model=None,
                snapshot_metadata={"stale": is_stale},
                now=current_time,
                usage_dir=usage_dir,
            )
        return facts_by_lane[lane_name]

    # Build status/burn for core code lanes (claude special interactive, others flat); include grok/cursor if present
    core = ["claude", "codex", "gemini"]
    status_by_agent: dict[str, str] = {}
    burn_by_agent: dict[str, float | None] = {}
    resets_by: dict[str, str | None] = {}
    for a in core:
        if a not in agents:
            continue
        if a == "claude":
            st = agents[a].get("interactive", {}).get("status") or agents[a].get("status", "unknown")
            br = agents[a].get("interactive", {}).get("burn_pct_7d") or agents[a].get("burn_pct_7d")
        else:
            st = agents[a].get("status", "unknown")
            br = agents[a].get("burn_pct_7d")
        status_by_agent[a] = st
        burn_by_agent[a] = br
        resets_by[a] = agents[a].get("resets_at")

    # include extra subs (and API-credit fallback) if they have data
    for a in (*capacity_pick.CODE_LANES, *API_KEY_LANES):
        if a in core or a not in agents:
            continue
        st = agents[a].get("status", "unknown")
        login_state = agents[a].get("login_state")
        if login_state == "NEED_LOGIN" or st == "need_login":
            continue
        if st not in ("unknown", "unavailable"):
            status_by_agent[a] = st
            burn_by_agent[a] = agents[a].get("burn_pct_7d")
            resets_by[a] = agents[a].get("resets_at")

    for a in list(status_by_agent):
        facts = owner_facts(a)
        if facts.capacity == credit_lane.CAPACITY_UNKNOWN_STALE:
            # F2: the lane's pace verdict rests on stale evidence only.
            status_by_agent[a] = "unknown"
            warnings.append(f"lane {a}: {facts.capacity_reason}")
        elif status_by_agent[a] == "hot" and facts.status != "hot":
            # #9040 (A8): the owner cleared a weekly-pace hot label its pace reading does not confirm.
            status_by_agent[a] = facts.status
            warnings.append(f"lane {a}: hot label cleared ({facts.pace_reason})")

    avoid_by_lane = {
        lane: capacity_pick.is_avoid_lane(agents.get(lane), lane=lane, facts=owner_facts(lane))
        for lane in status_by_agent
    }

    # Only claim inline_orchestrator if at least one lane is actually observed AND every observed lane
    # is hot/near_cap AND avoided (an over-pace lane that lasts to reset is not avoided).
    observed_lanes = [a for a, s in status_by_agent.items() if s not in {"unknown", "unavailable"}]
    credit_models: dict[str, tuple[str, ...]] = {}
    for a, s in status_by_agent.items():
        if s in {"cool", "warm"}:
            continue
        models = _credit_relief_models(a, agents[a], current_time=current_time, is_stale=is_stale, usage_dir=usage_dir)
        if models is not None:
            credit_models[a] = models
    credit_lanes = set(credit_models)
    if (
        observed_lanes
        and all(
            status_by_agent[a] in {"hot", "near_cap"}
            and owner_facts(a).capacity != credit_lane.CAPACITY_VERIFIED
            for a in observed_lanes
        )
        and not credit_lanes
    ):
        warnings.append("all agents near cap — orchestrator inline-mode contingency may be needed soon")
        return {
            "primary_agent_for_code": "inline_orchestrator",
            "rationale": "All agents are hot or near cap; preserve remaining provider quota for high-judgment work.",
            "warnings": warnings,
        }

    # Reset-aware filter: identify imminent resets
    imminent: list[str] = []
    if current_time is not None:
        for a, ra in resets_by.items():
            if not ra:
                continue
            try:
                rt = datetime.fromisoformat(ra.replace("Z", "+00:00"))
                hours_left = (rt - current_time).total_seconds() / 3600.0
                if 0 < hours_left <= reset_imminent_hours:
                    imminent.append(a)
            except Exception:
                pass
    if imminent:
        warnings.append(
            f"lanes resetting soon (within {reset_imminent_hours}h): {', '.join(imminent)} — defer large batches on these if possible"
        )

    def select_agent(status_map: dict[str, str], burn_map: dict[str, float | None]) -> dict[str, Any]:
        # Share the picker's ordering; neither provider burn percentages nor a
        # separate Claude pool establish comparable code-worker headroom.
        sub_rows: list[dict[str, Any]] = []
        api_rows: list[dict[str, Any]] = []
        for lane, status in status_map.items():
            facts = owner_facts(lane)
            row: dict[str, Any] = {
                "lane": lane,
                "status": credit_lane.CREDIT_BALANCE_PRESENT if lane in credit_lanes else status,
                "remaining_pct": facts.plan_remaining_pct,
                "in_flight": effective_in_flight.get(lane, 0) if effective_in_flight is not None else None,
                "capacity": {"state": facts.capacity},
                "avoid": avoid_by_lane[lane],
            }
            if lane in capacity_pick.API_CREDIT_LANES:
                api_rows.append(row)
            else:
                row["pace_forecast"] = credit_lane.pace_forecast(
                    agents.get(lane),
                    snapshot_metadata={"stale": is_stale},
                    now=current_time,
                )
                sub_rows.append(row)
        # Preserve the credit-relief fallback: unknown telemetry does not
        # establish a plan-backed alternative to a verified credit lane.
        plan_rows = [row for row in sub_rows if row["status"] in {"cool", "warm", "hot"} and not row["avoid"]]
        credit_rows = [row for row in sub_rows if row["lane"] in credit_lanes and not row["avoid"]]
        # AVOID rows remain visible in the picker but never receive a pick rank.
        usable_sub_rows = [row for row in sub_rows if not row["avoid"]]
        candidate_sub_rows = plan_rows or credit_rows or usable_sub_rows
        use_pace, pace_reason = capacity_pick.pick_order_rationale(candidate_sub_rows, now=current_time)
        ordered = capacity_pick.build_pick_order(candidate_sub_rows, now=current_time)
        if not ordered:
            usable_api_rows = [row for row in api_rows if not row["avoid"]]
            if not usable_api_rows:
                return {
                    "primary_agent_for_code": None,
                    "rationale": "No usable subscription lane headroom data for confident recommendation (stale/empty/unknowns).",
                }
            chosen = sorted(
                usable_api_rows,
                key=lambda row: (
                    row["status"] not in {"cool", "warm"},
                    row["in_flight"] is None,
                    int(row["in_flight"] or 0),
                    row["lane"],
                ),
            )[0]
            recommended = chosen["lane"]
            rationale = (
                f"No usable subscription lane; falling back to API-credit route {recommended} "
                "(no subscription pace score)."
            )
            return {"primary_agent_for_code": recommended, "rationale": rationale}
        chosen = ordered[0]
        recommended = chosen["lane"]
        if recommended in credit_lanes:
            models = ", ".join(credit_models[recommended])
            rationale = (
                f"No cool or warm plan-backed lane; {recommended} is past its plan cap with a "
                f"{credit_lane.DRAW_NOT_VERIFIED}; dispatch only {models} (credit-period allowlist)."
            )
        elif chosen["status"] in {"unknown", "unavailable"}:
            rationale = (
                f"Capacity data unavailable for subscription lanes (partly blind); fallback recommendation "
                f"{recommended} based on lane health and in-flight signals."
            )
        elif use_pace:
            surplus_h = (chosen.get("pace_forecast") or {}).get("projected_surplus_per_hour")
            surplus_text = f"{float(surplus_h):+.2f}%/h" if isinstance(surplus_h, (int, float)) else "unknown"
            rationale = (
                f"{recommended} leads the capacity picker order by projected surplus per hour to reset "
                f"({surplus_text}; 7d burn {_format_pct(burn_map.get(recommended))}%)."
            )
        else:
            rationale = (
                f"{recommended} leads the capacity picker order (pace forecast fallback — {pace_reason}): "
                f"heat, plan headroom, in-flight load, then lane priority (7d burn {_format_pct(burn_map.get(recommended))}%)."
            )
        return {"primary_agent_for_code": recommended, "rationale": rationale}

    # 1. Determine baseline budget-only recommendation (ignore health)
    budget_only_res = select_agent(status_by_agent, burn_by_agent)

    # 2. Prefer established health only among lanes that can actually be picked.
    candidate_lanes = [lane for lane in status_by_agent if not avoid_by_lane[lane]]
    unhealthy_candidates = [lane for lane in status_by_agent if health_of(lane) == credit_lane.UNHEALTHY]
    unknown_candidates = [lane for lane in candidate_lanes if health_of(lane) == credit_lane.UNKNOWN]

    def select_among(predicate: Callable[[str], bool]) -> dict[str, Any]:
        return select_agent(
            {k: v for k, v in status_by_agent.items() if not avoid_by_lane[k] and predicate(k)},
            {k: v for k, v in burn_by_agent.items() if not avoid_by_lane[k] and predicate(k)},
        )

    if not candidate_lanes:
        # All rows are AVOID; shared ordering suppresses the pick.
        res = budget_only_res
        if unhealthy_candidates and len(unhealthy_candidates) == len(status_by_agent):
            warnings.append("all lanes unhealthy — no usable recommendation")
    elif not unhealthy_candidates and not unknown_candidates:
        res = budget_only_res
    else:
        if any(is_healthy(lane) for lane in candidate_lanes):
            res = select_among(is_healthy)
            if unknown_candidates:
                warnings.append(
                    f"lane health unknown for {', '.join(unknown_candidates)} — preferring lanes with established health"
                )
        else:
            res = select_among(lambda lane: health_of(lane) == credit_lane.UNKNOWN)
            warnings.append(
                f"no lane has established health ({', '.join(unknown_candidates)} unknown) — "
                "recommendation is not health-verified"
            )
        # Append warning for each skipped unhealthy lane
        for lane in unhealthy_candidates:
            h = agents[lane].get("health", {})
            cf = h.get("consecutive_failures", 0)
            sm = h.get("span_minutes", 0)
            warnings.append(f"lane {lane} skipped for recommendation: {cf} spawn failures in {sm}m")

    primary = res.get("primary_agent_for_code")
    if primary in credit_lanes:
        warnings.append(
            f"recommendation {primary!r} is past its plan cap with a {credit_lane.DRAW_NOT_VERIFIED}: dispatch only "
            f"{', '.join(agents[primary]['credit'].get('allowed_models') or [])} (credit-period allowlist)"
        )

    return {
        "primary_agent_for_code": res.get("primary_agent_for_code"),
        "rationale": res.get("rationale", "insufficient data"),
        "warnings": warnings,
    }


def _runtime_usage_records_7d(*, usage_dir: Path | None = None) -> int | None:
    """Count agent-runtime usage rows over a 7-day window. Returns None when the probe itself fails.

    The USD cost ledger can be empty while runtime usage exists; diagnostics
    must say so instead of reporting ``runtime_data_available=false`` just
    because the 5-minute reactive window (``summarize_lane_runtime``) is quiet.
    """
    try:
        summary = summarize_runtime_usage(days=7, usage_dir=usage_dir)
    except Exception as exc:  # never break routing-budget on telemetry I/O
        logging.getLogger("state_router").debug("runtime usage probe failed: %s", exc)
        return None
    try:
        return int(summary.get("records_total") or 0)
    except (TypeError, ValueError):
        return None


def _status_from_weekly_used(
    weekly_used: float,
    pace: dict[str, Any] | None,
    *,
    lane: str = "",
    info: dict[str, Any] | None = None,
    now: datetime | None = None,
    snapshot_stale: bool = False,
    usage_dir: Path | None = None,
) -> str:
    """Map allowance headroom to reset to a routing status.

    ``near_cap`` starts at >= 99% used. Below that, ``hot`` requires a visible
    pace deficit outside the on-pace band with no verified covering reserve.
    Visible allowance lasting to reset or a covering reserve is ``cool`` at
    any used-percent below the cap. ``warm`` means >= 50% used with a projected
    shortfall inside the on-pace band, or with unavailable pace as a fail-safe.
    Low-use readings inside that band retain their existing ``cool`` tolerance.
    """
    if weekly_used >= credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT:
        return "near_cap"
    base_status = "cool" if weekly_used < 50.0 else "warm"
    record = dict(info or {})
    record["status"] = base_status
    record.setdefault("remaining_pct", 100.0 - weekly_used)
    decision = credit_lane.pace_deficit_state(
        lane,
        record,
        pace=pace,
        now=now,
        snapshot_stale=snapshot_stale,
        usage_dir=usage_dir,
    )
    if decision["uncovered"] is True:
        return "hot"
    resolved_status = decision.get("status")
    return resolved_status if isinstance(resolved_status, str) else base_status


# The default Claude lane reads account a. Named-account routing binds its own pool.
_LANE_POOLS = {"claude": "claude:a", "claude:a": "claude:a", "claude:b": "claude:b",
               "codex": "codex:a", "codex:b": "codex:b", "grok": "grok", "cursor": "grok", "gemini": "agy:gemini"}
_POOL_SEVERITY = {"cool": 0, "warm": 1, "hot": 2, "near_cap": 3}
# Statuses a pool verdict may replace: a reading-derived meter state, never a login or availability state.
_POOL_OVERRIDABLE = frozenset({None, "unknown", "pre_launch", "cool", "warm", "hot"})
_RESET_POOL_BY_LANE = {"claude": "claude:a", "codex": "codex:a", "gemini": "agy:gemini", "grok": "grok", "cursor": "cursor"}


def _lane_reset_credits(pool: str, probe: object, now: datetime) -> dict[str, Any]:
    row = panel_values.mapping(probe)
    freshness = _probe_freshness_label(row)
    return RESET_OBSERVATIONS.read(
        pool, raw=row.get("reset_credits"), fresh=freshness == "fresh" and not row.get("stale"),
        stale=freshness in {"stale", "stale_last_good"} or row.get("stale") is True,
        used=row.get("weekly_used_pct") if pool.startswith("codex:") else None,
        at=row.get("fetched_at"), scheduled=row.get("weekly_resets_at"), now=now,
    )


def _pool_pace(current_time: datetime, tasks_dir: Path | None = None) -> dict[str, Any]:
    """Evaluate the same meter, plan and pace-file inputs as the collector.

    Credit pools read their spend from ``tasks_dir``, the routing budget's task store (the
    process's store when ``None``).
    """
    plans = subscriptions.read_drain_plans()
    config = subscriptions.pace_config_or_none()
    readings = subscriptions.READINGS
    try:
        snapshot = subscriptions.subscriptions_snapshot(now=current_time)
    except Exception as exc:  # the page reader must never break routing
        logging.getLogger("state_router").warning("pool pace unreadable: %s", type(exc).__name__)
        return {"source": "unreadable",
                "pools": subscriptions.pool_statuses({}, plans=plans, now=current_time, config=config),
                "credit_pools": subscriptions.credit_pool_statuses({}, config, now=current_time, tasks=tasks_dir)}
    return {"source": snapshot["sources"]["usage_cache"]["status"],
            "pools": subscriptions.pool_statuses(snapshot, plans=plans, now=current_time, config=config,
                                                 readings=readings),
            "credit_pools": subscriptions.credit_pool_statuses(snapshot, config, now=current_time, readings=readings,
                                                               tasks=tasks_dir),
            # Aging re-derives the pool view from these same inputs (_age_pool_view), never fewer (#2216).
            "subscriptions": {**snapshot, "_drain_plans": plans, "_pace_config": config}}


def _attach_pool_pace(lane: str, record: dict[str, Any], pool_pace: Mapping[str, Any]) -> None:
    pool = _LANE_POOLS.get(lane)
    verdict = pool_pace["pools"].get(pool)
    if isinstance(verdict, Mapping) and (
        pool_pace.get("source") == "ok" or verdict.get("target_reason") == "plan"
        # A Claude reserve comes from Monitor's own account reading, not the shared usage cache.
        or verdict.get("cto_reserve_pct") is not None
    ):
        record["pool_pace"] = {"pool": pool, **verdict}


def _apply_pool_pace(records: Mapping[str, Any], pool_pace: Mapping[str, Any], warnings: list[str]) -> None:
    """Apply the pool verdict and keep independent lane availability blocks."""
    for lane, record in records.items():
        if not isinstance(record, dict):
            continue
        _attach_pool_pace(lane, record, pool_pace)
        verdict = record.get("pool_pace")
        if not isinstance(verdict, Mapping):
            continue
        pool = verdict["pool"]
        current, wanted = record.get("status"), verdict["status"]
        reserve_label = verdict.get("pace_reason") == "cto_reserve"
        if verdict.get("cto_reserve_pct") is not None:
            # The lane's own weekly reading decides the CTO reserve, not the pool sample's label.
            held = credit_lane.cto_reserve_held(record)
            wanted = "near_cap" if held else ("cool" if reserve_label else wanted)
            # A used-up window is below any reserve too; it keeps its own warning.
            reserve_label = held and (reserve_label or verdict.get("status") != "near_cap")
        if credit_lane.active_pool_pace(record) and wanted == "cool":
            new = credit_lane.pool_pace_status(record, current)
        elif wanted == "unknown":
            new = "unknown" if current in {"cool", "warm"} else current
        elif wanted == "near_cap" and current in _POOL_OVERRIDABLE:
            new = wanted if _POOL_SEVERITY.get(str(current), -1) < _POOL_SEVERITY[wanted] else current
        else:
            new = current
        if new == current:
            continue
        record["status"] = new
        interactive = record.get("interactive")
        if isinstance(interactive, dict):
            interactive["status"] = new
        if wanted == "unknown":
            warnings.append(f"lane {lane}: pool {pool} pace unknown ({verdict['pace_reason']}) — status unknown, not {current}")
        elif wanted == "near_cap" and reserve_label:
            warnings.append(f"lane {lane}: pool {pool} is down to the CTO seat reserve "
                            f"({verdict['cto_reserve_pct']:g}% kept for the CTO seat) — {new} for workers, not {current}")
        elif wanted == "near_cap" and verdict.get("pace_reason") == "conserve":
            warnings.append(f"lane {lane}: pool {pool} is closed by its bound plan (conserve) until its reset "
                            f"— {new} for automatic work, not {current}")
        elif wanted == "near_cap":
            when = f" at {verdict['runs_out_at']}" if verdict.get("runs_out_at") else ""
            warnings.append(f"lane {lane}: pool {pool} is used up before its reset{when} — {new}, not {current}")


def _weekly_should_be_used_pct(
    verdict_row: Mapping[str, Any],
    account_row: Mapping[str, Any],
    now: datetime,
) -> float | None:
    """Weekly even-pace target used % shared by /machinery and /subscriptions.

    When a pool has a routing-only model target earlier than its weekly reset
    (e.g. ``deplete_within_hours: 84``) and not a plan/drain deadline, return the
    weekly even-pace expectation rather than the shorter routing target.
    """
    weekly = panel_values.mapping(account_row.get("weekly"))
    pace = panel_values.mapping(account_row.get("pace"))
    reset_dt = subscriptions._moment(weekly.get("resets_at") or verdict_row.get("weekly_resets_at"))
    reset_passed = bool(weekly.get("reset_passed")) or (
        reset_dt is not None and (reset_dt - now).total_seconds() <= 0
    )
    target_dt = subscriptions._moment(verdict_row.get("target_at"))
    target_earlier = (
        reset_dt is not None and not reset_passed and target_dt is not None and target_dt < reset_dt
    )
    plan_deadline = target_earlier and (
        verdict_row.get("target_source") == "plan"
        or target_dt == subscriptions._moment(verdict_row.get("drain_deadline_at"))
    )
    if target_earlier and not plan_deadline:
        if verdict_row.get("window_start_source") == "early_reset":
            return panel_values.number(verdict_row.get("weekly_expected_used_pct"))
        return panel_values.number(pace.get("expected_used_pct"))
    return panel_values.number(verdict_row.get("target_used_pct"))


def _pool_view(
    pool_pace: Mapping[str, Any], in_flight_by_pool: Mapping[str, int | None] | None,
    *, now: datetime | None = None, codex_accounts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Every subscription pool's verdict, actual use against target pace, resets and in-flight count.

    One row per ``subscriptions.POOL_IDS`` pool, AGY's Claude/GPT quota included as its own
    pool. The verdict is :func:`subscriptions.pool_statuses`, the same one the Prometheus
    exporter and the machinery page show. ``used_pct`` is the weekly window's actual use and
    ``target_used_pct`` the share an even burn would have used by now; ``session`` is the
    five-hour window. ``in_flight`` counts active tasks on that account (None when active
    work is not observable); tasks with no recorded account are ``unattributed_in_flight``.
    ``extra_workers`` is how many more workers the pool takes before it is on pace: its
    ``pace_deficit_pct_per_hour`` over the burn one in-flight worker adds now (0 when it is not
    behind, None when the deficit, the burn or the in-flight count is unknown or zero).
    """
    snapshot = panel_values.mapping(pool_pace.get("subscriptions"))
    current_time = now or datetime.now(UTC)
    rows = {
        row.get("account"): row
        for provider in snapshot.get("providers") or [] if isinstance(provider, dict)
        for row in provider.get("accounts") or [] if isinstance(row, dict)
    }
    verdicts = panel_values.mapping(pool_pace.get("pools"))
    pools: dict[str, Any] = {}
    for account, pool in subscriptions.active_pool_ids().items():
        row = panel_values.mapping(rows.get(account))
        weekly = panel_values.mapping(row.get("weekly"))
        session = panel_values.mapping(row.get("session"))
        reading = panel_values.mapping(row.get("reading"))
        fresh = reading.get("status") == "fresh"
        codex_account = panel_values.mapping((codex_accounts or {}).get(pool))
        credits = codex_account.get("reset_credits")
        if credits is None:
            credits = RESET_OBSERVATIONS.read(
                pool, fresh=fresh, stale=reading.get("status") == "stale",
                used=weekly.get("used_pct") if weekly.get("status") == "ok" and not pool.startswith("codex:") else None,
                at=reading.get("read_at"), scheduled=weekly.get("resets_at"), now=current_time,
            )
        pools[pool] = {
            "unspent_headroom": subscriptions._headroom("unknown", "no_reading"),
            **(panel_values.mapping(verdicts.get(pool)) or {"status": "unknown", "pace_reason": "no_account_row"}),
            "used_pct": weekly.get("used_pct") if fresh and weekly.get("status") == "ok" else None,
            "session": {
                "used_pct": session.get("used_pct") if fresh and session.get("status") == "ok" else None,
                "resets_at": session.get("resets_at") if session.get("status") == "ok" else None,
            },
            "in_flight": None if in_flight_by_pool is None else in_flight_by_pool.get(pool, 0),
            "reset_credits": credits,
        }
        pools[pool]["extra_workers"] = _extra_workers(pools[pool])
    fallbacks = dispatch_pace.fallback_siblings(pools, current_time)
    for pool_id, pool_row in pools.items():
        has_fb = fallbacks.get(pool_id, False)
        reserved = dispatch_pace.is_review_reserved(pool_id, pool_row)
        uh = panel_values.mapping(pool_row.get("unspent_headroom"))
        read_at = pool_row.get("meter_read_at")
        reading_status = "stale" if pool_row.get("stale") else ("fresh" if read_at else "unknown")
        v = dispatch_pace.account_verdict(
            pool_row,
            current_time,
            pool=pool_id,
            has_fallback=has_fb,
            reserved_for_reviews=reserved,
            burn_pct_per_hour=uh.get("burn_pct_per_hour"),
            use_row_burn=False,
            read_at=read_at,
            reading_status=reading_status,
            deadline_at=pool_row.get("drain_deadline_at"),
        )
        pool_row.update(
            has_fallback=has_fb,
            reserved_for_reviews=reserved,
            burn_3h_pct_per_hour=v["burn_pct_per_hour"],
            verdict=v["verdict"],
            verdict_label=v["verdict_label"],
            projected_expire_pct=v["projected_expire_pct"],
            held_by_line=v["held_by_line"],
            line_starts_at=v["line_starts_at"],
            full_speed=v["full_speed"],
            required_burn_weekly_pct_per_hour=v["required_burn_pct_per_hour"],
            weekly_expected_used_pct=_weekly_should_be_used_pct(
                pool_row,
                panel_values.mapping(rows.get(next((a for a, p in subscriptions.active_pool_ids().items() if p == pool_id), ""))),
                current_time,
            ),
        )
    return pools


def _extra_workers(row: Mapping[str, Any]) -> int | None:
    """Workers a behind-pace pool can still take at the current per-worker burn (see :func:`_pool_view`).

    Pools configured with ``spend_down: true`` draw down bought credits with no weekly plan pp/h
    pace cap: they return ``None`` (uncapped by plan pace) unless exhausted (``near_cap`` -> 0).
    """
    if row.get("spend_down") is True:
        return 0 if row.get("status") == "near_cap" else None
    deficit = panel_values.number(row.get("pace_deficit_pct_per_hour"))
    burn = panel_values.number(row.get("burn_pct_per_hour"))
    in_flight = row.get("in_flight")
    if deficit is None:
        return None
    if deficit <= 0:
        return 0
    if burn is None or burn <= 0 or not isinstance(in_flight, int) or isinstance(in_flight, bool) or in_flight <= 0:
        return None
    return math.floor(deficit * in_flight / burn)


def _overlay_notebook_lane_usage(
    agents: dict[str, Any],
    *,
    current_time: datetime,
    budgets: dict[str, Any],
) -> tuple[bool, float | None]:
    freshest = get_freshest_lane_usage()
    if freshest is None or freshest.age_s > REPORT_TTL_SECONDS:
        return False, None
    sourced = False
    for row in freshest.lanes:
        if row.get("window") != "weekly":
            continue
        lane = row.get("lane")
        used_pct = row.get("used_pct")
        resets_at = row.get("resets_at")
        if lane not in agents or not isinstance(used_pct, (int, float)) or not isinstance(resets_at, str):
            continue
        cb = agents[lane].get("codexbar") or {}
        if cb.get("weekly_used_pct") is not None:
            continue
        weekly_used = float(used_pct)
        weekly_pace_delta_pct = compute_weekly_pace_delta_pct(
            weekly_used,
            resets_at,
            now=current_time,
        )
        # Status uses the visibility + on-pace rule. The stored delta stays the
        # clamp-style number (unchanged when the window is open).
        pace = compute_usage_pace(weekly_used, resets_at, now=current_time)
        cb_status = _status_from_weekly_used(weekly_used, pace, lane=lane, now=current_time)
        agents[lane]["status_source"] = "weekly_pace"
        agents[lane]["notebook_report"] = {
            "source": "notebook-report",
            "age_s": freshest.age_s,
            "weekly_used_pct": weekly_used,
            "weekly_remaining_pct": max(0.0, min(100.0, 100.0 - weekly_used)),
            "weekly_resets_at": resets_at,
            "weekly_pace_delta_pct": weekly_pace_delta_pct,
            "freshness": "fresh",
        }
        sourced = True
        if lane == "claude":
            agent_config = panel_values.mapping(budgets.get("claude"))
            interactive_config = panel_values.mapping(agent_config.get("interactive"))
            promo_through = _parse_iso_date(interactive_config.get("promo_through"))
            promo_active = bool(promo_through and current_time.date() <= promo_through)
            claude_cap = float(
                interactive_config.get("promo_weekly_cap_usd" if promo_active else "weekly_cap_usd") or 0.0
            )
            agents[lane]["interactive"]["burn_pct_7d"] = weekly_used
            agents[lane]["interactive"]["status"] = cb_status
            agents[lane]["interactive"]["spent_7d_usd"] = (
                _round_money((weekly_used / 100.0) * claude_cap) if claude_cap else None
            )
            agents[lane]["burn_pct_7d"] = weekly_used
            agents[lane]["status"] = cb_status
            agents[lane]["spent_7d_usd"] = agents[lane]["interactive"]["spent_7d_usd"]
            agents[lane]["remaining_pct"] = 100.0 - weekly_used
            agents[lane]["resets_at"] = resets_at
        else:
            agent_config = panel_values.mapping(budgets.get(lane))
            cap = float(agent_config.get("weekly_cap_usd") or 0.0) if agent_config else 0.0
            agents[lane]["burn_pct_7d"] = weekly_used
            agents[lane]["status"] = cb_status
            agents[lane]["spent_7d_usd"] = _round_money((weekly_used / 100.0) * cap) if cap else None
            agents[lane]["remaining_pct"] = 100.0 - weekly_used
            agents[lane]["resets_at"] = resets_at
    return sourced, freshest.age_s


def _api_account_remaining_usd(lane: str, account: dict[str, Any]) -> float | None:
    if lane == "openrouter":
        # Both funding balance and key cap constrain spend; a funded key cannot
        # override an empty account (and a funded account cannot override its cap).
        values = [account.get(key) for key in ("limit_remaining_usd", "account_remaining_usd")]
        known = [
            float(value)
            for value in values
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        ]
        return min(known) if known else None
    if lane == "deepseek" and str(account.get("currency") or "").upper() == "USD":
        total = account.get("total_balance")
        if isinstance(total, (int, float)) and not isinstance(total, bool) and math.isfinite(total):
            return float(total)
    return None


def _api_lane_status_from_account(
    lane: str,
    account: dict[str, Any],
    budgets: dict[str, Any] | None = None,
) -> str:
    probe_state = str(account.get("probe_state") or "").upper()
    age = account.get("age_s")
    if (
        probe_state != "OK"
        or account.get("freshness") != "fresh"
        or not isinstance(age, (int, float))
        or isinstance(age, bool)
        or not math.isfinite(age)
        or not 0 <= age < _api_account_cache_ttl_s()
    ):
        return "unknown"
    if lane == "deepseek" and account.get("is_available") is False:
        return "near_cap"
    remaining = _api_account_remaining_usd(lane, account)
    if remaining is None:
        return "unknown"
    if budgets is None:
        budgets, _ = _load_agent_budgets()
    config = budgets.get(lane) or {}
    if remaining <= 0 or remaining < float(config.get("near_cap_usd", 5.0)):
        return "near_cap"
    if remaining < float(config.get("warm_usd", 20.0)):
        return "warm"
    return "cool"


def _lane_health_record(health: LaneHealthScan | Mapping[str, Any] | None, lane: str) -> dict[str, Any]:
    """Published health for ``lane`` (#9740 A1).

    A typed scan says whether an absent lane was observed idle (healthy) or
    the scan could not run (unknown). A bare record map carries no scan
    outcome, so an absent lane there is unknown too, never filled in as healthy.
    """
    if isinstance(health, LaneHealthScan):
        served = health.health_for(lane)
        if lane == "gemini":
            for key in FORMAL_REVIEW_HEALTH_FIELDS:
                served.pop(key, None)
            served.update(health.formal_review_pools.get(AGY_GEMINI_POOL, {}))
        return served
    record = health.get(lane) if isinstance(health, Mapping) else None
    if isinstance(record, Mapping):
        return dict(record)
    return LaneHealthScan(observed=False, error="no lane-health scan outcome").health_for(lane)


def _health_rank(item: Mapping[str, Any]) -> int:
    """Ranked-view order: established healthy first, unknown next, unhealthy last."""
    raw_health = item.get("health")
    health = raw_health if isinstance(raw_health, Mapping) else {}
    healthy = health.get("healthy")
    if healthy is True:
        return 0
    if healthy is False:
        return 2
    return 1


def _build_api_accounts_payload(
    *,
    fresh: bool = False,
    health_records: LaneHealthScan | dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    refreshed: dict[str, dict[str, Any]] = {}
    if fresh:
        refreshed = refresh_api_account_data(API_LANES)
    accounts: dict[str, dict[str, Any]] = {}
    for lane in API_LANES:
        if lane in refreshed:
            accounts[lane] = dict(refreshed[lane])
        else:
            accounts[lane] = dict(get_api_account_data(lane))
        # API lanes live outside the subscription ``agents`` dict, so their
        # lane-health record must be attached here or prepaid consumers
        # (capacity_pick) never see spawn-phase failures (#8514).
        if accounts[lane].get("auth_error"):
            accounts[lane]["auth_error"] = "provider_error"
        accounts[lane]["health"] = _lane_health_record(health_records, lane)
    return accounts


def _ranked_api_entries(
    api_accounts: dict[str, dict[str, Any]],
    health_records: LaneHealthScan | dict[str, Any],
    in_flight: dict[str, int] | None = None,
    budgets: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    ranked_apis: list[dict[str, Any]] = []
    for lane in API_LANES:
        account = panel_values.mapping(api_accounts.get(lane))
        remaining_usd = _api_account_remaining_usd(lane, account)
        ranked_apis.append(
            {
                "lane": lane,
                "type": "api",
                "status": _api_lane_status_from_account(lane, account, budgets),
                "burn_pct_7d": None,
                "remaining_pct": None,
                "remaining_usd": _round_money(remaining_usd) if remaining_usd is not None else None,
                "resets_at": account.get("limit_reset") if lane == "openrouter" else None,
                "in_flight": None if in_flight is None else in_flight.get(lane, 0),
                "health": _lane_health_record(health_records, lane),
                "probe_state": account.get("probe_state"),
            }
        )
    ranked_apis.sort(
        key=lambda item: (
            item.get("status") == "unknown",
            -(float(item.get("remaining_usd") or -1.0)),
            str(item.get("lane") or ""),
        )
    )
    return ranked_apis


def _compute_dispatch_routing_budget(
    now: datetime | None = None,
    *,
    fresh_codexbar: bool = False,
    refresh_requested: bool | None = None,
    budget_config_path: Path | None = None,
    tasks_dir: Path | None = None,
    project_root: Path | None = None,
    curriculum_root: Path | None = None,
    batch_state_dir: Path | None = None,
    ctx: MonitorContext | None = None,
    task_generation: list[str] | None = None,
    include_subscriptions: bool = False,
) -> dict[str, Any]:
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    today = current_time.date()
    window_start = current_time - timedelta(days=7)
    budgets, warnings = _load_agent_budgets(budget_config_path=budget_config_path)
    # Default to the shared checkout's runtime plane, as the canonical runtime
    # usage reader does: a linked-worktree caller (the curriculum coordinator)
    # must see fleet-wide rate limits and tasks, not its own empty copy (#9517).
    resolved_batch_state = (
        batch_state_dir
        if batch_state_dir is not None
        else state_paths.batch_state_dir(state_root())
    )
    usage_dir = resolved_batch_state / "api_usage"
    runtime_records_7d = _runtime_usage_records_7d(usage_dir=usage_dir)
    extras = _load_budget_extras(budgets)
    reset_hours = extras["reset_imminent_hours"]
    resets_at = _next_weekly_reset(current_time)
    nb_sourced_any = False
    nb_max_age_s: float | None = None

    resolved_tasks_dir = tasks_dir if tasks_dir is not None else (resolved_batch_state / "tasks")
    try:
        health_records = scan_lane_health(resolved_tasks_dir, now=current_time)
    except Exception as exc:  # health is then unknown, never filled in as healthy
        logging.getLogger("state_router").debug("Failed to compute lane health: %s", exc)
        health_records = LaneHealthScan(observed=False, error=f"lane health scan failed: {type(exc).__name__}")

    claude_review_health: dict[str, dict[str, Any]] = {}
    if isinstance(health_records, LaneHealthScan):
        for label in CLAUDE_ACCOUNT_LABELS:
            pool = f"claude:{label}"
            fields = {**health_records.formal_review_pools.get(pool, {}), **health_records.records.get(pool, {})}
            if fields:
                claude_review_health[pool] = fields

    in_flight_by_pool: dict[str, int] = {}
    count_in_flight = _in_flight_by_agent if ctx is None else partial(_in_flight_by_agent, ctx=ctx)
    in_flight_by_agent = count_in_flight(
        resolved_tasks_dir, task_generation=task_generation, by_pool=in_flight_by_pool
    )
    pool_flight = None if in_flight_by_agent is None else in_flight_by_pool
    unattributed_in_flight = None if pool_flight is None else pool_flight.get(_UNATTRIBUTED_POOL, 0)
    api_accounts = _build_api_accounts_payload(fresh=fresh_codexbar, health_records=health_records)
    codex_api_credit = _cached_credit_estimate(
        "codex", resolved_tasks_dir, current_time, codex_api_credit_estimate, _ORIG_CODEX_API_CREDIT_ESTIMATE
    )
    # One row per Google AI plan account: the Neon Gemini API endpoints' credit (opencode --provider gemini-a|b).
    gemini_api_credit = _cached_credit_estimate(
        "gemini", resolved_tasks_dir, current_time, gemini_api_credit_estimates, _ORIG_GEMINI_API_CREDIT_ESTIMATES
    )
    agents: dict[str, Any] = {}
    # Empty config case: unknown statuses, suppressed rec (no confident pick from absent data)
    if not budgets:
        for lane in SUBSCRIPTION_LANES:
            lane_health = _lane_health_record(health_records, lane)
            if lane == "claude":
                agents[lane] = {
                    "interactive": {
                        "spent_7d_usd": None,
                        "weekly_cap_usd": None,
                        "burn_pct_7d": None,
                        "promo_active": False,
                        "status": "unknown",
                    },
                    "agentic_pool": {
                        "spent_cycle_usd": None,
                        "monthly_cap_usd": None,
                        "burn_pct_cycle": None,
                        "active": False,
                        "starts_on": None,
                        "status": "unknown",
                    },
                    "spent_7d_usd": None,
                    "weekly_cap_usd": None,
                    "burn_pct_7d": None,
                    "status": "unknown",
                    "resets_at": resets_at,
                    "health": lane_health,
                }
            else:
                agents[lane] = {
                    "spent_7d_usd": None,
                    "weekly_cap_usd": None,
                    "burn_pct_7d": None,
                    "status": "unknown",
                    "resets_at": resets_at,
                    "health": lane_health,
                }
        rec = {
            "primary_agent_for_code": None,
            "rationale": "Budget config absent; recommendation suppressed (empty snapshot).",
            "warnings": [*warnings, "empty snapshot — use model-assignment + /api/orient"],
        }

        ranked_subs = [
            {
                "lane": lane,
                "type": "subscription",
                "status": "unknown",
                "burn_pct_7d": None,
                "remaining_pct": None,
                "resets_at": resets_at,
                "health": agents[lane]["health"],
            }
            for lane in SUBSCRIPTION_LANES
        ]
        ranked_apis = _ranked_api_entries(api_accounts, health_records, in_flight_by_agent, budgets)
        ranked = ranked_subs + ranked_apis

        ranked.sort(key=_health_rank)

        nb_sourced_any, nb_max_age_s = _overlay_notebook_lane_usage(
            agents,
            current_time=current_time,
            budgets={},
        )
        for lane, agent in agents.items():
            agent["reset_credits"] = _lane_reset_credits(_RESET_POOL_BY_LANE[lane], None, current_time)
        _attach_credit_states(agents, current_time=current_time, snapshot_stale=False, usage_dir=usage_dir)
        _attach_routing_facts(agents, current_time=current_time, snapshot_stale=False, usage_dir=usage_dir)
        if nb_sourced_any:
            ranked_subs = [
                {
                    "lane": lane,
                    "type": "subscription",
                    "status": agents[lane].get("status", "unknown"),
                    "burn_pct_7d": agents[lane].get("burn_pct_7d"),
                    "remaining_pct": agents[lane].get("remaining_pct"),
                    "resets_at": agents[lane].get("resets_at", resets_at),
                    "health": agents[lane]["health"],
                }
                for lane in SUBSCRIPTION_LANES
            ]
            ranked = sorted(ranked_subs + ranked_apis, key=_health_rank)
            rec = _recommend_agent(
                agents,
                warnings,
                current_time=current_time,
                reset_imminent_hours=reset_hours,
                is_stale=False,
                records_loaded=0,
                authoritative_data_available=True,
                in_flight=in_flight_by_agent,
            )

        pool_pace = _pool_pace(current_time, resolved_tasks_dir)
        return {
            "generated_at": _isoformat_z(current_time),
            "agents": agents,
            **({CLAUDE_FORMAL_REVIEW_HEALTH: claude_review_health} if claude_review_health else {}),
            "reset_reserve": load_reset_reserve(now=current_time),
            **({"subscriptions": pool_pace.get("subscriptions")} if include_subscriptions else {}),
            "pools": _pool_view(pool_pace, pool_flight, now=current_time),
            "credit_pools": pool_pace.get("credit_pools") or {},
            "unattributed_in_flight": unattributed_in_flight,
            "api_accounts": api_accounts,
            "codex_api_credit": codex_api_credit,
            "gemini_api_credit": gemini_api_credit,
            "in_flight": in_flight_by_agent,
            "recommendation": rec,
            "diagnostics": {
                "records_loaded": 0,
                "missing_cost_records": 0,
                "window_start": _isoformat_z(window_start),
                "stale": False,
                "data_age_s": None,
                "stale_threshold_s": 900,
                "budget_ledger_empty": True,
                "runtime_data_available": bool(runtime_records_7d),
                "runtime_usage_records_7d": runtime_records_7d,
                "notebook_report_available": nb_sourced_any,
                "notebook_report_max_age_s": nb_max_age_s,
                "usage_sources": {
                    "allotment": "notebook-report" if nb_sourced_any else "codexbar",
                    "burn_rate_limit": "agent_runtime_jsonl",
                },
            },
            "ranked_by_headroom": ranked,
        }

    records = load_cost_records(root=curriculum_root)
    ledger_stale, ledger_age_s = _snapshot_is_stale(current_time, records)
    is_stale = ledger_stale
    data_age_s = ledger_age_s

    missing_cost_records = 0

    claude_config = panel_values.mapping(budgets.get("claude"))
    interactive_config = panel_values.mapping(claude_config.get("interactive"))
    agentic_config = panel_values.mapping(claude_config.get("agentic_pool"))
    promo_through = _parse_iso_date(interactive_config.get("promo_through"))
    promo_active = bool(promo_through and today <= promo_through)
    claude_cap = float(interactive_config.get("promo_weekly_cap_usd" if promo_active else "weekly_cap_usd") or 0.0)
    claude_spent_sum, claude_missing = _sum_agent_spend(records, agent="claude", since=window_start)
    missing_cost_records += claude_missing
    claude_has_cap = claude_cap > 0
    if claude_missing > 0:
        claude_spent: float | None = None
        claude_burn: float | None = None
        claude_status = "unknown"
    else:
        claude_spent = claude_spent_sum
        claude_burn = _burn_pct(claude_spent, claude_cap)
        claude_status = _status_from_burn(claude_burn, has_cap=claude_has_cap)

    starts_on = _parse_iso_date(agentic_config.get("starts_on"))
    agentic_active = bool(starts_on and today >= starts_on)
    agentic_cap = float(agentic_config.get("monthly_cap_usd") or 0.0)
    if agentic_active and starts_on:
        cycle_start = datetime.combine(starts_on, datetime.min.time(), tzinfo=UTC)
        agentic_spent_sum, agentic_missing = _sum_agent_spend(records, agent="claude", since=cycle_start)
        missing_cost_records += agentic_missing
        if agentic_missing > 0:
            agentic_spent = None
            agentic_burn = None
            agentic_status = "unknown"
        else:
            agentic_spent = agentic_spent_sum
            agentic_burn = _burn_pct(agentic_spent, agentic_cap)
            agentic_status = _status_from_burn(agentic_burn, has_cap=(agentic_cap > 0))
    else:
        agentic_spent = None
        agentic_burn = None
        agentic_status = "pre_launch" if agentic_cap > 0 else "unknown"

    # empty snapshot special: force unknown (per AC, not cool when records_loaded==0)
    force_unknown = len(records) == 0
    if force_unknown:
        claude_status = "unknown"
        claude_burn = None
        agentic_spent = None
        agentic_burn = None
        agentic_status = "unknown"

    agents["claude"] = {
        "interactive": {
            "spent_7d_usd": _round_money(claude_spent),
            "weekly_cap_usd": _round_money(claude_cap),
            "burn_pct_7d": claude_burn,
            "promo_active": promo_active,
            "status": claude_status,
        },
        "agentic_pool": {
            "spent_cycle_usd": _round_money(agentic_spent),
            "monthly_cap_usd": _round_money(agentic_cap),
            "burn_pct_cycle": agentic_burn,
            "active": agentic_active,
            "starts_on": starts_on.isoformat() if starts_on else None,
            "status": agentic_status,
        },
        "spent_7d_usd": _round_money(claude_spent),
        "weekly_cap_usd": _round_money(claude_cap),
        "burn_pct_7d": claude_burn,
        "status": claude_status,
        "status_source": "ledger_burn",
        "resets_at": resets_at,
        "remaining_pct": (100.0 - claude_burn) if claude_burn is not None else None,
    }

    for agent in (lane for lane in SUBSCRIPTION_LANES if lane != "claude"):
        agent_config = budgets.get(agent) if isinstance(budgets.get(agent), dict) else {}
        cap = float(agent_config.get("weekly_cap_usd") or 0.0) if agent_config else 0.0
        has_cap = cap > 0
        spent_sum, missing = _sum_agent_spend(records, agent=agent, since=window_start)
        missing_cost_records += missing
        if missing > 0:
            spent: float | None = None
            burn: float | None = None
            st = "unknown"
        else:
            spent = spent_sum
            burn = _burn_pct(spent, cap) if has_cap else None
            st = _status_from_burn(burn, has_cap=has_cap)
            if force_unknown or not has_cap:
                st = "unknown"
                burn = None
        agents[agent] = {
            "spent_7d_usd": _round_money(spent),
            "weekly_cap_usd": _round_money(cap) if has_cap else None,
            "burn_pct_7d": burn,
            "status": st,
            "status_source": "ledger_burn",
            "resets_at": resets_at,
            "remaining_pct": (100.0 - burn) if burn is not None else None,
        }

    # Overlay codexbar data as authoritative
    cb_sourced_any = False
    cb_current_ages: list[float] = []
    cb_ages: dict[str, float] = {}
    cb_freshness: dict[str, str] = {}
    cb_stale_sources: dict[str, float | None] = {}
    cb_had_any_before_notebook = False
    # ``codex`` refreshes account a (stored with ``codex:a``). ``codex:b`` is the other subscription.
    agy_b_configured = agy_accounts_configured()
    refreshed_codexbar = refresh_provider_usage_data(
        (*SUBSCRIPTION_LANES, "codex:b", *((AGY_ACCOUNT_USAGE_KEYS["b"],) if agy_b_configured else ()))
    ) if fresh_codexbar else {}
    # Snapshot every provider probe before capturing the post-probe clock so a refresh
    # (blocking ``fresh_codexbar`` or concurrent background refresh) never stamps
    # ``fetched_at`` later than ``current_time`` (#2552).
    lane_probes = {
        lane: (
            get_cursor_lane_usage()
            if lane == "cursor"
            else refreshed_codexbar.get(lane) or get_provider_usage_data(lane)
        )
        for lane in SUBSCRIPTION_LANES
    }
    codex_b_probe = refreshed_codexbar.get("codex:b") or get_provider_usage_data("codex:b")
    agy_b_probe = (
        (refreshed_codexbar.get(AGY_ACCOUNT_USAGE_KEYS["b"]) or get_provider_usage_data(AGY_ACCOUNT_USAGE_KEYS["b"]))
        if agy_b_configured
        else None
    )
    if now is None:
        current_time = datetime.now(UTC)
        today = current_time.date()

    for lane in SUBSCRIPTION_LANES:
        cb_data = lane_probes[lane]
        credits = _lane_reset_credits(_RESET_POOL_BY_LANE[lane], cb_data, current_time)
        agents[lane]["reset_credits"] = credits
        if isinstance(cb_data, dict):
            cb_data = {**cb_data, "reset_credits": credits}
        source_stale = False
        if isinstance(cb_data, dict):
            freshness = _probe_freshness_label(cb_data)
            age = panel_values.number(cb_data.get("age_s"))
            source_stale = (
                bool(cb_data.get("stale"))
                or freshness in {"stale", "stale_last_good"}
                or (age is not None and age > ROUTING_BUDGET_MAX_AGE_S)
            )
            if source_stale:
                cb_stale_sources[lane] = age
            if age is not None:
                cb_ages[lane] = age
                if age > ROUTING_BUDGET_MAX_AGE_S:
                    agents[lane]["eligible"] = False
            for field in ("credit_balance", "fable_weekly", "claude_gpt_windows"):
                agents[lane][field] = cb_data.get(field)
            agents[lane]["freshness"] = "stale_last_good" if source_stale else freshness
            agents[lane]["age_s"] = age
            # Per-product percents are display-only and Grok-only (#10864); the
            # lane record keeps them even when the credit window is absent.
            if lane == "grok" and isinstance(cb_data.get("product_usage"), list):
                agents[lane]["product_usage"] = cb_data["product_usage"]
            if cb_data.get("error_kind") == "need_login" or cb_data.get("failure_kind") == "need_login":
                agents[lane]["probe_state"] = "NEED_LOGIN"
            cb_freshness[lane] = agents[lane]["freshness"]

        if lane == "cursor" and isinstance(cb_data, dict):
            agents[lane]["login_state"] = cb_data.get("login_state")
            agents[lane]["probe_state"] = cb_data.get("probe_state")
            if isinstance(cb_data.get("provider_windows"), dict):
                agents[lane]["provider_windows"] = cb_data["provider_windows"]
            if cb_data.get("trend"):
                agents[lane]["trend"] = cb_data["trend"]
            if cb_data.get("login_state") == "NEED_LOGIN" or cb_data.get("probe_state") == "NEED_LOGIN":
                agents[lane]["status"] = "need_login"
                agents[lane]["remaining_pct"] = None
                agents[lane]["burn_pct_7d"] = None
                agents[lane]["codexbar"] = {
                    "login_state": "NEED_LOGIN",
                    "probe_state": "NEED_LOGIN",
                    "status": "need_login",
                    "provider_windows": cb_data.get("provider_windows"),
                    "fetched_at": cb_data.get("fetched_at"),
                }
                warnings.append(
                    "lane cursor NEED_LOGIN — operator must authenticate (`agent login`); "
                    "do not silently substitute to agy/codex"
                )
                continue

        capacity_used = _capacity_used_pct(cb_data if isinstance(cb_data, dict) else None)
        if cb_data and capacity_used is not None:
            cb_sourced_any = True
            weekly_used = capacity_used

            cb_status = _status_from_weekly_used(
                weekly_used,
                cb_data,
                lane=lane,
                info={**cb_data, "codexbar": cb_data},
                now=current_time,
                snapshot_stale=source_stale,
                usage_dir=usage_dir,
            )
            agents[lane]["status_source"] = (
                "cursor_auto" if lane == "cursor" and cb_data.get("status") else "weekly_pace"
            )

            if not source_stale and lane in cb_ages:
                cb_current_ages.append(cb_ages[lane])

            # Build codexbar metadata dict (multi-window remaining for Cursor etc.)
            agents[lane]["codexbar"] = {
                "primary_used_pct": cb_data.get("primary_used_pct"),
                "primary_remaining_pct": cb_data.get("primary_remaining_pct"),
                "secondary_used_pct": cb_data.get("secondary_used_pct"),
                "secondary_remaining_pct": cb_data.get("secondary_remaining_pct"),
                "tertiary_used_pct": cb_data.get("tertiary_used_pct"),
                "tertiary_remaining_pct": cb_data.get("tertiary_remaining_pct"),
                "weekly_used_pct": cb_data.get("weekly_used_pct"),
                "weekly_remaining_pct": cb_data.get("weekly_remaining_pct"),
                "windows": cb_data.get("windows"),
                "provider_windows": cb_data.get("provider_windows"),
                "credit_balance": cb_data.get("credit_balance"),
                "reset_credits": cb_data.get("reset_credits"),
                "fable_weekly": cb_data.get("fable_weekly"),
                "claude_gpt_windows": cb_data.get("claude_gpt_windows"),
                "probe_state": cb_data.get("probe_state"),
                "login_state": cb_data.get("login_state"),
                "monthly_cap_usd": cb_data.get("monthly_cap_usd"),
                "monthly_used_usd": cb_data.get("monthly_used_usd"),
                "weekly_resets_at": cb_data.get("weekly_resets_at"),
                "weekly_pace_delta_pct": cb_data.get("weekly_pace_delta_pct"),
                "weekly_expected_pct": cb_data.get("weekly_expected_pct"),
                "will_last_to_reset": cb_data.get("will_last_to_reset"),
                "pace_summary": cb_data.get("pace_summary"),
                "trend": cb_data.get("trend"),
                "headroom_pct": cb_data.get("headroom_pct"),
                "deficit": cb_data.get("deficit"),
                "stale": source_stale,
                "freshness": cb_freshness[lane],
                "age_s": cb_data.get("age_s"),
                "fetched_at": cb_data.get("fetched_at"),
                "failure_kind": cb_data.get("failure_kind"),
                "last_failure_at": cb_data.get("last_failure_at"),
                "last_failure_code": cb_data.get("last_failure_code"),
                "source": cb_data.get("source"),
            }
            if isinstance(cb_data.get("provider_windows"), dict):
                agents[lane]["provider_windows"] = cb_data["provider_windows"]

            # Update authoritative keys in agents
            if lane == "claude":
                agents[lane]["interactive"]["burn_pct_7d"] = weekly_used
                agents[lane]["interactive"]["status"] = cb_status
                agents[lane]["interactive"]["spent_7d_usd"] = (
                    _round_money((weekly_used / 100.0) * claude_cap) if claude_cap else None
                )
                agents[lane]["burn_pct_7d"] = weekly_used
                agents[lane]["status"] = cb_status
                agents[lane]["spent_7d_usd"] = agents[lane]["interactive"]["spent_7d_usd"]
                agents[lane]["remaining_pct"] = 100.0 - weekly_used
                if cb_data.get("weekly_resets_at"):
                    agents[lane]["resets_at"] = cb_data["weekly_resets_at"]

                # Check agentic pool overlay
                m_cap = cb_data.get("monthly_cap_usd")
                m_used = cb_data.get("monthly_used_usd")
                if m_cap is not None and m_used is not None:
                    agents[lane]["agentic_pool"]["monthly_cap_usd"] = m_cap
                    agents[lane]["agentic_pool"]["spent_cycle_usd"] = m_used
                    pool_burn = _burn_pct(m_used, m_cap)
                    agents[lane]["agentic_pool"]["burn_pct_cycle"] = pool_burn
                    agents[lane]["agentic_pool"]["status"] = _status_from_burn(pool_burn, has_cap=(m_cap > 0))
            else:
                agent_config = budgets.get(lane) if isinstance(budgets.get(lane), dict) else {}
                cap = float(agent_config.get("weekly_cap_usd") or 0.0) if agent_config else 0.0
                agents[lane]["burn_pct_7d"] = weekly_used
                agents[lane]["status"] = (
                    cb_data.get("status") if lane == "cursor" and cb_data.get("status") else cb_status
                )
                agents[lane]["spent_7d_usd"] = _round_money((weekly_used / 100.0) * cap) if cap else None
                agents[lane]["remaining_pct"] = 100.0 - weekly_used
                if cb_data.get("weekly_resets_at"):
                    agents[lane]["resets_at"] = cb_data["weekly_resets_at"]

        elif lane == "cursor" and isinstance(cb_data, dict) and cb_data.get("probe_state") == "NEED_PROBE":
            agents[lane]["provider_windows"] = cb_data.get("provider_windows")
            agents[lane]["probe_state"] = "NEED_PROBE"
            agents[lane]["codexbar"] = {
                "probe_state": "NEED_PROBE",
                "provider_windows": cb_data.get("provider_windows"),
                "auth_error": "provider_error" if cb_data.get("auth_error") else None,
                "error_kind": cb_data.get("error_kind"),
                "fetched_at": cb_data.get("fetched_at"),
                "status": "unknown",
            }
        else:
            # CodexBar capacity is unavailable (missing binary, timeout, non-zero exit, malformed JSON, unparseable schema, provider error, or fallback).
            # Retain ledger-derived burn_pct_7d/remaining_pct/status if available (or "unknown" if no cap/records).
            # Do NOT overwrite agents[lane]["status"] to "unavailable", which creates a contradictory
            # status vs health ("healthy: True, status: unavailable").
            err_kind = (cb_data.get("error_kind") if isinstance(cb_data, dict) else None) or "unavailable"
            err_code = cb_data.get("error_code") if isinstance(cb_data, dict) else None
            agents[lane]["codexbar"] = {
                "primary_used_pct": None,
                "primary_remaining_pct": None,
                "secondary_used_pct": None,
                "secondary_remaining_pct": None,
                "tertiary_used_pct": None,
                "tertiary_remaining_pct": None,
                "weekly_used_pct": None,
                "weekly_remaining_pct": None,
                "windows": None,
                "monthly_cap_usd": None,
                "monthly_used_usd": None,
                "weekly_resets_at": None,
                "weekly_pace_delta_pct": None,
                "weekly_expected_pct": None,
                "will_last_to_reset": None,
                "pace_summary": None,
                "stale": source_stale,
                "freshness": cb_freshness.get(lane, "unavailable"),
                "age_s": cb_data.get("age_s") if isinstance(cb_data, dict) else None,
                "fetched_at": cb_data.get("fetched_at") if isinstance(cb_data, dict) else None,
                "status": "unavailable",
                "auth_error": "provider_error",
                "error_kind": err_kind,
                "error_code": err_code,
                "failure_kind": cb_data.get("failure_kind", err_kind) if isinstance(cb_data, dict) else err_kind,
                "last_failure_at": cb_data.get("last_failure_at") if isinstance(cb_data, dict) else None,
                "last_failure_code": cb_data.get("last_failure_code", err_code)
                if isinstance(cb_data, dict)
                else err_code,
            }

    cb_had_any_before_notebook = cb_sourced_any
    nb_sourced_any, nb_max_age_s = _overlay_notebook_lane_usage(
        agents,
        current_time=current_time,
        budgets=budgets,
    )
    if nb_sourced_any:
        cb_sourced_any = True
        if nb_max_age_s is not None:
            cb_current_ages.append(nb_max_age_s)

    # Hybrid overlay: agent-runtime JSONL burn (rate-limits / outcomes).
    # CodexBar remains authoritative for subscription allotment %; this layer
    # surfaces reactive 429/burn so a dashboard-green lane that is actively
    # rate-limiting still demotes in ranking and warnings.
    runtime_sourced_any = False
    fleet_burn_any = False
    usage_dir_stamps = (
        _scan_usage_dir_stamps(usage_dir)
        if summarize_fleet_burn is _ORIG_SUMMARIZE_FLEET_BURN
        else None
    )
    burn_now_ts = current_time.timestamp() if now is not None else None
    for lane in SUBSCRIPTION_LANES:
        if lane not in agents:
            continue
        try:
            fleet_burn = _cached_fleet_burn(
                lane,
                usage_dir,
                now_ts=burn_now_ts,
                explicit_now=now is not None,
                dir_stamps=usage_dir_stamps,
            )
        except Exception as exc:
            logging.getLogger("state_router").debug("fleet burn failed for %s: %s", lane, exc)
            fleet_burn = {"source": "agent_runtime_jsonl", "agent": lane, "windows": {}}
        agents[lane]["fleet_burn"] = fleet_burn
        if _fleet_burn_has_activity(fleet_burn):
            fleet_burn_any = True
            # Native/CodexBar miss must not hide an authenticated Cursor lane
            # that we are already dispatching (CF #7359).
            if (
                lane == "cursor"
                and agents[lane].get("login_state") == "authenticated"
                and agents[lane].get("probe_state") != "NEED_LOGIN"
                and agents[lane].get("status") in (None, "unknown", "unavailable")
            ):
                agents[lane]["status"] = "cool"
        try:
            runtime = summarize_lane_runtime(lane, usage_dir=usage_dir)
        except Exception as exc:  # never break routing-budget on telemetry I/O
            logging.getLogger("state_router").warning("lane runtime summary failed for %s", lane, exc_info=exc)
            # Unreadable telemetry: outcome counts are unknown, never measured zeros (#9740 F5).
            runtime = {
                "source": "agent_runtime_jsonl",
                "window_s": 300,
                "ok": None,
                "error": None,
                "rate_limited": None,
                "timeout": None,
                "other": None,
                "total": None,
                "last_outcome_at": None,
                "last_rate_limited_at": None,
                "models_rate_limited": [],
                "headroom_blocked": False,
                "headroom_reason": "",
                "summary_error": "runtime_summary_failed",
            }
        agents[lane]["runtime"] = runtime
        if runtime.get("total"):
            runtime_sourced_any = True
        if runtime.get("headroom_blocked"):
            reason = runtime.get("headroom_reason") or "recent rate_limited cluster"
            warnings.append(
                f"lane {lane} runtime headroom blocked ({reason}) — "
                f"prefer another seat even if CodexBar window looks free"
            )
            # Soft demote: never invent allotment %, but mark status at least hot
            # when the account meter still looks cool/warm.
            current = agents[lane].get("status")
            if current in {None, "cool", "warm", "unknown"}:
                agents[lane]["status"] = "hot"
            if lane == "claude":
                interactive = agents[lane].get("interactive")
                if isinstance(interactive, dict) and interactive.get("status") in {
                    None,
                    "cool",
                    "warm",
                    "unknown",
                }:
                    interactive["status"] = "hot"
        elif int(runtime.get("rate_limited") or 0) > 0:
            warnings.append(
                f"lane {lane} saw {runtime['rate_limited']} rate_limited outcome(s) "
                f"in last {runtime.get('window_s', 300)}s (agent JSONL; allotment still from CodexBar)"
            )

    if cb_sourced_any:
        # A stale provider does not date the whole snapshot. Its peers retain
        # their own freshness, including independent per-account pool readings.
        is_stale = bool(cb_stale_sources) and not cb_current_ages
        data_age_s = min(cb_current_ages) if cb_current_ages else max(cb_ages.values(), default=None)

    # Honest availability: the 5-minute reactive window can be quiet while
    # the 7-day runtime usage log has rows.
    runtime_data_available = runtime_sourced_any or bool(runtime_records_7d)
    if not records and runtime_records_7d:
        warnings.append(
            f"USD cost ledger empty (records_loaded=0) but runtime usage has "
            f"{runtime_records_7d} record(s) in 7d — ledger burn unavailable, "
            f"the runtime usage log has rows but this ledger does not"
        )

    if is_stale:
        warnings.append(
            "generatedAt/data age >15min — advisory downgraded to stale, verify manually (never hard block)"
        )

    pool_pace = _pool_pace(current_time, resolved_tasks_dir)
    # Build warnings for any lane in deficit (authoritative or fallback)
    for lane in SUBSCRIPTION_LANES:
        if lane in agents:
            _attach_pool_pace(lane, agents[lane], pool_pace)
            deficit = credit_lane.pace_deficit_state(
                lane,
                agents[lane],
                now=current_time,
                snapshot_stale=is_stale or lane in cb_stale_sources,
                usage_dir=usage_dir,
            )
            agents[lane]["pace_deficit"] = deficit
            if deficit["status"] is not None:
                agents[lane]["status"] = deficit["status"]
                if lane == "claude":
                    agents[lane]["interactive"]["status"] = deficit["status"]
            if agents[lane].get("status") in {"cool", "warm", "hot"} and credit_lane.plan_window_exhausted(
                lane, agents[lane]
            ):
                # #9740 F1: the owner's tightest plan window (weekly, 5-hour or Auto) is at or below
                # the credit-lane threshold: near_cap, as every consumer reads it.
                remaining, source = credit_lane.plan_remaining_reading(agents[lane])
                agents[lane]["status"] = "near_cap"
                if lane == "claude":
                    agents[lane]["interactive"]["status"] = "near_cap"
                warnings.append(f"lane {lane} plan window {source} at {remaining:g}% remaining — near_cap")
            cb = agents[lane].get("codexbar")
            if cb:
                is_in_deficit = deficit["uncovered"] is True or (
                    cb.get("weekly_used_pct") is not None
                    and cb.get("weekly_used_pct") >= credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT
                )
                pace_sum = cb.get("pace_summary") or f"{cb.get('weekly_used_pct')}% used"
            else:
                # Fallback to local ledger logic
                status = agents[lane].get("status") or agents[lane].get("interactive", {}).get("status")
                is_in_deficit = status in {"hot", "near_cap"}
                burn_pct = agents[lane].get("burn_pct_7d") or agents[lane].get("interactive", {}).get("burn_pct_7d")
                pace_sum = f"burn pct {burn_pct}%" if burn_pct is not None else "unknown"

            if deficit["covered_by"]:
                warnings.append(f"lane {lane}: {deficit['reason']} ({pace_sum})")
            if is_in_deficit:
                # Deficit is a plan-period pace signal. Quote the short/primary
                # window too — but only call it "5h" when that window is ≤5h.
                # Cursor primary is Total (billing cycle), not a 5h window.
                primary_pct = cb.get("primary_used_pct") if cb else None
                primary_mins = None
                if cb:
                    primary_mins = ((cb.get("windows") or {}).get("primary") or {}).get("window_minutes")
                if primary_pct is not None:
                    if lane == "cursor":
                        auto_pct = cb.get("secondary_used_pct")
                        api_pct = cb.get("tertiary_used_pct")
                        provider_windows = (
                            cb.get("provider_windows") if isinstance(cb.get("provider_windows"), dict) else {}
                        )
                        if isinstance(provider_windows.get("auto"), dict):
                            auto_pct = provider_windows["auto"].get("used_pct", auto_pct)
                        if isinstance(provider_windows.get("api"), dict):
                            api_pct = provider_windows["api"].get("used_pct", api_pct)
                        short_bit = f"Auto {auto_pct:.0f}% used" + (
                            f", API {api_pct:.0f}%" if api_pct is not None else ""
                        )
                    elif primary_mins is None or int(primary_mins) <= 300:
                        # Claude/Codex primary is the ≤5h window; mocks may omit minutes.
                        short_bit = f"5h window {primary_pct:.0f}% used, {100 - primary_pct:.0f}% reserve"
                    else:
                        short_bit = f"primary window {primary_pct:.0f}% used, {100 - primary_pct:.0f}% reserve"
                    warnings.append(f"lane {lane} is in deficit ({pace_sum}; weekly-pace signal — {short_bit})")
                else:
                    warnings.append(f"lane {lane} is in deficit ({pace_sum})")

            if (
                lane == "cursor"
                and cb
                and cb.get("tertiary_used_pct") is not None
                and float(cb["tertiary_used_pct"]) >= credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT
            ):
                warnings.append(
                    "lane cursor API/on-demand allotment near empty "
                    f"({cb['tertiary_used_pct']:.0f}% used); "
                    "included Total/Auto still from CodexBar — prefer Auto/Composer, not API"
                )

    _apply_pool_pace(agents, pool_pace, warnings)

    # Legacy Claude Interactive warning
    if "claude" in agents:
        claude_burn_pct = agents["claude"]["interactive"]["burn_pct_7d"]
        if not force_unknown and agents["claude"]["interactive"]["status"] in {"hot", "near_cap"}:
            warnings.append(
                f"claude.interactive at {_format_pct(claude_burn_pct)}% — consider --agent codex for next mechanical fix"
            )

    starts_in_days = _days_until(today, starts_on)
    if starts_in_days is not None and 0 <= starts_in_days <= 14:
        warnings.append(f"agentic_pool launches in {starts_in_days} days")
    promo_days = _days_until(today, promo_through)
    if promo_days is not None and 0 <= promo_days <= 14:
        warnings.append(
            f"promo expires in {promo_days} days; +50% bonus capacity ends {promo_through.isoformat() if promo_through else ''}"
        )

    # Map health information to all subscription lanes in the agents dict
    for lane in SUBSCRIPTION_LANES:
        agents[lane]["health"] = _lane_health_record(health_records, lane)

    _attach_credit_states(agents, current_time=current_time, snapshot_stale=is_stale, usage_dir=usage_dir)
    _attach_routing_facts(agents, current_time=current_time, snapshot_stale=is_stale, usage_dir=usage_dir)
    recommendation_agents = {lane: dict(info) for lane, info in agents.items()}
    codex_info = agents.get("codex", {})
    reset_reserve = load_reset_reserve(now=current_time, codex_info=codex_info)
    # The reserve ranks Codex first only over capacity the owner verifies (#9740): a reserve whose
    # resets the owner does not count as covering the deficit (e.g. they expire before run-out)
    # never outvotes the owner's AVOID.
    reserve_relaxes_codex = codex_is_threatened(codex_info) and codex_reset_reserve_eligible(
        reset_reserve,
        codex_info,
        owner_capacity=credit_lane.routing_facts(
            "codex",
            codex_info,
            model=None,
            snapshot_metadata={"stale": is_stale},
            now=current_time,
            usage_dir=usage_dir,
        ).capacity,
        now=current_time,
        snapshot_stale=is_stale,
    )
    if reserve_relaxes_codex:
        # Apply the reserve only to this recommendation calculation. The
        # projected agent telemetry continues to show the provider's actual
        # status and deficit signal.
        recommendation_agents["codex"]["status"] = "warm"
        if isinstance(recommendation_agents["codex"].get("interactive"), dict):
            recommendation_agents["codex"]["interactive"] = {
                **recommendation_agents["codex"]["interactive"],
                "status": "warm",
            }
        warnings.append(
            f"Codex reset reserve active ({reset_reserve['remaining_resets']} confirmed reset(s) remaining); "
            "fresh provider windows and runtime headroom checks passed"
        )

    rec = _recommend_agent(
        recommendation_agents,
        warnings,
        current_time=current_time,
        reset_imminent_hours=reset_hours,
        is_stale=is_stale,
        records_loaded=len(records),
        authoritative_data_available=cb_sourced_any or fleet_burn_any,
        in_flight=in_flight_by_agent,
        usage_dir=usage_dir,
    )
    if reserve_relaxes_codex:
        rec["primary_agent_for_code"] = "codex"
        rec["rationale"] = (
            "Operator-confirmed Codex reset reserve permits the GPT-6.2 Sol code lane; "
            "provider windows, runtime headroom, and lane health were freshly verified."
        )

    # Build ranked view: subscription meters by projected surplus per hour to reset
    # (falling back to remaining headroom / low burn when forecasts are stale/missing),
    # merging verified Grok+Cursor into one meter with summed in-flight; API stays separate.
    merged_gc = credit_lane.grok_cursor_bindings_verified(agents.get("grok"), agents.get("cursor"))
    ranked_subs = []
    sub_forecasts: dict[str, dict[str, Any]] = {}
    for lane in SUBSCRIPTION_LANES:
        if merged_gc and lane == "grok":
            continue
        if merged_gc and lane == "cursor":
            a = credit_lane.merge_grok_cursor_record(agents["grok"], agents["cursor"])
            flight = (
                None
                if in_flight_by_agent is None
                else credit_lane.sum_in_flight(
                    in_flight_by_agent.get("cursor", 0), in_flight_by_agent.get("grok", 0)
                )
            )
        else:
            a = agents.get(lane, {})
            flight = None if in_flight_by_agent is None else in_flight_by_agent.get(lane, 0)
        sub_forecasts[lane] = credit_lane.pace_forecast(
            a, snapshot_metadata={"stale": is_stale}, now=current_time
        )
        ranked_subs.append(
            {
                "lane": lane,
                "type": "subscription",
                "status": a.get("status", "unknown"),
                "burn_pct_7d": a.get("burn_pct_7d"),
                "remaining_pct": a.get("remaining_pct"),
                "resets_at": a.get("resets_at"),
                "in_flight": flight,
                "health": a.get("health") or _lane_health_record(None, lane),
            }
        )
    active_ranked_subs = [
        item
        for item in ranked_subs
        if item["status"] not in ("unknown", "unavailable", "near_cap", "need_login")
        and item.get("remaining_pct") is not None
    ]
    use_sub_pace = bool(active_ranked_subs) and all(
        sub_forecasts[str(item["lane"])].get("available") for item in active_ranked_subs
    )
    if use_sub_pace:
        ranked_subs.sort(
            key=lambda x: (
                x["status"] in ("unknown", "unavailable"),
                x["status"] in ("near_cap", "need_login"),
                x["status"] == "hot",
                not sub_forecasts[str(x["lane"])].get("available"),
                -float(sub_forecasts[str(x["lane"])]["projected_surplus_per_hour"])
                if isinstance(sub_forecasts[str(x["lane"])].get("projected_surplus_per_hour"), (int, float))
                else 0.0,
                x.get("burn_pct_7d") if isinstance(x.get("burn_pct_7d"), (int, float)) else 999.0,
            )
        )
    else:
        ranked_subs.sort(
            key=lambda x: (
                x["status"] in ("unknown", "unavailable"),
                x.get("burn_pct_7d") if isinstance(x.get("burn_pct_7d"), (int, float)) else 999.0,
            )
        )

    ranked_apis = _ranked_api_entries(api_accounts, health_records, in_flight_by_agent, budgets)
    # per one design note treat absent as full, but AC requires status unknown NOT cool for ranked view
    ranked = ranked_subs + ranked_apis

    # Apply health demotion: unknown health after established healthy, unhealthy last
    ranked.sort(key=_health_rank)

    # Runtime headroom-blocked subscription lanes sink after healthy free seats
    # (still above API-unknown if already ranked, but after non-blocked subs).
    def _runtime_blocked(item: dict[str, Any]) -> bool:
        lane = item.get("lane")
        if not lane or item.get("type") != "subscription":
            return False
        runtime = agents.get(str(lane), {}).get("runtime") or {}
        return bool(runtime.get("headroom_blocked"))

    free_ranked = [x for x in ranked if not _runtime_blocked(x)]
    blocked_ranked = [x for x in ranked if _runtime_blocked(x)]
    ranked = free_ranked + blocked_ranked

    codex_accounts, b_missing = _codex_subscription_rows(
        agents,
        budgets=budgets,
        records=records,
        window_start=window_start,
        resets_at=resets_at,
        current_time=current_time,
        usage_dir=usage_dir,
        in_flight=in_flight_by_agent,
        fresh_probe=codex_b_probe,
        probe_supplied=True,
        is_stale=is_stale,
        project_root=project_root,
        account_a_reserve=reset_reserve,
    )
    missing_cost_records += b_missing
    rec_warnings = rec.get("warnings")
    codex_b = {"codex:b": codex_accounts["codex:b"]}
    _apply_pool_pace(codex_b, pool_pace, rec_warnings if isinstance(rec_warnings, list) else warnings)
    _attach_routing_facts(codex_b, current_time=current_time, snapshot_stale=is_stale, usage_dir=usage_dir)
    agy_accounts = _agy_account_rows(
        current_time=current_time,
        usage_dir=usage_dir,
        is_stale=is_stale,
        in_flight=pool_flight,
        fresh_probe=agy_b_probe,
        probe_supplied=True,
        formal_review=(
            health_records.formal_review_pools.get(AGY_ACCOUNT_POOLS["b"])
            if isinstance(health_records, LaneHealthScan) else None
        ),
    )

    return {
        "generated_at": _isoformat_z(current_time),
        "agents": agents,
        "codex_accounts": codex_accounts,
        **({CLAUDE_FORMAL_REVIEW_HEALTH: claude_review_health} if claude_review_health else {}),
        # Only while the fleet has two AGY accounts (agy_accounts.json): account a stays agents.gemini.
        **({"agy_accounts": agy_accounts} if agy_accounts is not None else {}),
        "reset_reserve": reset_reserve,
        **({"subscriptions": pool_pace.get("subscriptions")} if include_subscriptions else {}),
        "pools": _pool_view(pool_pace, pool_flight, now=current_time, codex_accounts=codex_accounts),
        "credit_pools": pool_pace.get("credit_pools") or {},
        "unattributed_in_flight": unattributed_in_flight,
        "api_accounts": api_accounts,
        "codex_api_credit": codex_api_credit,
        "gemini_api_credit": gemini_api_credit,
        "in_flight": in_flight_by_agent,
        "recommendation": rec,
        "diagnostics": {
            "records_loaded": len(records),
            "missing_cost_records": missing_cost_records,
            "window_start": _isoformat_z(window_start),
            "stale": is_stale,
            "data_age_s": data_age_s,
            "stale_threshold_s": 900,
            "reset_imminent_hours": reset_hours,
            "codexbar_data_available": cb_sourced_any,
            "codexbar_freshness": cb_freshness,
            "codexbar_max_age_s": max(cb_ages.values(), default=None),
            **({"codexbar_stale_sources": cb_stale_sources} if cb_stale_sources else {}),
            "fresh_codexbar_requested": (fresh_codexbar if refresh_requested is None else refresh_requested),
            "fresh_codexbar_blocking": fresh_codexbar,
            "runtime_data_available": runtime_data_available,
            "runtime_usage_records_7d": runtime_records_7d,
            "budget_ledger_empty": len(records) == 0,
            "usage_sources": {
                "allotment": (
                    "codexbar+notebook-report"
                    if nb_sourced_any and cb_had_any_before_notebook
                    else "notebook-report"
                    if nb_sourced_any
                    else "codexbar+cursor_native"
                    if agents.get("cursor", {}).get("probe_state") == "healthy"
                    else "codexbar"
                ),
                "burn_rate_limit": "agent_runtime_jsonl",
                "fleet_burn": "agent_runtime_jsonl",
            },
            "fleet_burn_available": fleet_burn_any,
            "notebook_report_available": nb_sourced_any,
            "notebook_report_max_age_s": nb_max_age_s,
        },
        "ranked_by_headroom": ranked,
    }


_CODEXBAR_PUBLIC_FIELDS = (
    "primary_used_pct",
    "primary_remaining_pct",
    "secondary_used_pct",
    "secondary_remaining_pct",
    "tertiary_used_pct",
    "tertiary_remaining_pct",
    "weekly_used_pct",
    "weekly_remaining_pct",
    "windows",
    "provider_windows",
    "credit_balance",
    "reset_credits",
    "weekly_resets_at",
    "weekly_pace_delta_pct",
    "weekly_expected_pct",
    "will_last_to_reset",
    "pace_summary",
    "stale",
    "freshness",
    "age_s",
    "fetched_at",
    "failure_kind",
    "last_failure_at",
    "last_failure_code",
    "source",
)

_ROUTING_FAILURE_KINDS = frozenset({
    "account_unavailable", "fetch_error", "malformed_json", "need_login", "provider",
    "rate_limit", "timeout", "token_rejected", "unavailable", "unparseable_schema", "unsupported",
})


# Ledger labels for Codex account b. An unlabelled row stays on account a.
_CODEX_B_LEDGER = frozenset({"b-sub", "b", "codex:b"})


def _as_mapping(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _ledger_codex_account(record: object) -> str:
    """``b-sub`` when the cost row names account b; otherwise account a."""
    raw = getattr(record, "codex_account", None)
    return "b-sub" if isinstance(raw, str) and raw in _CODEX_B_LEDGER else "sub"


def _spend_row_counts(record: object, agent: str, codex_account: str | None) -> bool:
    """Whether this cost row belongs on the requested lane and Codex account."""
    if _agent_key(getattr(record, "agent", None)) != agent:
        return False
    if agent != "codex":
        return True
    wanted = "b-sub" if codex_account in _CODEX_B_LEDGER else "sub"
    return _ledger_codex_account(record) == wanted


def _in_flight_agent_key(agent: str, task: dict[str, Any], tasks_dir: Path | None) -> str:
    """``codex:b`` for a b-sub task. Every other seat keeps its agent name."""
    if agent == "codex" and _task_codex_account(task, tasks_dir) == "b-sub":
        return "codex:b"
    return agent


# The pool key of an active task whose subscription account was not recorded.
_UNATTRIBUTED_POOL = "unattributed"
# Codex account labels (``codex_accounts``, aliases included) and their pool; an omitted
# label is the default subscription (a). API-key labels draw no subscription pool.
_CODEX_ACCOUNT_POOLS: dict[str | None, str | None] = {
    None: "codex:a", "sub": "codex:a", "a-sub": "codex:a", "b-sub": "codex:b", "b": "codex:b", "codex:b": "codex:b",
    "api": None, "a-api": None, "b-api": None,
}


def _in_flight_pool_key(agent: str, task: dict[str, Any], tasks_dir: Path | None) -> str | None:
    """The subscription pool (``subscriptions.POOL_IDS``) one active task draws, else None.

    The lane counts above keep one key per seat, so ``claude`` sums both Claude
    accounts and ``codex`` is account a only. A Claude task counts on the account it
    recorded; a task with no recorded subscription account is ``unattributed``, never
    counted on the default account. An AGY task draws the Claude/GPT quota for a
    ``claude-``/``gpt-`` model and the Gemini quota otherwise, the same split admission
    meters (``dispatch_admission``). API-key and non-subscription seats have no pool.
    An unknown Codex label is ``unattributed`` too.
    """
    if agent == "claude":
        account = task.get("claude_account")
        if not isinstance(account, str):
            return _UNATTRIBUTED_POOL
        if account in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
            return f"claude:{account}"
        return None if account in CLAUDE_API_KEY_ACCOUNT_LABELS else _UNATTRIBUTED_POOL
    if agent == "codex":
        raw = task.get("codex_account")
        if raw is None and tasks_dir is not None and isinstance(task.get("task_id"), str):
            raw = _task_file_codex_account(tasks_dir, task["task_id"])
        if raw is not None and not isinstance(raw, str):
            return _UNATTRIBUTED_POOL
        return _CODEX_ACCOUNT_POOLS.get(raw, _UNATTRIBUTED_POOL)
    if agent in {"agy", "gemini"}:
        model = task.get("model")
        raw = task.get("agy_account")
        if raw is None and tasks_dir is not None and isinstance(task.get("task_id"), str):
            raw = _task_file_field(tasks_dir, task["task_id"], "agy_account")
        # Account b's own pools; an absent label is account a, as on every single-account record.
        return agy_pool("b" if raw == "b" else "a", model)
    if agent in {"grok", "cursor"}:
        return "grok"
    return None


def _task_codex_account(task: dict[str, Any], tasks_dir: Path | None) -> str:
    """Account of one active Codex task. The summary omits the field, so read the task file."""
    raw = task.get("codex_account")
    if raw is None and tasks_dir is not None:
        task_id = task.get("task_id")
        if isinstance(task_id, str):
            raw = _task_file_codex_account(tasks_dir, task_id)
    return "b-sub" if isinstance(raw, str) and raw in _CODEX_B_LEDGER else "sub"


def _task_file_codex_account(tasks_dir: Path, task_id: str) -> object:
    return _task_file_field(tasks_dir, task_id, "codex_account")


def _task_file_field(tasks_dir: Path, task_id: str, field: str) -> object:
    if not task_id or task_id in {".", ".."} or "/" in task_id or "\\" in task_id:
        return None
    path = tasks_dir / f"{task_id}.json"
    try:
        resolved = path.resolve()
        root = tasks_dir.resolve()
    except OSError:
        return None
    if resolved.parent != root or not resolved.is_file():
        return None
    try:
        payload = read_monitor_task(resolved, tasks_dir=tasks_dir, retain=False)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload.get(field)


def _codex_account_cap(budgets: dict[str, Any], account: str) -> float:
    """Weekly dollar cap for one Codex subscription. Account b uses its own entry."""
    config = _as_mapping(budgets.get("codex"))
    if account == "b-sub":
        row = _as_mapping(_as_mapping(config.get("accounts")).get("b"))
        raw = row.get("weekly_cap_usd")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            return float(raw)
    raw = config.get("weekly_cap_usd")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 0.0


def _codex_account_probe_row(
    probe: dict[str, Any] | None,
    *,
    label: str,
    spent: float | None,
    cap: float,
    resets_at: str,
    current_time: datetime,
    usage_dir: Path | None,
    is_stale: bool,
    in_flight: int | None,
) -> dict[str, Any]:
    """One Codex subscription's pace and ledger. ``label`` is ``sub`` or ``b-sub``."""
    has_cap = cap > 0
    burn = _burn_pct(spent, cap) if has_cap else None
    status = _status_from_burn(burn, has_cap=has_cap)
    if not has_cap or spent is None:
        status = "unknown"
        burn = None
    source = "ledger_burn"
    row: dict[str, Any] = {
        "codex_account": label,
        "spent_7d_usd": _round_money(spent),
        "weekly_cap_usd": _round_money(cap) if has_cap else None,
        "burn_pct_7d": burn,
        "status": status,
        "status_source": source,
        "resets_at": resets_at,
        "remaining_pct": (100.0 - burn) if burn is not None else None,
        "in_flight": in_flight,
        "reset_credits": _lane_reset_credits("codex:b", probe, current_time),
    }
    if not isinstance(probe, dict):
        return row
    probe = {**probe, "reset_credits": row["reset_credits"]}
    used = _capacity_used_pct(probe)
    if used is not None:
        row["status"] = _status_from_weekly_used(
            used,
            probe,
            lane="codex:b" if label == "b-sub" else "codex",
            info={**probe, "codexbar": probe},
            now=current_time,
            snapshot_stale=bool(probe.get("stale")) or is_stale,
            usage_dir=usage_dir,
        )
        row["burn_pct_7d"] = used
        row["remaining_pct"] = 100.0 - used
        row["status_source"] = "weekly_pace"
    if probe.get("weekly_resets_at"):
        row["resets_at"] = probe["weekly_resets_at"]
    row["codexbar"] = {key: probe.get(key) for key in _CODEXBAR_PUBLIC_FIELDS}
    row["freshness"] = probe.get("freshness", "unavailable")
    row["age_s"] = probe.get("age_s")
    row["stale"] = bool(probe.get("stale"))
    row["credit_balance"] = probe.get("credit_balance")
    return row


def _codex_subscription_rows(
    agents: dict[str, Any],
    *,
    budgets: dict[str, Any],
    records: list[CostRecord],
    window_start: datetime,
    resets_at: str,
    current_time: datetime,
    usage_dir: Path | None,
    in_flight: dict[str, int] | None,
    fresh_probe: dict[str, Any] | None,
    is_stale: bool,
    project_root: Path | None,
    account_a_reserve: dict[str, Any],
    probe_supplied: bool = False,
) -> tuple[dict[str, Any], int]:
    """``codex:a`` mirrors account a (the ``codex`` key). ``codex:b`` is account b's own row.

    Account b's numbers are not written onto ``agents.codex``.
    """
    a_count = None if in_flight is None else in_flight.get("codex", 0)
    a_row = {
        **agents.get("codex", {}),
        "codex_account": "sub",
        "in_flight": a_count,
        "reset_reserve": account_a_reserve,
    }
    b_spent, b_missing = _sum_agent_spend(records, agent="codex", since=window_start, codex_account="b-sub")
    if probe_supplied:
        probe = fresh_probe if isinstance(fresh_probe, dict) else None
    else:
        probe = fresh_probe if isinstance(fresh_probe, dict) else get_provider_usage_data("codex:b")
    b_count = None if in_flight is None else in_flight.get("codex:b", 0)
    b_row = _codex_account_probe_row(
        probe if isinstance(probe, dict) else None,
        label="b-sub",
        spent=None if b_missing > 0 else b_spent,
        cap=_codex_account_cap(budgets, "b-sub"),
        resets_at=resets_at,
        current_time=current_time,
        usage_dir=usage_dir,
        is_stale=is_stale,
        in_flight=b_count,
    )
    try:
        b_row["runtime"] = summarize_lane_runtime("codex", usage_dir=usage_dir, codex_account="b-sub")
    except Exception as exc:  # telemetry must not drop the account row
        logging.getLogger("state_router").debug("account b runtime summary failed: %s", exc)
        b_row["runtime"] = {"source": "agent_runtime_jsonl", "headroom_blocked": None, "codex_account": "b-sub"}
    # The seat health record is account a's. Copying it would mark b avoid when a failed.
    runtime = b_row.get("runtime")
    if isinstance(runtime, dict) and runtime.get("headroom_blocked") and b_row.get("status") in {None, "cool", "warm", "unknown"}:
        b_row["status"] = "hot"
    _attach_credit_states({"codex:b": b_row}, current_time=current_time, snapshot_stale=is_stale, usage_dir=usage_dir)
    b_row["reset_reserve"] = load_reset_reserve(now=current_time, codex_info=b_row, account="b-sub")
    return {"codex:a": a_row, "codex:b": b_row}, b_missing


def _agy_account_rows(
    *,
    current_time: datetime,
    usage_dir: Path | None,
    is_stale: bool,
    in_flight: Mapping[str, int | None] | None,
    fresh_probe: dict[str, Any] | None,
    formal_review: Mapping[str, bool | int] | None = None,
    probe_supplied: bool = False,
) -> dict[str, Any] | None:
    """AGY account b's Gemini and Claude/GPT rows, keyed by their pools; None while the fleet has one AGY account.

    ``formal_review`` is account b's own Gemini formal-review streak (:func:`scan_lane_health`), published as the
    Gemini row's ``health`` as ``agents.gemini.health`` carries account a's (#2356 AC-04); absent, the row has none.

    Account a keeps ``agents.gemini``. Account b's numbers come only from its own ``/usage`` probe
    (``gemini:b``, run on its own home); a missing or failed probe leaves the rows unknown, never a's. The
    Claude/GPT row reads that probe's ``claude_gpt_windows`` (:func:`_agy_claude_gpt_reading`), never its Gemini group.
    """
    if not agy_accounts_configured():
        return None
    if probe_supplied:
        probe = fresh_probe if isinstance(fresh_probe, dict) else None
    else:
        probe = fresh_probe if isinstance(fresh_probe, dict) else get_provider_usage_data(AGY_ACCOUNT_USAGE_KEYS["b"])

    def row_of(pool: str, reading: dict[str, Any] | None, lane: str) -> dict[str, Any]:
        row: dict[str, Any] = {
            "agy_account": "b",
            "status": "unknown",
            "status_source": "weekly_pace",
            "resets_at": None,
            "remaining_pct": None,
            "burn_pct_7d": None,
            "in_flight": None if in_flight is None else in_flight.get(pool, 0),
            "freshness": "unavailable",
            "age_s": None,
            "stale": False,
        }
        if reading is None:
            return row
        used = _capacity_used_pct(reading)
        snapshot_stale = bool(reading.get("stale")) or is_stale
        if used is not None:
            row["status"] = _status_from_weekly_used(
                used, reading, lane=lane, info={**reading, "codexbar": reading},
                now=current_time, snapshot_stale=snapshot_stale, usage_dir=usage_dir,
            )
            row["burn_pct_7d"] = used
            row["remaining_pct"] = 100.0 - used
        row["resets_at"] = reading.get("weekly_resets_at")
        row["codexbar"] = {key: reading.get(key) for key in _CODEXBAR_PUBLIC_FIELDS}
        if "claude_gpt_windows" in reading:
            row["claude_gpt_windows"] = row["codexbar"]["claude_gpt_windows"] = reading["claude_gpt_windows"]
        row["freshness"] = reading.get("freshness", "unavailable")
        row["age_s"] = reading.get("age_s")
        row["stale"] = bool(reading.get("stale"))
        if reading.get("error_kind") == "need_login" or reading.get("failure_kind") == "need_login":
            row["probe_state"] = "NEED_LOGIN"
        return row

    gemini = probe if isinstance(probe, dict) else None
    claude = _agy_claude_gpt_reading(probe) if isinstance(probe, dict) else None
    gemini_row = row_of(AGY_ACCOUNT_POOLS["b"], gemini, AGY_ACCOUNT_USAGE_KEYS["b"])
    if formal_review:
        gemini_row["health"] = dict(formal_review)
    return {
        AGY_ACCOUNT_POOLS["b"]: gemini_row,
        AGY_CLAUDE_GPT_POOLS["b"]: row_of(AGY_CLAUDE_GPT_POOLS["b"], claude, AGY_CLAUDE_GPT_LANES["b"]),
    }


# The reading fields that describe the probe itself, not one quota group's windows.
_PROBE_STATE_FIELDS = ("stale", "freshness", "age_s", "fetched_at", "failure_kind", "last_failure_at",
                       "last_failure_code", "source", "error_kind")


def _agy_claude_gpt_reading(probe: Mapping[str, Any]) -> dict[str, Any]:
    """An AGY ``/usage`` reading's Claude/GPT quota group as a reading of its own.

    The five-hour window is primary, the weekly window secondary and weekly; the probe's freshness carries over.
    A window the probe did not report stays None: Gemini's numbers never stand in for it.
    """
    raw = probe.get("claude_gpt_windows")
    windows = {key: raw[key] for key in ("five_hour", "weekly")
               if isinstance(raw, Mapping) and isinstance(raw.get(key), Mapping)}
    five, weekly = windows.get("five_hour", {}), windows.get("weekly", {})
    reading = {key: probe.get(key) for key in _PROBE_STATE_FIELDS}
    reading.update(
        primary_used_pct=five.get("used_pct"), primary_remaining_pct=five.get("remaining_pct"),
        secondary_used_pct=weekly.get("used_pct"), secondary_remaining_pct=weekly.get("remaining_pct"),
        weekly_used_pct=weekly.get("used_pct"), weekly_remaining_pct=weekly.get("remaining_pct"),
        weekly_resets_at=weekly.get("resets_at"), claude_gpt_windows=windows or None,
    )
    return reading


def compute_routing_budget(
    now: datetime | None = None,
    *,
    transport: Literal["dispatch", "acp"] = "dispatch",
    fresh_codexbar: bool = False,
    refresh_requested: bool | None = None,
    budget_config_path: Path | None = None,
    tasks_dir: Path | None = None,
    project_root: Path | None = None,
    curriculum_root: Path | None = None,
    batch_state_dir: Path | None = None,
    ctx: MonitorContext | None = None,
    task_generation: list[str] | None = None,
    include_subscriptions: bool = False,
) -> dict[str, Any]:
    """Budget recommendations for native dispatch or ordinary ACP asks.

    ACP compatibility never changes native dispatch health. ACP requests run
    bounded version/help probes, not provider prompts, and exclude incompatible
    or unknown routes even when every participant is unavailable.
    When supplied, ``task_generation`` receives the observed in-flight scan's
    generation so HTTP caches can validate the counts without changing the payload.
    The HTTP caller also retains the subscription snapshot for public projection.
    """
    if transport not in {"dispatch", "acp"}:
        raise ValueError("transport must be dispatch or acp")
    budget = _compute_dispatch_routing_budget(
        now,
        fresh_codexbar=fresh_codexbar,
        refresh_requested=refresh_requested,
        budget_config_path=budget_config_path,
        tasks_dir=tasks_dir,
        project_root=project_root,
        curriculum_root=curriculum_root,
        batch_state_dir=batch_state_dir,
        ctx=ctx,
        task_generation=task_generation,
        include_subscriptions=include_subscriptions,
    )
    budget["transport"] = transport
    # Per-account view (#10630): additive. ``agents.claude`` stays the
    # default-account lane; routing decisions read these rows only through
    # ``scripts.fleet.claude_account_lane`` for a named account (#10619). The
    # endpoint re-reads them on every serve (``_with_live_claude_accounts``).
    budget.update(claude_account_routing_fields())
    if transport == "dispatch":
        return budget

    return _apply_acp_health(budget, now, project_root, batch_state_dir, budget_config_path)


def _apply_acp_health(
    budget: dict[str, Any], now: datetime | None, project_root: Path | None, batch_state_dir: Path | None,
    budget_config_path: Path | None,
) -> dict[str, Any]:
    """Apply the transport-specific probes only to ACP's private copy."""
    dispatch_codex = budget["agents"].get("codex")
    dispatch_stale = budget.get("diagnostics", {}).get("stale", False)
    reserve_relaxes_codex = codex_is_threatened(dispatch_codex) and codex_reset_reserve_eligible(
        budget.get("reset_reserve", {}),
        dispatch_codex,
        owner_capacity=credit_lane.routing_facts(
            "codex",
            dispatch_codex,
            model=None,
            snapshot_metadata={"stale": dispatch_stale},
            now=now,
            usage_dir=batch_state_dir / "api_usage" if batch_state_dir is not None else None,
        ).capacity,
        now=now,
        snapshot_stale=dispatch_stale,
    )
    health = probe_acp_health(product_root(project_root))
    warnings = list(budget["recommendation"].get("warnings", []))
    prepaid_budgets, _ = _load_agent_budgets(budget_config_path)
    for lane in health:
        if lane not in budget["agents"]:
            account = budget.get("api_accounts", {}).get(lane)
            status = _api_lane_status_from_account(lane, account, prepaid_budgets) if account else "unknown"
            budget["agents"][lane] = {"status": status}
    for lane, info in budget["agents"].items():
        info["dispatch_health"] = info.get("health")
        info["health"] = health.get(
            lane,
            {
                "healthy": False,
                "eligible": False,
                "scope": "acp_cli_compatibility",
                "failure_code": "acp_route_unregistered",
            },
        )
        info["eligible"] = info["health"].get("eligible") is True
        if not info["eligible"]:
            warnings.append(f"ACP lane {lane} excluded: {info['health']['failure_code']}")
    diagnostics = budget["diagnostics"]
    _attach_routing_facts(
        budget["agents"],
        current_time=now,
        snapshot_stale=bool(diagnostics.get("stale")),
        usage_dir=batch_state_dir / "api_usage" if batch_state_dir is not None else None,
    )
    budget["recommendation"] = _recommend_agent(
        budget["agents"],
        warnings,
        current_time=now,
        records_loaded=diagnostics.get("records_loaded", 0),
        authoritative_data_available=bool(
            diagnostics.get("codexbar_data_available")
            or diagnostics.get("notebook_report_available")
            or diagnostics.get("fleet_burn_available")
        ),
        reset_imminent_hours=diagnostics.get("reset_imminent_hours", 6),
        in_flight=budget.get("in_flight"),
        is_stale=diagnostics.get("stale", False),
    )
    if reserve_relaxes_codex and budget["agents"].get("codex", {}).get("eligible") is True:
        budget["recommendation"]["primary_agent_for_code"] = "codex"
        budget["recommendation"]["rationale"] = (
            "Operator-confirmed Codex reset reserve permits the GPT-6.2 Sol code lane; "
            "provider windows, runtime headroom, and ACP compatibility were freshly verified."
        )
    primary = budget["recommendation"]["primary_agent_for_code"]
    if primary and budget["agents"].get(primary, {}).get("eligible") is not True:
        budget["recommendation"]["primary_agent_for_code"] = None
        budget["recommendation"]["rationale"] = "No eligible ACP lane; native/inline fallback is not an ACP route."
    budget["ranked_by_headroom"] = [
        {**row, "health": budget["agents"][row["lane"]]["health"]}
        for row in budget["ranked_by_headroom"]
        if budget["agents"].get(row.get("lane"), {}).get("eligible") is True
    ]
    ranked_lanes = {row["lane"] for row in budget["ranked_by_headroom"]}
    budget["ranked_by_headroom"].extend(
        {"lane": lane, "status": info.get("status", "unknown"), "health": info["health"]}
        for lane, info in budget["agents"].items()
        if info["eligible"] and lane not in ranked_lanes
    )
    return budget


def _with_live_codex_failures(payload: dict[str, Any]) -> dict[str, Any]:
    """Recheck account eligibility against the Monitor's in-memory probe records."""
    accounts = _as_mapping(payload.get("codex_accounts"))
    if not accounts:
        return payload

    served_accounts = dict(accounts)
    agents = _as_mapping(payload.get("agents"))
    no_failure_record = object()
    for key in subscription_usage.CODEX_ACCOUNT_USAGE_KEYS.values():
        row = _as_mapping(accounts.get(key))
        if not row:
            continue
        # Read the same key as the budget builder. Both account-a aliases
        # share a producer. The canonical lane is the first one it updates.
        provider = "codex" if key == "codex:a" else key
        had_success = provider in subscription_usage._last_good_data
        # Read one failure record. The usage projection fills missing fields
        # with nulls, which would make a partial failure look like success.
        latest_failure = subscription_usage._last_failure_data.get(provider, no_failure_record)
        failure = _as_mapping(latest_failure)
        failure_at = panel_values.timestamp(failure.get("last_failure_at"))
        if failure_at is not None and "T" not in failure_at:
            failure_at = None
        kind = None
        if latest_failure is not no_failure_record:
            kind = panel_values.choice(
                failure.get("failure_kind"), _ROUTING_FAILURE_KINDS, "provider" if failure_at else "unavailable",
            )
        elif not had_success:
            kind = "unavailable"
        fields = {"last_failure_at": failure_at, "failure_kind": kind}
        served_row = {**row, "codexbar": {**_as_mapping(row.get("codexbar")), **fields}}
        if kind is not None:
            served_row["eligible"] = False
        served_accounts[key] = served_row

        if key == "codex:a" and (legacy := _as_mapping(agents.get("codex"))):
            payload["agents"] = {
                **agents, "codex": {**legacy, "codexbar": {**_as_mapping(legacy.get("codexbar")), **fields}},
            }
    payload["codex_accounts"] = served_accounts
    return payload


def _aged_routing_budget(
    payload: object,
    age_s: float,
    *,
    claude_fields: dict[str, Any] | None = None,
) -> object:
    """Publish the real ages of a stored routing snapshot and its sources.

    The snapshot expires once none of its contributing readings are within
    the age bound. Individual provider and pool readings can expire sooner.
    Per-account Claude rows are read live.
    """
    if not isinstance(payload, dict):
        return payload
    served = _with_live_codex_failures(
        {**payload, **(claude_account_routing_fields() if claude_fields is None else claude_fields)}
    )
    codex_api = panel_values.mapping(served.get("codex_api_credit"))
    if codex_api.get("age_s") is not None:
        served["codex_api_credit"] = {**codex_api, "age_s": age_s}
    diagnostics = payload.get("diagnostics")
    threshold = ROUTING_BUDGET_MAX_AGE_S
    reported_age = age_s
    if isinstance(diagnostics, dict):
        diagnostics = dict(diagnostics)
        if isinstance(diagnostics.get("stale_threshold_s"), (int, float)):
            threshold = float(diagnostics["stale_threshold_s"])
        prior = diagnostics.get("data_age_s")
        extra = float(prior) if isinstance(prior, (int, float)) else 0.0
        reported_age = extra + age_s
        diagnostics["data_age_s"] = round(reported_age, 1)
        diagnostics["stale"] = bool(diagnostics.get("stale")) or reported_age > threshold
        served["diagnostics"] = diagnostics
    gemini_api = panel_values.mapping(served.get("gemini_api_credit"))
    if gemini_api:
        served["gemini_api_credit"] = {
            account: _served_gemini_api_row(row, age_s, stale=age_s > threshold) for account, row in gemini_api.items()
        }
    if "pool_burn" in payload:
        served["pool_burn"] = pool_burn_attribution.aged(payload["pool_burn"], age_s)
    pool_age = _age_pool_view(served, age_s)
    if isinstance(diagnostics, dict) and "codexbar_freshness" in diagnostics:
        _age_codexbar_sources(served, diagnostics, elapsed_s=age_s, threshold=threshold)
    if isinstance(diagnostics, dict) and diagnostics["stale"] and pool_age is not None and age_s <= threshold:
        # Account meters can still be current when the generic lane inputs
        # have expired. Keep the pool view usable to the watcher and exporter.
        diagnostics["stale"] = False
        diagnostics["data_age_s"] = round(pool_age, 1)
    served["preferred_claude_account"], served["preferred_claude_account_reason"] = _preferred_claude_account(served)
    if reported_age <= threshold:
        return served
    return _withdraw_routing_authorization(
        served, withdraw_pools=age_s > threshold or not isinstance(served.get("subscriptions"), dict),
    )


def _served_gemini_api_row(row: object, age_s: float, *, stale: bool) -> object:
    """A stored Gemini API credit row as served now: never credit left once its validity ended or it went stale.

    The estimate was computed when the snapshot was; the UTC day may have passed ``valid_until`` since.
    """
    if not isinstance(row, dict) or row.get("age_s") is None:
        return row
    served = {**row, "age_s": age_s}
    valid_until = row.get("valid_until")
    try:
        ended = not isinstance(valid_until, str) or datetime.now(UTC).date() > date.fromisoformat(valid_until)
    except ValueError:
        ended = True
    if ended:
        served.update(balance_probe_state="credit_validity_ended", status="unknown", estimated_remaining_usd=None)
    elif stale:
        served.update(freshness="stale", status="unknown", estimated_remaining_usd=None)
    return served


def _age_codexbar_sources(
    served: dict[str, Any], diagnostics: dict[str, Any], *, elapsed_s: float, threshold: float,
) -> None:
    """Retire an expired provider reading without withdrawing its peers."""
    freshness = dict(_as_mapping(diagnostics.get("codexbar_freshness")))
    stale_sources = dict(_as_mapping(diagnostics.get("codexbar_stale_sources")))
    agents = _as_mapping(served.get("agents"))
    merged_grok_cursor = credit_lane.grok_cursor_bindings_verified(agents.get("grok"), agents.get("cursor"))
    for section in ("agents", "codex_accounts", "agy_accounts"):
        rows = dict(_as_mapping(served.get(section)))
        for lane, value in rows.items():
            row = _as_mapping(value)
            native = _as_mapping(row.get("codexbar"))
            age = panel_values.number(row.get("age_s", native.get("age_s")))
            source = "codex" if lane == "codex:a" else lane
            stale = source in stale_sources or bool(native.get("stale")) or row.get("freshness") in {
                "stale", "stale_last_good",
            }
            if age is not None:
                age += elapsed_s
                stale = stale or age > threshold
                age = round(age, 1)
            if stale:
                stale_sources[source] = age
                if source in freshness:
                    freshness[source] = "stale_last_good"
                row = {**row, "eligible": False, "freshness": "stale_last_good"}
                if row.get("status") != "need_login":
                    row["status"] = "unknown"
                if isinstance(row.get("interactive"), dict):
                    row["interactive"] = {**row["interactive"], "status": "unknown"}
            if native:
                row = {**row, "age_s": age, "codexbar": {**native, "age_s": age, "stale": stale}}
            rows[lane] = row
        if rows:
            served[section] = rows
    if stale_sources:
        diagnostics["codexbar_stale_sources"] = stale_sources
        diagnostics["codexbar_freshness"] = freshness
        recommendation = _as_mapping(served.get("recommendation"))
        primary = recommendation.get("primary_agent_for_code")
        if (
            primary in stale_sources
            or (primary == "agy" and "gemini" in stale_sources)
            or (primary == "cursor" and merged_grok_cursor and "grok" in stale_sources)
        ):
            served["recommendation"] = {**recommendation, "primary_agent_for_code": None}


# Why ``preferred_claude_account`` names an account or none (#2216): the unpinned dispatch pick's reason.
PREFERRED_CLAUDE_REASONS = dispatch_pace.CHOICE_REASONS | frozenset({
    "none_behind_pace", "pace_unknown", "no_paced_route",
    "budget_stale", "budget_malformed", "budget_unreadable", "default_account_refused",
})


def _preferred_claude_account(payload: Mapping[str, Any]) -> tuple[str | None, str]:
    """The Claude account an unpinned dispatch takes now, and why (#2216).

    The dispatcher's own rule (:func:`lu_machinery.dispatcher.pool_pace.choose`) on the served
    pools, never a used-up or closed (``conserve``) pool. When no account is behind pace the dispatcher keeps its default account,
    and this names none, with the reason. Display only: dispatch admission still decides.
    """
    try:
        default, _ = resolve_dispatch_claude_account(None)
    except ClaudeAccountRefused:
        return None, "default_account_refused"
    record = dispatch_pace.choose("claude", default, payload, lambda _label: None)
    reason = str(record.get("reason") or "").split(":", 1)[0]
    chosen = record.get("chosen") if record.get("source") == "pace" else None
    return chosen, reason


def _age_pool_view(served: dict[str, Any], age_s: float) -> float | None:
    """Re-derive the stored pool view from the stored snapshot aged by ``age_s``.

    The re-derivation reads the inputs ``_pool_pace`` computed with: the drain plans, the pace
    file (each pool's dispatch ``route`` and reset model) and the process's readings. Without
    the pace file every served pool would lose its route, and the unpinned dispatch pick that
    reads this view would find no paced account (#2216).

    A reading that crosses the stale bound while the snapshot is served becomes a stale
    pool row, as the aged ``subscriptions`` copy in the same response says; each routing
    record's ``pool_pace`` copy takes the same ``stale`` flag. In-flight counts are the
    snapshot's own observation and are kept. Return the age of the most recent
    pool reading with a weekly value, when one is still fresh.
    """
    snapshot, pools = served.get("subscriptions"), served.get("pools")
    if not isinstance(snapshot, dict) or not isinstance(pools, dict):
        return None
    try:
        aged = subscriptions.age_snapshot(snapshot, age_s)
        generated_at = subscriptions._moment(snapshot.get("generated_at") or served.get("generated_at"))
        now = generated_at + timedelta(seconds=age_s) if generated_at else None
        verdicts = subscriptions.pool_statuses(
            aged, plans=snapshot.get("_drain_plans", {}), now=now, config=snapshot.get("_pace_config"),
            readings=subscriptions.READINGS,
        )
    except Exception as exc:  # a malformed stored snapshot leaves no pool view, never an unaged one
        logging.getLogger("state_router").warning("pool view not aged: %s", type(exc).__name__)
        served["pools"] = _withdrawn_pools(pools)
        return None
    flight = {pool: panel_values.mapping(row).get("in_flight") for pool, row in pools.items()}
    served["pools"] = _pool_view(
        {"pools": verdicts, "subscriptions": aged}, flight, now=now or datetime.now(UTC),
        codex_accounts=panel_values.mapping(served.get("codex_accounts")),
    )
    for section in ("agents", "codex_accounts"):
        records = served.get(section)
        if not isinstance(records, dict):
            continue
        aged_records = dict(records)
        for lane, record in records.items():
            copy = panel_values.mapping(record).get("pool_pace")
            verdict = panel_values.mapping(verdicts.get(str(panel_values.mapping(copy).get("pool"))))
            if isinstance(copy, dict) and verdict:
                updated = {**record, "pool_pace": {"pool": copy["pool"], **verdict}}
                if isinstance(record.get("interactive"), dict):
                    updated["interactive"] = dict(record["interactive"])
                _apply_pool_pace({lane: updated}, {
                    "pools": verdicts, "source": panel_values.mapping(
                        panel_values.mapping(snapshot.get("sources")).get("usage_cache")
                    ).get("status"),
                }, [])
                aged_records[lane] = updated
        served[section] = aged_records
    ages = (
        panel_values.number(row["reading"].get("age_s"))
        for provider in aged["providers"] for row in provider["accounts"]
        if row["reading"]["status"] == "fresh" and panel_values.mapping(row.get("weekly")).get("status") == "ok"
    )
    return min((age for age in ages if age is not None), default=None)


def _withdrawn_pools(pools: Mapping[str, Any]) -> dict[str, Any]:
    """Every pool row as ``unknown`` and stale: a snapshot past the threshold authorizes no pool."""
    return {
        pool: {**panel_values.mapping(row), "status": "unknown", "stale": True, "target_verdict": "unknown",
               "spend_allowed": False, "used_pct": None, "required_burn_pct_per_hour": None,
               "credit_balance": None, "extra_workers": None,
               "unspent_headroom": subscriptions._headroom("unknown", "stale"),
               "projected_left_at_target_pct": None, "burn_pct_per_hour": None}
        for pool, row in pools.items()
    }


def _withdraw_routing_authorization(payload: dict[str, Any], *, withdraw_pools: bool = True) -> dict[str, Any]:
    """Clear a lane choice on a snapshot that is too old to act on."""
    recommendation = payload.get("recommendation")
    if isinstance(recommendation, dict):
        recommendation = dict(recommendation)
        recommendation["primary_agent_for_code"] = None
        warnings = list(recommendation.get("warnings") or [])
        note = "snapshot older than the stale threshold; recommendation withdrawn"
        if note not in warnings:
            warnings.append(note)
        recommendation["warnings"] = warnings
        recommendation["rationale"] = "Snapshot is past the stale threshold and cannot authorize a lane."
        payload["recommendation"] = recommendation
    agents = payload.get("agents")
    if isinstance(agents, dict):
        rewritten: dict[str, Any] = {}
        for lane, info in agents.items():
            if not isinstance(info, dict):
                rewritten[str(lane)] = info
                continue
            info = dict(info)
            if "eligible" in info:
                info["eligible"] = False
            if "status" in info:
                info["status"] = "unknown"
            health = info.get("health")
            if isinstance(health, dict) and "eligible" in health:
                health = dict(health)
                health["eligible"] = False
                info["health"] = health
            rewritten[str(lane)] = info
        payload["agents"] = rewritten
    if isinstance(payload.get("ranked_by_headroom"), list):
        payload["ranked_by_headroom"] = []
    if withdraw_pools and isinstance(payload.get("pools"), dict):
        payload["pools"] = _withdrawn_pools(payload["pools"])
    if withdraw_pools and payload.get("preferred_claude_account") is not None:
        payload["preferred_claude_account"] = None
    if withdraw_pools and "preferred_claude_account_reason" in payload:
        payload["preferred_claude_account_reason"] = "budget_stale"
    return payload


def _with_live_lane_errors(
    payload: dict[str, Any], tasks_dir: Path, cache_key: str, observed: _RoutingBudgetGeneration,
) -> dict[str, Any]:
    """Serve this snapshot's failure scan and refresh it off-loop without renewing its age."""
    if not isinstance(payload, dict) or not isinstance(payload.get("agents"), dict):
        return payload
    # Only snapshots displaying a failure need a second read. Healthy warm
    # reads retain the cheap cache path; new failures arrive with the refresh.
    if not any(
        isinstance(info, dict)
        and isinstance(info.get("health"), dict)
        and (info["health"].get("last_error") or info["health"].get("error"))
        for info in payload["agents"].values()
    ):
        return payload

    def _scan() -> LaneHealthScan:
        observed.last_error_check_at = state_helpers._ttl_clock()
        try:
            health = scan_lane_health(tasks_dir)
        except Exception as exc:
            health = LaneHealthScan(observed=False, error=f"lane health scan failed: {type(exc).__name__}")
        if not isinstance(health, LaneHealthScan):
            health = LaneHealthScan(observed=False, error="lane health scan returned an invalid result")
        observed.lane_errors = health
        return health

    # Error text can change in place without a directory-token change. Start
    # one off-loop scan without making a warm read wait for a worker.
    health_key = f"{cache_key}:lane-errors"
    # A completed or late scan belongs only to the snapshot that started it.
    # The shared scheduler key coalesces work, never supplies an older result.
    health = observed.lane_errors
    if state_helpers._ttl_clock() - observed.last_error_check_at >= ROUTING_BUDGET_TASK_CHECK_INTERVAL_S:
        schedule_cache_refresh(health_key, 0.0, _scan)
    if health is None:
        return payload
    agents = {}
    for lane, info in payload["agents"].items():
        if isinstance(info, dict) and isinstance(info.get("health"), dict):
            latest = health.health_for(lane)
            fields = {key: latest[key] for key in ("last_error", "error") if key in latest}
            previous = {key: value for key, value in info["health"].items() if key not in {"last_error", "error"}}
            info = {**info, "health": {**previous, **fields}}
        agents[lane] = info
    return {**payload, "agents": agents}


# ==================== ENDPOINTS ====================


def _tasks_content_token(tasks_dir: Path) -> str:
    """Generation for every task JSON file, matching the locked task scan."""
    try:
        directory = os.stat(tasks_dir)
    except OSError:
        return "missing"
    try:
        return delegate_api.task_inventory_token(tasks_dir, directory.st_mtime_ns)
    except OSError:
        return f"unreadable:{directory.st_mtime_ns}"


@dataclass
class _RoutingBudgetGeneration:
    content_token: str | None
    directory_token: str
    started_at: float
    restored: bool = False
    invalidated: threading.Event = field(default_factory=threading.Event)
    lane_errors: LaneHealthScan | None = None
    last_inventory_check_at: float = float("-inf")
    last_error_check_at: float = float("-inf")


def _routing_budget_snapshot_path(ctx: MonitorContext) -> Path:
    return state_paths.routing_budget_dir(ctx.roots.state_root) / "dispatch-snapshot-v1.json"


def _persist_routing_budget(ctx: MonitorContext, value: dict[str, Any]) -> None:
    """Save the completed default budget, retaining the inputs needed to age it."""
    if not value.get("generated_at"):
        return
    path = _routing_budget_snapshot_path(ctx)
    try:
        # Named Claude account rows are always revalidated and read live at serve time.
        snapshot = {key: item for key, item in value.items() if key != "claude_accounts"}
        encoded = json.dumps(snapshot, allow_nan=False).encode("utf-8")
        if len(encoded) > _ROUTING_BUDGET_SNAPSHOT_MAX_BYTES:
            raise ValueError("snapshot exceeds size limit")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except (OSError, TypeError, ValueError) as exc:
        logging.getLogger("state_router").warning("Routing-budget snapshot write failed: %s", type(exc).__name__)


def _restore_routing_budget(ctx: MonitorContext, key: str) -> bool:
    """Seed a restart from the private snapshot without renewing its observation time."""
    try:
        fd = os.open(_routing_budget_snapshot_path(ctx), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False
            encoded = handle.read(_ROUTING_BUDGET_SNAPSHOT_MAX_BYTES + 1)
        if len(encoded) > _ROUTING_BUDGET_SNAPSHOT_MAX_BYTES:
            return False
        value = json_depth.loads(encoded, max_depth=32)
        if not isinstance(value, dict) or value.get("transport") != "dispatch":
            return False
        generated_at = subscriptions._moment(value.get("generated_at"))
        if generated_at is None or not all(isinstance(value.get(field), dict) for field in ("agents", "diagnostics")):
            return False
        age_s = (datetime.now(UTC) - generated_at).total_seconds()
        if age_s < 0:
            return False
        if isinstance(snapshot := value.get("subscriptions"), dict):
            subscriptions.age_snapshot(snapshot, 0)  # validate the structure consumed by the HTTP projection
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False
    observed = _RoutingBudgetGeneration(None, "", state_helpers._ttl_clock() - age_s, restored=True)
    observed.invalidated.set()
    cache_set(key, (observed, value))
    return True


def _pool_burn(budget: dict[str, Any], tasks_dir: Path) -> dict[str, Any]:
    """Burn and its causes for the budget just built (#2955). A failure leaves them unknown, never breaks routing."""
    try:
        return pool_burn_attribution.collect(
            budget, tasks_dir, lambda agent, record: _in_flight_pool_key(agent, record, None))
    except Exception as exc:
        logging.getLogger("state_router").warning("pool burn not collected: %s", type(exc).__name__)
        return {}


def stored_pool_burn(ctx: MonitorContext) -> dict[str, Any]:
    """The last routing budget's pool burn at its real age, for the exporter; empty before the first build."""
    stored = cache_get_stored(_ctx_cache_key(ctx, "routing-budget", "dispatch", 0))
    if stored is None:
        return {}
    observed, value = cast(tuple[_RoutingBudgetGeneration, dict[str, Any]], stored[0])
    return pool_burn_attribution.aged(value.get("pool_burn"), state_helpers._ttl_clock() - observed.started_at)


def _routing_budget_compute(
    ctx: MonitorContext, transport: Literal["dispatch", "acp"], refresh_requested: bool
) -> Callable[[], tuple[_RoutingBudgetGeneration, dict[str, Any]]]:
    """The cache compute for one routing-budget key, shared by the route and the startup warmup."""
    tasks_dir = ctx.roots.batch_state_dir / "tasks"

    def _load(transport_name: Literal["dispatch", "acp"]) -> tuple[float, str, list[str], dict[str, Any]]:
        started_at = state_helpers._ttl_clock()
        directory_token = delegate_api._dir_token(tasks_dir)
        generation: list[str] = []
        value = compute_routing_budget(
            transport=transport_name,
            fresh_codexbar=False,
            refresh_requested=refresh_requested,
            budget_config_path=machinery_path("config/agent_budgets.yaml"),
            tasks_dir=tasks_dir,
            project_root=ctx.roots.project_root,
            curriculum_root=ctx.roots.curriculum_root,
            batch_state_dir=ctx.roots.batch_state_dir,
            ctx=ctx,
            task_generation=generation,
            include_subscriptions=True,
        )
        # An ACP ask never reads burn.
        if transport_name == "dispatch" and (burn := _pool_burn(value, tasks_dir)).get("pools"):
            value["pool_burn"] = burn
        return started_at, directory_token, generation, value

    def _compute() -> tuple[_RoutingBudgetGeneration, dict[str, Any]]:
        batch = collector_task_batch(tasks_dir)
        if batch is None or refresh_requested:
            started_at, directory_token, generation, value = _load(transport)
        else:
            started_at, directory_token, generation, value = batch.once(
                "routing-budget", lambda: _load("dispatch"), timeout=40,
            )
            if transport == "acp":
                value = copy.deepcopy({key: item for key, item in value.items() if key != "pool_burn"})
                value["transport"] = "acp"
                value = _apply_acp_health(
                    value, None, ctx.roots.project_root, ctx.roots.batch_state_dir,
                    machinery_path("config/agent_budgets.yaml"),
                )
        observed = _RoutingBudgetGeneration(generation[0] if generation else None, directory_token, started_at)
        if batch is not None:
            # The preparation just checked this batch. Preserve the normal
            # invalidation path if the directory changes before serving.
            observed.last_inventory_check_at = observed.last_error_check_at = state_helpers._ttl_clock()
        # No all-file sweep here: the next warm read compares the scan's
        # content token (``_needs_refresh``), so an in-place rewrite during
        # this compute is caught there. Repeating that sweep after every
        # compute cost one full task-store stat pass per refresh (#1965).
        if observed.content_token is None or directory_token != delegate_api._dir_token(tasks_dir):
            observed.invalidated.set()
        if transport == "dispatch" and not refresh_requested:
            _persist_routing_budget(ctx, value)
        return observed, value

    return _compute


# The HTTP response is a projection, never a recursive copy of provider JSON.
# Numeric and boolean fields are named explicitly; nested provider labels and
# model lists do not become keys or prose in an external response.
_ROUTING_NUMBERS = frozenset({
    "spent_7d_usd", "weekly_cap_usd", "burn_pct_7d", "spent_cycle_usd", "monthly_cap_usd",
    "burn_pct_cycle", "remaining_pct", "in_flight", "age_s", "data_age_s", "stale_threshold_s",
    "records_loaded", "missing_cost_records", "runtime_usage_records_7d", "reset_imminent_hours",
    "codexbar_max_age_s", "notebook_report_max_age_s", "total_balance", "limit_remaining_usd",
    "usage_weekly_usd", "usage_daily_usd", "usage_monthly_usd", "usage_total_usd", "total_usage",
    "limit", "limit_remaining", "limit_usd", "usage_usd", "granted_balance", "topped_up_balance", "credit_balance", "reset_credits", "monthly_used_usd",
    "primary_used_pct", "primary_remaining_pct", "secondary_used_pct", "secondary_remaining_pct",
    "tertiary_used_pct", "tertiary_remaining_pct", "weekly_used_pct", "weekly_remaining_pct",
    "weekly_pace_delta_pct", "weekly_expected_pct", "headroom_pct", "used_pct", "used_pct_exact", "left_pct",
    "remaining_usd", "window_minutes", "window_s", "ok", "error", "rate_limited", "timeout", "other", "total",
    "count", "cooldown_s", "leftover_pct", "pace_delta_pct", "available_count", "remaining_resets",
    "plan_remaining_pct", "near_cap_remaining_pct", "rate_limited_count", "rate_limit_window_s",
    "hours_to_natural_reset", "free_resets_available", "hold_hours", "account_remaining_usd", "runs_out_in_s",
    "target_used_pct", "unattributed_in_flight", "required_burn_pct_per_hour", "projected_left_at_target_pct",
    "required_burn_weekly_pct_per_hour", "burn_3h_pct_per_hour", "projected_expire_pct", "weekly_expected_used_pct",
    "burn_pct_per_hour", "cto_reserve_pct", "owner_reserve_pct", "pace_deficit_pct_per_hour", "extra_workers", "balance", "amount",
    "reference_budget_usd", "estimated_remaining_usd", "unpriced_runs", "unreadable_records",
    "formal_review_consecutive_failures", "announced_target_pct", "outside_points",
})
_ROUTING_FLAGS = frozenset({
    "healthy", "formal_review_healthy", "eligible", "active", "promo_active", "stale", "will_last_to_reset", "deficit",
    "headroom_blocked", "runtime_data_available", "codexbar_data_available", "budget_ledger_empty",
    "fresh_codexbar_requested", "fresh_codexbar_blocking", "fleet_burn_available", "notebook_report_available",
    "uncovered", "available", "exhausted", "verified", "blocked", "observed", "forbidden",
    "allowlist_applies", "raw_deficit", "model_allowed", "snapshot_stale", "window_exhausted", "credit_relief",
    "model_permission", "pace_visible", "is_free_tier", "local_only", "is_available", "conserve", "spend_allowed",
    "spend_down", "credit_used_up", "full_speed",
    # What the dispatcher decides by: an account kept for reviews, and one with another of its kind to fall back on.
    "reserved_for_reviews", "has_fallback",
})
_ROUTING_TIMES = frozenset({
    "generated_at", "window_start", "starts_on", "resets_at", "weekly_resets_at", "fetched_at",
    "last_failure_at", "last_outcome_at", "last_rate_limited_at", "limit_reset", "observed_at", "updated",
    "confirmed_at", "expires_at", "natural_reset_at", "credit_fetched_at", "rate_limits_checked_at", "runs_out_at",
    "target_at", "drain_deadline_at", "price_table_date", "window_started_at", "plan_window_resets_at", "valid_until", "meter_read_at",
    "announced_reset_at", "outside_until",
})
_ROUTING_CONTAINERS = frozenset({
    "agents", "api_accounts", "codex_accounts", "agy_accounts", "codex_api_credit", "gemini_api_credit", "in_flight",
    "diagnostics",
    "recommendation", "interactive", "agentic_pool", "health", "runtime", "codexbar", "windows", "provider_windows",
    "primary", "secondary", "tertiary", "weekly", "five_hour", "session5h", "auto", "api", "grok_bot", "total", "session",
    "claude_accounts", "a", "b", "claude:a", "claude:b", "codex:a", "codex:b", "fleet_burn", "counts", "5m", "1h", "24h", "7d",
    "credit", "routing", "pace_deficit", "pool_pace", "notebook_report", "reset_reserve", "evidence", "reset_advice", "claude_usage", "claude_gpt_windows", "fable_weekly",
    "pools", *subscriptions.POOL_IDS.values(),
})
_CREDIT_STATES = {
    credit_lane.NOT_CONFIGURED, credit_lane.POLICY_ERROR, credit_lane.PLAN_UNKNOWN, credit_lane.PLAN_HEALTHY,
    credit_lane.CREDIT_BALANCE_PRESENT, credit_lane.CREDITS_EXHAUSTED, credit_lane.CREDITS_UNVERIFIED,
    credit_lane.CREDIT_USE_UNCONFIRMED,
}
_ROUTING_ENUMS = {
    "status": {"cool", "warm", "hot", "near_cap", "unknown", "unavailable", "pre_launch", "need_login",
               "ok", "fresh", "stale", "blocked", "eligible", "expired", "pending", "avoid", "credit"},
    "freshness": {"fresh", "stale", "stale_last_good", "unavailable", "unknown"},
    "failure_kind": _ROUTING_FAILURE_KINDS,
    "probe_state": {"healthy", "NEED_LOGIN", "NEED_KEY", "NEED_PROBE", "unknown", "unavailable", "error", "ok"},
    "login_state": {"authenticated", "NEED_LOGIN", "unknown", "unavailable"},
    "balance_probe_state": {
        "ok", "NEED_KEY", "NEED_PROBE", "unknown", "unavailable", "unsupported", "error", "fresh", "stale",
        "binding_unavailable", "invalid_credit_settings", "grant_not_started", "incomplete_estimate",
        "credit_validity_ended",
    },
    "currency": {"USD", "EUR", "credits"},
    "kind": {"prepaid_credits"},
    "type": {"subscription", "api"},
    "lane": panel_values.AGENTS | {"codex:a", "codex:b"},
    "primary_agent_for_code": panel_values.AGENTS,
    "codex_account": {"sub", "b-sub", "api"},
    "agy_account": {"a", "b"},
    "preferred_claude_account": {"a", "b"},
    "preferred_claude_account_reason": PREFERRED_CLAUDE_REASONS,
    "pace": {"reserve", "deficit", "on_pace", "ahead", "behind", "on_track"},
    "state": _CREDIT_STATES,
    "credit_state": _CREDIT_STATES,
    "provider": panel_values.AGENTS,
    "transport": {"dispatch", "acp"},
    "advice": {credit_lane.USE_RESET_NOW, credit_lane.HOLD_RESET, credit_lane.NOT_APPLICABLE},
    "capacity": {"verified", "unknown_stale", "unknown", "avoid"},
    "health": {"healthy", "unhealthy", "unknown"},
    "snapshot_freshness": {"fresh", "stale", "unknown"},
    "probe_freshness": {"fresh", "stale", "unknown"},
    "observation_freshness": {"fresh", "stale", "unknown"},
    "status_source": {"ledger_burn", "weekly_pace", "cursor_auto", "notebook-report"},
    "source": {
        "codexbar", "agent_runtime_jsonl", "notebook-report", "cursor_native", "provider", "computed",
        CODEX_API_ESTIMATE_SOURCE,
    },
    "pool": set(subscriptions.POOL_IDS.values()),
    "pace_reason": subscriptions.POOL_PACE_REASONS,
    "target_reason": set(subscriptions.POOL_TARGET_REASONS),
    "plan_problem": set(subscriptions.PLAN_PROBLEMS),
    "target_verdict": set(subscriptions.POOL_TARGET_VERDICTS),
    "target_model": set(subscriptions.RESET_MODELS),
    "window_start_source": set(subscriptions.WINDOW_START_SOURCES),
    "target_source": set(subscriptions.TARGET_SOURCES),
    "headroom_source": {"plan", "credits"},
    "verdict": {"ok", "too_fast", "too_slow", "used_up", "unknown"},
}
# Account labels a pool's dispatch route may name: the Claude, AGY and Codex routes and Grok's one subscription.
# A label missing here is served as null, and then the dispatcher can rank no account of any pool.
_ROUTE_ACCOUNTS = frozenset({"a", "b", "sub", "b-sub", "api", "b-api", "kk", "szb", "bot"})


def _public_route(raw: object) -> dict[str, str | None] | None:
    """A pool's dispatch route (agent and account label) from the pace file, or ``None``."""
    if not isinstance(raw, dict):
        return None
    return {"agent": panel_values.choice(raw.get("agent"), panel_values.AGENTS),
            "account": panel_values.choice(raw.get("account"), _ROUTE_ACCOUNTS)}


def _public_credit_pool(raw: object) -> dict[str, Any]:
    """One ``credit_pools`` row (:func:`subscriptions.credit_pool_status`), fields by allowlist."""
    row = panel_values.mapping(raw)
    out = panel_values.scalars(row, numbers=_ROUTING_NUMBERS, times=_ROUTING_TIMES)
    out["status"] = panel_values.choice(row.get("status"), set(subscriptions.POOL_STATUSES), "unknown")
    out["pace_reason"] = panel_values.choice(row.get("pace_reason"), subscriptions.POOL_PACE_REASONS)
    out["account"] = panel_values.choice(row.get("account"), set(subscriptions.POOL_IDS))
    out["use"] = panel_values.choice(row.get("use"), set(subscriptions.CREDIT_USES))
    out["unit"] = panel_values.choice(row.get("unit"), set(subscriptions.CREDIT_UNITS))
    out["route"] = _public_route(row.get("route"))
    lower_bound = row.get("spend_lower_bound")
    out["spend_lower_bound"] = lower_bound if isinstance(lower_bound, bool) else None
    missing = row.get("unmeasured")
    out["unmeasured"] = [what for what in subscriptions.CREDIT_UNMEASURED
                         if isinstance(missing, list) and what in missing]
    return out


def _public_routing_budget(
    raw: object,
    *,
    subscription_age_s: float | None = None,
    _depth: int = 0,
    _model_name: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    if _depth > 8:
        return {}
    # The same model appears in multiple lanes, account rows and rankings.
    # Share its catalog lookup within this projection only.
    model_name = cache(panel_values.model) if _model_name is None else _model_name
    row = panel_values.mapping(raw)
    out = panel_values.scalars(row, numbers=_ROUTING_NUMBERS, flags=_ROUTING_FLAGS, times=_ROUTING_TIMES)
    for key, allowed in _ROUTING_ENUMS.items():
        if key in row:
            out[key] = panel_values.choice(row[key], allowed, "unknown" if key in {"status", "freshness"} else None)
    for key in _ROUTING_CONTAINERS | panel_values.AGENTS:
        if key in row and isinstance(row[key], dict):
            out[key] = _public_routing_budget(row[key], _depth=_depth + 1, _model_name=model_name)
        elif key in row and key in panel_values.AGENTS | {"codex:a", "codex:b"}:
            out[key] = panel_values.number(row[key])
    if "unspent_headroom" in row:
        headroom = panel_values.mapping(row["unspent_headroom"])
        out["unspent_headroom"] = subscriptions.public_forecast(headroom)
    if "reset_credits" in row:
        reset_credits = panel_values.mapping(row["reset_credits"])
        out["reset_credits"] = {
            **panel_values.scalars(reset_credits, numbers=("available_count",), times=("fetched_at", "last_used_at")),
            "status": panel_values.choice(reset_credits.get("status"), {"ok", "stale", "unavailable"}, "unavailable"),
            "source": panel_values.choice(reset_credits.get("source"), set(RESET_CREDIT_SOURCES.values())),
        }
        if "reason_code" in reset_credits:
            out["reset_credits"]["reason_code"] = panel_values.choice(reset_credits["reason_code"], RESET_CREDIT_REASONS)
        if isinstance(reset_credits.get("expires_at"), list):
            out["reset_credits"]["expires_at"] = [panel_values.timestamp(value) for value in reset_credits["expires_at"][:64]]
    if _depth > 0 and "route" in row and "target_model" in row:
        out["route"] = _public_route(row["route"])  # a subscription pool row
    if _depth == 0 and isinstance(row.get("credit_pools"), dict):
        out["credit_pools"] = {key: _public_credit_pool(value) for key, value in list(row["credit_pools"].items())[:32]
                               if isinstance(key, str) and subscriptions.is_credit_pool_id(key)}
    if _depth == 0 and "pool_burn" in row:  # served inside each pool's own row; the top-level key set is fixed
        for pool, burn in pool_burn_attribution.public_view(row["pool_burn"]).items():
            if isinstance(pool_row := panel_values.mapping(out.get("pools")).get(pool), dict):
                pool_row["measured_burn"] = burn
    if _depth == 0 and isinstance(review_health := row.get(CLAUDE_FORMAL_REVIEW_HEALTH), dict):
        out[CLAUDE_FORMAL_REVIEW_HEALTH] = {
            pool: panel_values.scalars(
                panel_values.mapping(review_health[pool]),
                numbers=("formal_review_consecutive_failures",),
                flags=("formal_review_healthy",),
            ) | ({"healthy": False, "reason": "credit_exhausted"}
                 if panel_values.mapping(review_health[pool]).get("reason") == "credit_exhausted" else {})
            for label in CLAUDE_ACCOUNT_LABELS
            if (pool := f"claude:{label}") in review_health
        }
    if "ranked_by_headroom" in row:
        out["ranked_by_headroom"] = [_public_routing_budget(item, _depth=_depth + 1, _model_name=model_name)
                                     for item in panel_values.rows(row["ranked_by_headroom"], 32)]
    for key in ("allowed_models", "models_rate_limited", "credit_models"):
        if key in row:
            values = row[key] if isinstance(row[key], list) else []
            out[key] = None if row[key] is None else [
                model for value in values[:64]
                if isinstance(value, str) and (model := model_name(value)) is not None
                and not retired_subscription_model(model)
            ]
    if subscription_age_s is not None:
        snapshot = row.get("subscriptions")
        out["subscriptions"] = (
            _public_subscriptions(subscriptions.age_snapshot(snapshot, subscription_age_s),
                                  routing_pools=panel_values.mapping(out.get("pools")))
            if isinstance(snapshot, dict) else None
        )
    if "covered_by" in row:
        values = row["covered_by"] if isinstance(row["covered_by"], list) else []
        out["covered_by"] = [value for value in values[:8]
                             if panel_values.choice(value, {"credits", "free full reset"})]
    for key in ("free_reset_expires_at", "expires_at"):
        if isinstance(row.get(key), list):
            out[key] = [panel_values.timestamp(value) for value in row[key][:64]]
    if "usage_sources" in row:
        values = panel_values.mapping(row["usage_sources"])
        out["usage_sources"] = {key: panel_values.choice(values[key], {
            "codexbar", "notebook-report", "codexbar+notebook-report", "codexbar+cursor_native", "agent_runtime_jsonl",
        }) for key in ("allotment", "burn_rate_limit", "fleet_burn") if key in values}
    if "codexbar_freshness" in row:
        values = panel_values.mapping(row["codexbar_freshness"])
        out["codexbar_freshness"] = {key: panel_values.choice(value, _ROUTING_ENUMS["freshness"], "unknown")
                                    for key, value in values.items() if key in panel_values.AGENTS}
    if "codexbar_stale_sources" in row:
        values = panel_values.mapping(row["codexbar_stale_sources"])
        out["codexbar_stale_sources"] = {key: panel_values.number(value) for key, value in values.items()
                                         if key in (*SUBSCRIPTION_LANES, "codex:b")}
    if "primary_agent_for_code" in row:
        out["reason_code"] = "capacity_available" if out.get("primary_agent_for_code") else "capacity_unavailable"
    # Free-form explanations are intentionally removed, including warnings,
    # pace_summary, health.last_error, auth_error and telemetry summary_error.
    if any(row.get(key) for key in ("error", "last_error", "summary_error", "auth_error")):
        out["reason_code"] = "provider_error"
        if panel_values.number(row.get("error")) is None:
            out.pop("error", None)
    elif "reason" in row:
        out["reason_code"] = panel_values.reason(row["reason"], ROW_REASON_CODES)
    elif row.get("headroom_reason"):
        out["reason_code"] = "capacity_unavailable"
    return out


@router.get("/routing-budget")
async def routing_budget(
    request: Request,
    fresh_codexbar: bool = Query(False),
    transport: Literal["dispatch", "acp"] = Query("dispatch"),
    ctx: MonitorContext = Depends(get_ctx),
    include_subscriptions: bool = False,
):
    """Per-agent soft-cap burn and routing recommendation for dispatch planning.

    HTTP never waits for the CodexBar CLI. ``?fresh_codexbar=true`` kicks a
    background refresh and still returns the cached/LKG snapshot. In-process
    callers that need a blocking probe use
    ``compute_routing_budget(fresh_codexbar=True)`` directly.
    ``?include_subscriptions=true`` adds the aged snapshot used by the Subscriptions page.
    The refresh starts provider probes, so only a caller the shared local
    guard accepts may ask for it; any other caller gets that guard's 403.
    """
    if fresh_codexbar:
        refusal = local_body_read_refusal_response(request)
        if refusal is not None:
            return refusal
        trigger_background_refresh()
    named = local_body_read_access_refusal(request) is None  # only the trusted loopback sees task names
    cache_key = _ctx_cache_key(ctx, "routing-budget", transport, int(fresh_codexbar))
    # Directory checks are cheap enough for warm reads. All-file validation
    # runs beside the request to detect in-place rewrites without pool waits.
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    _compute = _routing_budget_compute(ctx, transport, fresh_codexbar)

    # A warm snapshot returns on the event loop. After the TTL, the last
    # snapshot is served with its real age and refreshed beside the request.
    # Past the stale threshold it no longer authorizes a lane.
    stored = cache_get_stored(cache_key)
    if stored is not None:
        (_, value), _ = cast(tuple[tuple[_RoutingBudgetGeneration, dict[str, Any]], float], stored)
        codex_accounts = panel_values.mapping(value.get("codex_accounts"))
        if any(
            RESET_OBSERVATIONS.newer_than(pool, panel_values.mapping(row.get("reset_credits")).get("last_used_at"))
            for pool, row in codex_accounts.items() if isinstance(row, dict)
        ):
            # A cached pre-reset credit could still change the reserve recommendation.
            cache_invalidate(cache_key)
            stored = None
    if stored is not None:
        (observed, value), age_s = cast(tuple[tuple[_RoutingBudgetGeneration, dict[str, Any]], float], stored)
        if observed.directory_token != delegate_api._dir_token(tasks_dir):
            observed.invalidated.set()

        def _needs_refresh() -> bool:
            if age_s >= ROUTING_BUDGET_TTL_S or observed.invalidated.is_set():
                return True
            observed.last_inventory_check_at = state_helpers._ttl_clock()
            if observed.content_token != _tasks_content_token(tasks_dir):
                observed.invalidated.set()
                return True
            return False

        if not (observed.restored and _routing_budget_starting(ctx)) and (
            age_s >= ROUTING_BUDGET_TTL_S
            or observed.invalidated.is_set()
            or state_helpers._ttl_clock() - observed.last_inventory_check_at >= ROUTING_BUDGET_TASK_CHECK_INTERVAL_S
        ):
            schedule_cache_refresh(cache_key, ROUTING_BUDGET_TTL_S, _compute, should_refresh=_needs_refresh)
        value = _with_live_lane_errors(value, tasks_dir, cache_key, observed)
        # Stat-only serving withholds changed bindings and schedules their
        # validation in the background. A warm read never waits for it.
        claude_fields = claude_account_routing_fields()
        return _serve_routing_budget(observed, value, claude_fields, include_subscriptions, named=named)
    # Nothing stored yet. One deadline bounds the whole cold path, the account
    # read included, so the request timeout's 504 cannot fire. The shared
    # computation keeps running past it and stores its value for the next read.
    deadline = asyncio.timeout(_routing_budget_cold_wait_s(ctx))
    try:
        async with deadline:
            observed, value = await cache_get_or_compute_async(cache_key, ROUTING_BUDGET_TTL_S, _compute)
            claude_fields = await revalidated_routing_budget_fields()
    except TimeoutError:
        if not deadline.expired():
            raise  # the computation's own TimeoutError is a failure, not warming
        # A TimeoutError delivered to this request before its deadline is a
        # failure (500), never warming. One that settles in its worker thread
        # just before the deadline but reaches the event loop after it is
        # indistinguishable from a later one and answers warming: the failed
        # flight has left the in-flight map, so the Retry-After retry
        # recomputes and a persistent failure then answers 500 (#840 F10).
        # Admission retries this exact body. Returning it directly keeps the
        # application-wide HTTP exception handler from wrapping the reason.
        return JSONResponse(
            status_code=503, content={"detail": "routing budget warming"},
            headers={
                "X-Snapshot-Age-S": "unknown",
                "Retry-After": str(ROUTING_BUDGET_WARMING_RETRY_AFTER_S),
                "Cache-Control": "no-store",
            },
        )
    return _serve_routing_budget(observed, value, claude_fields, include_subscriptions, named=named)


def _serve_routing_budget(
    observed: _RoutingBudgetGeneration, value: dict[str, Any], claude_fields: dict[str, Any], include_subscriptions: bool,
    *, named: bool,
) -> JSONResponse:
    elapsed_s = state_helpers._ttl_clock() - observed.started_at
    payload = _public_routing_budget(
        _aged_routing_budget(value, elapsed_s, claude_fields=claude_fields),
        subscription_age_s=elapsed_s if include_subscriptions else None,
    )
    pool_burn_attribution.serve_rows(payload, named=named, now=datetime.now(UTC).timestamp())
    response = _routing_budget_response(payload)
    if observed.restored:
        response.headers["X-Snapshot-Restored"] = "true"
    return response


def _routing_budget_response(payload: dict[str, Any]) -> JSONResponse:
    diagnostics = payload.get("diagnostics", {})
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        diagnostics.get("data_age_s"), diagnostics.get("stale_threshold_s", ROUTING_BUDGET_MAX_AGE_S),
        stale=diagnostics.get("stale") is True,
    ))



_state_scan_warm_lock = threading.Lock()
_state_scan_warm_thread: threading.Thread | None = None
# The context and completion event for the first routing-budget attempt.
# Another app reusing the thread does not own this startup.
_routing_budget_startup: tuple[MonitorContext, Future[None]] | None = None


def _routing_budget_running_cold_wait_s() -> float:
    return max(0.0, request_timeout_s() - ROUTING_BUDGET_RESPONSE_RESERVE_S)


def _routing_budget_starting(ctx: MonitorContext) -> bool:
    with _state_scan_warm_lock:
        return _routing_budget_startup is not None and _routing_budget_startup[0] is ctx


def _routing_budget_cold_wait_s(ctx: MonitorContext) -> float:
    """How long a routing-budget read with nothing stored may take before its typed warming 503.

    While this context's startup warmup runs its first routing-budget attempt,
    :data:`ROUTING_BUDGET_STARTUP_COLD_WAIT_S`. Otherwise (a running server,
    including one whose startup attempt failed) a key read for the first time
    (``?fresh_codexbar=true`` for credit-lane admission, ``?transport=acp``)
    waits for its computation as on a warm server. Either way the wait ends
    :data:`ROUTING_BUDGET_RESPONSE_RESERVE_S` before the request timeout, and
    never below zero: a request timeout too short for the reserve answers the
    typed 503 at once rather than the 504.
    """
    bound = _routing_budget_running_cold_wait_s()
    return min(ROUTING_BUDGET_STARTUP_COLD_WAIT_S, bound) if _routing_budget_starting(ctx) else bound


async def wait_for_routing_budget_startup(ctx: MonitorContext) -> None:
    """Wait for this app's first budget, within the running cold-read budget.

    A restored snapshot is already servable at its real age, so startup does not wait for the rebuild.
    """
    with _state_scan_warm_lock:
        startup = _routing_budget_startup
    restored = cache_get_stored(_ctx_cache_key(ctx, "routing-budget", "dispatch", 0)) is not None
    if startup is not None and startup[0] is ctx and not restored:
        with suppress(TimeoutError):
            async with asyncio.timeout(_routing_budget_running_cold_wait_s()):
                await asyncio.shield(asyncio.wrap_future(startup[1]))


def _run_state_scan_warmup(
    ctx: MonitorContext,
    follow_ups: tuple[Callable[[MonitorContext], None], ...] = (),
    *,
    ready: Future[None] | None = None,
    restored: bool = False,
) -> None:
    """Warm the routing-budget cache after process start, then run the product scan warms in order."""
    global _routing_budget_startup
    try:
        # First: a dispatch launch right after a restart reads this key (#12512).
        # Read cached/LKG provider state without starting on-demand probes, so
        # the periodic scheduler _lifespan starts after its bounded wait for this
        # budget (at once when a saved one was restored) never duplicates a
        # Cursor/CodexBar refresh.
        with suppress_on_demand_refresh():
            cache_get_or_compute(
                _ctx_cache_key(ctx, "routing-budget", "dispatch", 0),
                ROUTING_BUDGET_TTL_S,
                _routing_budget_compute(ctx, "dispatch", False),
                force=restored,
            )
    except Exception as exc:
        logging.getLogger("state_router").warning("Routing-budget warmup failed: %s", exc)
    finally:
        if ready is not None:
            with _state_scan_warm_lock:
                if _routing_budget_startup is not None and _routing_budget_startup[1] is ready:
                    _routing_budget_startup = None
            ready.set_result(None)
    for follow_up in follow_ups:
        follow_up(ctx)


def schedule_state_scan_warmup(
    ctx: MonitorContext, follow_ups: tuple[Callable[[MonitorContext], None], ...] = ()
) -> threading.Thread:
    """Detached warm for the routing budget, then the product state scans (#7973).

    Returns the warmup thread — the one started here, or the still-running one
    from an earlier call (which may belong to a different ctx) — so callers can
    join it instead of polling for effects (#8570).
    """
    global _state_scan_warm_thread, _routing_budget_startup
    with _state_scan_warm_lock:
        if _state_scan_warm_thread is not None and _state_scan_warm_thread.is_alive():
            return _state_scan_warm_thread
        key = _ctx_cache_key(ctx, "routing-budget", "dispatch", 0)
        restored = cache_get_stored(key) is None and _restore_routing_budget(ctx, key)
        ready: Future[None] = Future()
        worker = threading.Thread(
            target=_run_state_scan_warmup,
            args=(ctx, follow_ups),
            kwargs={"ready": ready, "restored": restored},
            name="state-scan-warmup",
            daemon=True,
        )
        _routing_budget_startup = (ctx, ready)
        try:
            worker.start()
        except BaseException:
            _routing_budget_startup = None
            raise
        _state_scan_warm_thread = worker
        return worker


# ==================== MANIFEST (#1309) ====================


@router.get("/manifest")
async def manifest(request: Request, ctx: MonitorContext = Depends(get_ctx)):
    """Tiny JSON index for agent cold-start coordination.

    Target size < 2 KB. Returns a hash + URL for every consolidated
    component an agent might need at boot. Agents keep a per-hash
    cache (see ``scripts/ai_agent_bridge/_monitor_cache.py`` / the
    client SDK) and only refetch components whose hash changed since
    the last manifest they consumed.

    Shape::
        {
          "generated_at": "2026-04-17T10:15:00Z",
          "rules":   {"hash": "...", "url": "/api/rules?format=markdown"},
          "rules_core":    {"hash": "...", "url": "/api/rules?scope=core&format=markdown"},
          "rules_content": {"hash": "...", "url": "/api/rules?scope=content&format=markdown"},
          "session": {"hash": "...", "url": "/api/session/current?agent=orchestrator&format=markdown"},
          "orient":  {"url": "/api/orient"},
          "inbox":   {"url_template": "/api/comms/inbox?agent={name}"},
        }

    ``rules`` and ``session`` expose a content hash so an agent can
    skip the payload entirely when unchanged. ``orient`` and ``inbox``
    have their own freshness machinery (TTLs, ``?fresh=true``, and
    per-section ``meta``) so they don't need a manifest hash.

    Reviewer BLOCKER #1309: without this endpoint an agent booting
    fresh had to read 5-8 files (CLAUDE.md + three rule files +
    current.md + recent handoffs + MONITOR-API.md) to orient — every
    session, every compaction. The manifest collapses the steady
    state to one tiny call.
    """
    session_id = session_id_from_request(request)

    # The hashes read the rules and session files; keep that disk work off the event loop.
    def build() -> Any:
        body = {
            "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "rules": {
                "hash": rules_hash(project_root=ctx.roots.project_root),
                "url": "/api/rules?format=markdown",
                "format": "markdown",
                "note": "Binding core (at most 40 KB). Load additional rules through task scopes.",
            },
            # Scoped rules carry their own hash; content = core + curriculum addendum.
            "rules_core": {
                "hash": rules_hash(project_root=ctx.roots.project_root, scope="core"),
                "url": "/api/rules?scope=core&format=markdown",
            },
            "rules_content": {
                "hash": rules_hash(project_root=ctx.roots.project_root, scope="content"),
                "url": "/api/rules?scope=content&format=markdown",
            },
            "session": {
                "hash": session_hash(project_root=ctx.roots.project_root),
                "url": "/api/session/current?agent=orchestrator&format=markdown",
                "format": "markdown",
                "note": "Current.md + recent session-state handoff filenames.",
            },
            "orient": {
                "url": "/api/orient",
                "fresh_param": "?fresh=true",
                "note": "Per-section TTL cache + meta. Most agents only need the sections whose TTL has elapsed.",
            },
            "inbox": {
                "url_template": "/api/comms/inbox?agent={name}",
                "note": "Read-only view of unread channel deliveries for one agent.",
            },
            "capacity": {
                "url": "/api/state/routing-budget",
                "note": "Per-agent capacity burn, in-flight counts, health, and routing recommendations.",
            },
        }
        # ADR-011 P2: compact {hash, url} research pointer, present only when the
        # research-registry kill switch is on and the registry is exposable. Absent
        # otherwise, preserving the exact pre-P2 manifest for existing clients.
        research = research_manifest_component()
        if research is not None:
            body["research"] = research
        # A session-bound manifest is the canonical context-discipline
        # measurement path. Unlike cosmetic response footers, it must not depend
        # on an environment variable inherited by the long-lived Monitor daemon.
        return add_json_telemetry(body, session_id=session_id, force=session_id is not None)

    return await asyncio.to_thread(build)


# ==================== COMPACT WEEKLY PACE (#2982) ====================

PACE_SCHEMA_VERSION = "state-pace.v1"
PACE_STATUSES = ("on_pace", "runs_dry", "leaves_unused", "unknown")
_DEFAULT_MATERIAL_LEFTOVER_PCT = 5.0
_PACE_WORKERS_MAX_AGE_S = 60.0
_SIGN_IN_ACCOUNT_BY_ROW: Mapping[str, str] = {
    "AGY Gemini": "AGY",
    "AGY Claude/GPT": "AGY",
    "AGY b Gemini": "AGY b",
    "AGY b Claude/GPT": "AGY b",
    "Grok bot": "Grok",
}


def _cached_in_flight_by_pool(ctx: MonitorContext | None) -> dict[str, int] | None:
    """Read live per-pool worker counts strictly from the cached delegate active snapshot."""
    if ctx is None:
        return None
    reading = delegate_api.active_snapshot(ctx).read_stored(wake=False)
    if reading is None:
        return None
    active, age = reading
    if (
        not isinstance(active, Mapping)
        or age > _PACE_WORKERS_MAX_AGE_S
        or not isinstance(active.get("live_by_server"), dict)
    ):
        return None
    tasks = active.get("tasks")
    if not isinstance(tasks, list):
        return None
    counts: dict[str, int] = {}
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        agent = normalize_seat(str(task.get("agent") or ""))
        if agent and (pool := _in_flight_pool_key(agent, dict(task), None)):
            counts[pool] = counts.get(pool, 0) + 1
    return counts


def _recent_pool_burn_inputs(burn_row: Mapping[str, Any] | None) -> tuple[float | None, float | None]:
    """Extract fresh, finite recent 1 h burn (pp/h) and matching time-weighted avg workers."""
    row = panel_values.mapping(burn_row)
    if row.get("reading_state") != "known":
        return None, None
    age_s = panel_values.number(row.get("reading_age_s"))
    if age_s is None or age_s < 0.0 or age_s > subscriptions.STALE_AFTER_S:
        return None, None
    burn_1h = panel_values.mapping(panel_values.mapping(row.get("burn")).get("1h"))
    recent_burn = panel_values.number(burn_1h.get("pp_per_hour"))
    recent_workers = panel_values.number(row.get("avg_workers_1h"))
    if recent_burn is None or not math.isfinite(recent_burn) or recent_burn < 0.0:
        recent_burn = None
    if recent_workers is None or not math.isfinite(recent_workers) or recent_workers < 0.0:
        recent_workers = None
    return recent_burn, recent_workers


def _compute_pace_headroom(
    *,
    affordable_pp_per_h: float | None,
    burn_pp_per_h: float | None,
    recent_burn_pp_per_h: float | None = None,
    recent_avg_workers: float | None = None,
    in_flight: int | None,
    exhausted: bool,
    runs_dry: bool = False,
    fresh: bool,
) -> tuple[float | None, int | None]:
    """Compute signed weekly headroom rate (pp/h) and recent-burn worker equivalent.

    ``headroom_workers`` divides ``headroom_pp_per_h`` by the recent per-worker burn
    (``recent_burn_pp_per_h / recent_avg_workers``) from the matching recent burn window
    and never falls back to whole-window burn divided by instantaneous ``in_flight``.
    A ``runs_dry`` row never reports positive headroom rate or positive worker delta.
    """
    if not fresh:
        return None, None
    headroom_pp_per_h: float | None
    if exhausted:
        if (
            affordable_pp_per_h is not None
            and math.isfinite(affordable_pp_per_h)
            and affordable_pp_per_h == 0.0
            and burn_pp_per_h is not None
            and math.isfinite(burn_pp_per_h)
            and burn_pp_per_h >= 0.0
        ):
            raw = -burn_pp_per_h
            headroom_pp_per_h = 0.0 if raw == 0.0 else raw
        else:
            headroom_pp_per_h = None
    elif (
        affordable_pp_per_h is not None
        and math.isfinite(affordable_pp_per_h)
        and burn_pp_per_h is not None
        and math.isfinite(burn_pp_per_h)
        and burn_pp_per_h >= 0.0
    ):
        raw = affordable_pp_per_h - burn_pp_per_h
        headroom_pp_per_h = 0.0 if raw == 0.0 else raw
    else:
        headroom_pp_per_h = None

    if runs_dry and headroom_pp_per_h is not None and headroom_pp_per_h > 0.0:
        return None, None

    if (
        headroom_pp_per_h is None
        or not math.isfinite(headroom_pp_per_h)
        or recent_burn_pp_per_h is None
        or not math.isfinite(recent_burn_pp_per_h)
        or recent_burn_pp_per_h <= 0.0
        or recent_avg_workers is None
        or not math.isfinite(recent_avg_workers)
        or recent_avg_workers <= 0.0
    ):
        return headroom_pp_per_h, None

    per_worker_burn = recent_burn_pp_per_h / recent_avg_workers
    if not math.isfinite(per_worker_burn) or per_worker_burn <= 0.0:
        return headroom_pp_per_h, None

    if headroom_pp_per_h > 0.0:
        return headroom_pp_per_h, math.floor(headroom_pp_per_h / per_worker_burn)
    if headroom_pp_per_h < 0.0:
        if not isinstance(in_flight, int) or isinstance(in_flight, bool) or in_flight <= 0:
            return headroom_pp_per_h, None
        drop = math.ceil((-headroom_pp_per_h) / per_worker_burn)
        return headroom_pp_per_h, -min(in_flight, drop)
    return headroom_pp_per_h, 0


def _cached_public_logins(now: datetime) -> dict[str, Any]:
    """Read the last cached sign-in snapshot as it counts at ``now``, without starting a CLI probe."""
    snapshot = account_logins.cached_snapshot(now)
    raw: dict[str, Any] = (
        {"state": "pending", "accounts": [], "read_at": None}
        if snapshot is None
        else {"state": "ok", **snapshot}
    )
    return _public_logins(raw, {})


_SIGN_IN_EXPIRING_SOON_DAYS = 7.0  # not-a-parameter: matches UI sign-in expiring-soon window


def _pace_sign_in(
    account: str,
    login_row: Mapping[str, Any] | None,
    logins_state: str,
    now: datetime,
    server_rows: list[Mapping[str, Any]] | None = None,
    *,
    watch_only: bool = False,
) -> dict[str, Any]:
    peers: list[dict[str, Any]] = []
    peer_problem = False
    if logins_state == "ok" and server_rows:
        for srow in server_rows:
            server = srow.get("server")
            if not isinstance(server, str) or not server:
                continue
            s_logged = srow.get("logged_in")
            s_exp_dt = subscriptions._moment(srow.get("expires_at"))
            s_exp_iso = subscriptions._iso(s_exp_dt) if s_exp_dt is not None else None
            s_reason = srow.get("reason_code")
            if s_logged is not True or (
                s_exp_dt is not None and (s_exp_dt - now).total_seconds() / 86400.0 < _SIGN_IN_EXPIRING_SOON_DAYS
            ):
                peer_problem = True
            peers.append({
                "server": server,
                "logged_in": s_logged if isinstance(s_logged, bool) else None,
                "expires_at": s_exp_iso,
                "reason_code": str(s_reason) if isinstance(s_reason, str) and s_reason else None,
            })

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        if peers:
            result = {**result, "servers": peers}
            if peer_problem and not watch_only:
                result["problem"] = True
        return result

    if logins_state != "ok":
        return {
            "status": "unknown",
            "logged_in": None,
            "expires_at": None,
            "problem": False,
            "reason": "pending" if logins_state == "pending" else "unavailable",
        }
    if login_row is None:
        return _finish({
            "status": "unknown",
            "logged_in": None,
            "expires_at": None,
            "problem": False,
            "reason": "no_sign_in_reader",
        })
    logged_in = login_row.get("logged_in")
    if logged_in is False:
        return _finish({
            "status": "signed_out",
            "logged_in": False,
            "expires_at": None,
            "problem": not watch_only,
            "reason": str(login_row.get("reason_code") or "signed_out"),
        })
    if logged_in is not True:
        reason = str(login_row.get("reason_code") or "probe_failed")
        return _finish({
            "status": "not_checked" if reason == account_logins.GROK_NOT_CHECKED else "unknown",
            "logged_in": None,
            "expires_at": None,
            "problem": reason != account_logins.GROK_NOT_CHECKED,
            "reason": reason,
        })
    exp_dt = subscriptions._moment(login_row.get("expires_at"))
    if exp_dt is None:
        return _finish({
            "status": "signed_in",
            "logged_in": True,
            "expires_at": None,
            "problem": False,
            "reason": None,
        })
    days_left = (exp_dt - now).total_seconds() / 86400.0
    exp_iso = subscriptions._iso(exp_dt)
    if days_left <= 0:
        return _finish({
            "status": "expired",
            "logged_in": True,
            "expires_at": exp_iso,
            "problem": True,
            "reason": "sign_in_expired",
        })
    if days_left < _SIGN_IN_EXPIRING_SOON_DAYS:
        return _finish({
            "status": "expiring_soon",
            "logged_in": True,
            "expires_at": exp_iso,
            "problem": True,
            "reason": "sign_in_expiring_soon",
        })
    return _finish({
        "status": "signed_in",
        "logged_in": True,
        "expires_at": exp_iso,
        "problem": False,
        "reason": None,
    })


def _pace_plan(plan: Mapping[str, Any]) -> dict[str, Any] | None:
    """Public plan renewal/end facts for the shared account table."""
    if not plan:
        return None
    status = plan.get("status")
    return {
        "status": str(status) if isinstance(status, str) else "unknown",
        "cancelled": plan.get("cancelled") is True,
        "ended": plan.get("ended") is True,
        "ends_on": plan.get("ends_on") if isinstance(plan.get("ends_on"), str) else None,
        "days_to_end": plan.get("days_to_end") if isinstance(plan.get("days_to_end"), int) and not isinstance(plan.get("days_to_end"), bool) else None,
        "next_renewal_on": plan.get("next_renewal_on") if isinstance(plan.get("next_renewal_on"), str) else None,
        "days_to_renewal": plan.get("days_to_renewal") if isinstance(plan.get("days_to_renewal"), int) and not isinstance(plan.get("days_to_renewal"), bool) else None,
        "reason_code": plan.get("reason_code") if isinstance(plan.get("reason_code"), str) else None,
    }


def _pace_five_hour(
    session: Mapping[str, Any],
    *,
    fresh: bool,
    is_stale: bool,
    reading_reason: str | None,
    now: datetime,
) -> dict[str, Any]:
    if session.get("status") == "none":
        return {
            "status": "none",
            "used_pct": None,
            "resets_at": None,
            "resets_in_s": None,
            "reset_passed": False,
            "reason": None,
        }
    sess_used = panel_values.number(session.get("used_pct"))
    if fresh and session.get("status") == "ok" and sess_used is not None and 0.0 <= sess_used <= 100.0:
        sess_reset_dt = subscriptions._moment(session.get("resets_at"))
        sess_resets_in_s = int((sess_reset_dt - now).total_seconds()) if sess_reset_dt is not None else None
        sess_passed = bool(session.get("reset_passed")) or (
            sess_resets_in_s is not None and sess_resets_in_s <= 0
        )
        return {
            "status": "ok",
            "used_pct": round(sess_used, 1),
            "resets_at": subscriptions._iso(sess_reset_dt) if sess_reset_dt is not None else None,
            "resets_in_s": sess_resets_in_s,
            "reset_passed": sess_passed,
            "reason": None,
        }
    reason = (
        "stale_reading"
        if is_stale
        else str(session.get("reason") or reading_reason or "not_reported")
    )
    return {
        "status": "unknown",
        "used_pct": None,
        "resets_at": None,
        "resets_in_s": None,
        "reset_passed": False,
        "reason": reason,
    }


def _pace_credits_left(
    credits: Mapping[str, Any],
    *,
    show_credits: bool,
    fresh: bool,
    is_stale: bool,
    reading_reason: str | None,
) -> dict[str, Any]:
    """Project remaining plan credits for the weekly pace view; never guesses or fabricates."""
    credits_status = credits.get("status")
    if not show_credits and credits_status != "ok":
        return {"status": "none", "balance": None, "unit": None, "reason": None}
    raw_unit = credits.get("unit")
    unit = raw_unit if isinstance(raw_unit, str) and raw_unit else "credits"
    if is_stale:
        return {"status": "unknown", "balance": None, "unit": unit, "reason": "stale_reading"}
    if fresh and credits_status == "ok":
        balance = panel_values.number(credits.get("balance"))
        if balance is not None and balance >= 0.0:
            return {"status": "ok", "balance": round(balance, 1), "unit": unit, "reason": None}
        return {"status": "unknown", "balance": None, "unit": unit, "reason": "balance_not_read"}
    reason = str(credits.get("reason") or reading_reason or "balance_not_read")
    return {"status": "unknown", "balance": None, "unit": unit, "reason": reason}


def compute_account_pace(
    account: str,
    pool: str,
    provider: str,
    row: Mapping[str, Any],
    pool_state: Mapping[str, Any] | None,
    *,
    login_row: Mapping[str, Any] | None,
    logins_state: str,
    now: datetime,
    server_login_rows: list[Mapping[str, Any]] | None = None,
    in_flight: int | None = None,
    recent_burn_pp_per_h: float | None = None,
    recent_avg_workers: float | None = None,
    has_credit_pool: bool = False,
    has_fallback: bool | None = None,
    shared_use: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One active subscription account's weekly pace, with the pool's own forecast (``unspent_headroom``).

    ``deadline_at`` is the end every rate and projection counts to: the weekly reset, or the drain
    plan's earlier deadline (a limit reset that expires first) when the routing budget paces to it.
    ``deplete_within_hours`` only steers account choice, so it moves ``target_at``, never the deadline.
    """
    reading_raw = panel_values.mapping(row.get("reading"))
    read_dt = subscriptions._moment(reading_raw.get("read_at"))
    raw_status = reading_raw.get("status")
    age_s = panel_values.number(reading_raw.get("age_s"))
    if age_s is None and read_dt is not None:
        age_s = max(0.0, (now - read_dt).total_seconds())
    is_stale = raw_status == "stale" or (
        raw_status == "fresh" and age_s is not None and age_s > subscriptions.STALE_AFTER_S
    )
    if is_stale:
        effective_status = "stale"
    elif raw_status == "fresh" and age_s is not None:
        effective_status = "fresh"
    else:
        effective_status = "unknown"
    reading_reason = (
        None
        if effective_status == "fresh"
        else str(reading_raw.get("reason") or ("stale_reading" if is_stale else "no_reading"))
    )
    read_at_iso: str | None = subscriptions._iso(read_dt) if read_dt is not None else None
    reading = {
        "status": effective_status,
        "read_at": read_at_iso,
        "age_s": round(age_s, 1) if age_s is not None and age_s >= 0 else None,
        "reason": reading_reason,
    }

    five_hour = _pace_five_hour(
        panel_values.mapping(row.get("session")),
        fresh=effective_status == "fresh",
        is_stale=is_stale,
        reading_reason=reading_reason,
        now=now,
    )
    watch_only = subscriptions.is_watch_only(account)
    sign_in = _pace_sign_in(account, login_row, logins_state, now, server_rows=server_login_rows, watch_only=watch_only)

    weekly = panel_values.mapping(row.get("weekly"))
    verdict = panel_values.mapping(pool_state)
    forecast = subscriptions.public_forecast(verdict.get("unspent_headroom"))
    spend_down = verdict.get("spend_down") is True
    credits_left = _pace_credits_left(
        panel_values.mapping(row.get("credits")),
        show_credits=has_credit_pool or spend_down or pool == "codex:a",
        fresh=effective_status == "fresh",
        is_stale=is_stale,
        reading_reason=reading_reason,
    )

    used_pct: float | None = None
    target_used_pct: float | None = None
    burn_pp_per_h: float | None = None
    affordable_pp_per_h: float | None = None
    headroom_pp_per_h: float | None = None
    headroom_workers: int | None = None
    reported_recent_burn: float | None = None
    reported_recent_avg_workers: float | None = None
    reported_in_flight: int | None = (
        None
        if is_stale
        else (
            in_flight
            if isinstance(in_flight, int) and not isinstance(in_flight, bool) and in_flight >= 0
            else None
        )
    )
    projected_at_reset_pct: float | None = None
    projected_unused_pct: float | None = None
    runs_out_at: str | None = None
    runs_out_before_reset_s: int | None = None
    resets_at: str | None = None
    resets_in_s: int | None = None
    target_at: str | None = None
    deadline_at: str | None = None
    exhausted = False
    status = "unknown"
    status_reason: str | None = reading_reason
    resolved_fallback = bool(verdict.get("has_fallback")) if has_fallback is None else bool(has_fallback)
    reserved_for_reviews = dispatch_pace.is_review_reserved(pool, verdict)
    acct_verdict: dict[str, Any] = dispatch_pace.account_verdict(
        {},
        now,
        pool=pool,
        has_fallback=resolved_fallback,
        reserved_for_reviews=reserved_for_reviews,
        reading_status=effective_status,
        reading_age_s=age_s,
        reading_reason=reading_reason,
    )

    weekly_ok: bool = weekly.get("status") == "ok"
    used_exact = (
        subscriptions._window_used_pct(weekly)
        if effective_status == "fresh" and weekly_ok
        else None
    )
    used_display = (
        panel_values.number(weekly.get("used_pct"))
        if effective_status == "fresh" and weekly_ok
        else None
    )
    if effective_status == "fresh":
        if weekly_ok and used_exact is not None and used_display is not None:
            used_pct = round(used_display, 1)
            reset_dt = subscriptions._moment(weekly.get("resets_at"))
            resets_at = subscriptions._iso(reset_dt) if reset_dt is not None else None
            resets_in_s = int((reset_dt - now).total_seconds()) if reset_dt is not None else None
            reset_passed = bool(weekly.get("reset_passed")) or (resets_in_s is not None and resets_in_s <= 0)
            target_dt = subscriptions._moment(verdict.get("target_at"))
            target_earlier = (
                reset_dt is not None and not reset_passed and target_dt is not None and target_dt < reset_dt
            )
            target_at = subscriptions._iso(target_dt) if target_earlier and target_dt is not None else None
            # A bound deadline can coincide with the model target and still end the forecast.
            plan_deadline = target_earlier and (
                verdict.get("target_source") == "plan" or target_dt == subscriptions._moment(verdict.get("drain_deadline_at"))
            )
            deadline_dt = target_dt if plan_deadline else reset_dt
            deadline_at = subscriptions._iso(deadline_dt) if deadline_dt is not None else None
            burn_pp_per_h = panel_values.number(forecast.get("burn_pct_per_hour"))
            verdict_required = panel_values.number(verdict.get("required_burn_pct_per_hour"))
            if target_earlier and verdict_required is not None and deadline_dt is not None and deadline_dt > now:
                affordable_pp_per_h = max(0.0, 100.0 - used_exact) * 3600.0 / (deadline_dt - now).total_seconds()
            else:
                affordable_pp_per_h = verdict_required
            target_used_pct = _weekly_should_be_used_pct(verdict, row, now)

            if not reset_passed:
                if (
                    recent_burn_pp_per_h is not None
                    and math.isfinite(recent_burn_pp_per_h)
                    and recent_burn_pp_per_h >= 0.0
                ):
                    reported_recent_burn = recent_burn_pp_per_h
                if (
                    recent_avg_workers is not None
                    and math.isfinite(recent_avg_workers)
                    and recent_avg_workers >= 0.0
                ):
                    reported_recent_avg_workers = recent_avg_workers

            verdict_row = {
                **verdict,
                "used_pct": used_display,
                "used_pct_exact": used_exact,
                "weekly_resets_at": resets_at,
                "reset_passed": reset_passed,
                "spend_down": spend_down,
                "drain_deadline_at": subscriptions._iso(deadline_dt) if plan_deadline and deadline_dt is not None else None,
            }
            acct_verdict = dispatch_pace.account_verdict(
                verdict_row,
                now,
                pool=pool,
                has_fallback=resolved_fallback,
                reserved_for_reviews=reserved_for_reviews,
                burn_pct_per_hour=burn_pp_per_h,
                use_row_burn=False,
                read_at=read_dt,
                reading_status=effective_status,
                reading_age_s=age_s,
                reading_reason=reading_reason,
                deadline_at=deadline_dt if plan_deadline else None,
            )
            v_kind = acct_verdict["verdict"]
            if v_kind == "used_up" and not reset_passed:
                exhausted = True
                projected_at_reset_pct = 100.0
                projected_unused_pct = 0.0
                runs_out_at = acct_verdict["runs_out_at"] or read_at_iso
                runs_out_before_reset_s = acct_verdict["runs_out_before_reset_s"]
                status = "runs_dry"
                status_reason = "weekly_used_up"
                headroom_pp_per_h, headroom_workers = _compute_pace_headroom(
                    affordable_pp_per_h=affordable_pp_per_h,
                    burn_pp_per_h=burn_pp_per_h,
                    recent_burn_pp_per_h=reported_recent_burn,
                    recent_avg_workers=reported_recent_avg_workers,
                    in_flight=reported_in_flight,
                    exhausted=True,
                    runs_dry=True,
                    fresh=True,
                )
            elif v_kind == "unknown" or forecast.get("status") == "unknown":
                status = "unknown"
                status_reason = str(
                    forecast.get("reason")
                    if forecast.get("status") == "unknown" and forecast.get("reason")
                    else (acct_verdict["reason"] or "recent_use_unknown")
                )
            elif v_kind == "too_fast":
                projected_unused_pct = 0.0
                projected_at_reset_pct = 100.0  # not-a-parameter: 100% exhaustion ceiling
                status, status_reason = "runs_dry", "runs_out_before_reset"
                runs_out_at = acct_verdict["runs_out_at"]
                runs_out_before_reset_s = acct_verdict["runs_out_before_reset_s"]
                headroom_pp_per_h, headroom_workers = _compute_pace_headroom(
                    affordable_pp_per_h=affordable_pp_per_h,
                    burn_pp_per_h=burn_pp_per_h,
                    recent_burn_pp_per_h=reported_recent_burn,
                    recent_avg_workers=reported_recent_avg_workers,
                    in_flight=reported_in_flight,
                    exhausted=False,
                    runs_dry=True,
                    fresh=True,
                )
            else:
                projected_unused_pct = (
                    panel_values.number(forecast.get("projected_left_pct"))
                    if panel_values.number(forecast.get("projected_left_pct")) is not None
                    else acct_verdict["projected_expire_pct"]
                )
                projected_at_reset_pct = (
                    None if projected_unused_pct is None else round(100.0 - projected_unused_pct, 1)
                )
                if v_kind == "ok":
                    status = status_reason = "on_pace"
                else:
                    status, status_reason = "leaves_unused", "unspent_headroom"
                headroom_pp_per_h, headroom_workers = _compute_pace_headroom(
                    affordable_pp_per_h=affordable_pp_per_h,
                    burn_pp_per_h=burn_pp_per_h,
                    recent_burn_pp_per_h=reported_recent_burn,
                    recent_avg_workers=reported_recent_avg_workers,
                    in_flight=reported_in_flight,
                    exhausted=False,
                    runs_dry=False,
                    fresh=True,
                )
        elif not weekly_ok:
            status = "unknown"
            status_reason = str(weekly.get("reason") or "no_weekly_window")

    announced_dt = subscriptions._moment(verdict.get("announced_reset_at")) if effective_status == "fresh" else None
    if announced_dt is not None and announced_dt <= now:  # nothing counts to the meter's later reset any more
        deadline_at = runs_out_before_reset_s = None
        acct_verdict = {**acct_verdict, "required_burn_pct_per_hour": None}
    # The sentence the pages show. ``verdict`` stays what routing reads.
    word_kind, word = subscriptions.account_word(
        acct_verdict["verdict"],
        used_pct=used_exact,
        left_at_end_pct=acct_verdict["projected_expire_pct"],
        short_s=acct_verdict["runs_out_before_reset_s"],
        back_at=announced_dt or subscriptions._moment(resets_at),
        now=now,
    )

    routing_held_reason: str | None = None
    if (
        effective_status == "fresh"
        and verdict.get("status") == "near_cap"
        and acct_verdict["verdict"] != "used_up"
    ):
        routing_held_reason = (
            panel_values.choice(verdict.get("pace_reason"), subscriptions.POOL_PACE_REASONS) or "held"
        )

    reset_credits_out: dict[str, Any] | None = None
    if effective_status == "fresh":
        rc_obs = RESET_OBSERVATIONS.read(
            pool,
            fresh=True,
            stale=False,
            used=weekly.get("used_pct") if weekly_ok and not pool.startswith("codex:") else None,
            at=reading_raw.get("read_at"),
            scheduled=weekly.get("resets_at"),
            now=now,
        )
        if rc_obs.get("status") == "ok" and isinstance(rc_obs.get("available_count"), int) and rc_obs["available_count"] > 0:
            reset_credits_out = {
                "status": "ok",
                "available_count": rc_obs["available_count"],
                "expires_at": [
                    ts for ts in (rc_obs.get("expires_at") or [])
                    if isinstance(ts, str) and ts
                ][:16],
            }
        else:
            banked = panel_values.mapping(row.get("banked_resets"))
            if banked.get("status") == "ok" and isinstance(banked.get("count"), int):
                # The entries keep passed resets, which ``count`` may already leave out: count the usable ones here.
                entries = panel_values.rows(banked.get("items"), 64)
                live = [(item.get("expires_on"), item["count"] if isinstance(item.get("count"), int) else 1)
                        for item in entries if not subscriptions.free_reset_passed(item.get("expires_on"), now)]
                left = sum(count for _day, count in live) if entries else banked["count"]
                expiries = [day for day, count in live if isinstance(day, str) and day for _ in range(count)]
                if left > 0:
                    reset_credits_out = {"status": "ok", "available_count": left, "expires_at": expiries[:16]}

    return {
        "pool": pool,
        "account": account,
        "provider": provider,
        "watch_only": watch_only,
        "verdict": acct_verdict["verdict"],
        "verdict_label": acct_verdict["verdict_label"],
        "word": word,
        "word_kind": word_kind,
        "projected_expire_pct": acct_verdict["projected_expire_pct"],
        "required_burn_pp_per_h": acct_verdict["required_burn_pct_per_hour"],
        "held_by_line": acct_verdict["held_by_line"],
        "line_starts_at": acct_verdict["line_starts_at"],
        "full_speed": acct_verdict["full_speed"],
        "routing_held_reason": routing_held_reason,
        "reset_credits": reset_credits_out,
        "has_fallback": acct_verdict["has_fallback"],
        "reserved_for_reviews": acct_verdict["reserved_for_reviews"],
        "status": status,
        "status_reason": status_reason,
        "exhausted": exhausted,
        "spend_down": spend_down,
        "used_pct": used_pct,
        "target_used_pct": target_used_pct,
        "burn_pp_per_h": burn_pp_per_h,
        "affordable_pp_per_h": affordable_pp_per_h,
        "headroom_pp_per_h": headroom_pp_per_h,
        "headroom_workers": headroom_workers,
        "recent_burn_pp_per_h": reported_recent_burn,
        "recent_avg_workers": reported_recent_avg_workers,
        "in_flight": reported_in_flight,
        "projected_at_reset_pct": projected_at_reset_pct,
        "projected_unused_pct": projected_unused_pct,
        "runs_out_at": runs_out_at,
        "runs_out_before_reset_s": runs_out_before_reset_s,
        "forecast": forecast["text"],
        "plan_problem": panel_values.choice(verdict.get("plan_problem"), subscriptions.PLAN_PROBLEMS),
        "resets_at": resets_at,
        "resets_in_s": resets_in_s,
        "announced_reset_at": subscriptions._iso(announced_dt) if announced_dt is not None else None,
        "target_at": target_at,
        "deadline_at": deadline_at,
        "five_hour": five_hour,
        "credits_left": credits_left,
        "plan": _pace_plan(panel_values.mapping(row.get("plan"))),
        "sign_in": sign_in,
        "reading": reading,
        "owner_reserve_pct": panel_values.number(verdict.get("owner_reserve_pct")),
        **({"shared_use": dict(shared_use)} if shared_use is not None else {}),
    }


def build_pace_snapshot(
    *,
    now: datetime | None = None,
    ctx: MonitorContext | None = None,
    in_flight_by_pool: Mapping[str, int | None] | None = None,
    pool_burn: Mapping[str, Any] | None = None,
    snapshot: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    pool_states: Mapping[str, Mapping[str, Any]] | None = None,
    logins: Mapping[str, Any] | None = None,
    credit_pools: list[dict[str, Any]] | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Build the compact per-account weekly pace projection from cached reader state only."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    subs_snap = subscriptions.subscriptions_snapshot(now=current_time) if snapshot is None else snapshot
    pace_cfg = subscriptions.pace_config_or_none() if config is None else config
    states = (
        subscriptions.pool_statuses(
            subs_snap,
            config=pace_cfg,
            now=current_time,
            readings=subscriptions.READINGS,
        )
        if pool_states is None
        else pool_states
    )
    if ctx is not None:
        states = subscriptions.with_announced_reset(
            states, subs_snap, subscriptions.announced_codex_reset(ctx.roots.batch_state_dir, current_time),
            config=pace_cfg, now=current_time,
        )
    public_logins = _cached_public_logins(current_time) if logins is None else panel_values.mapping(logins)
    logins_state = str(public_logins.get("state") or "unknown")
    login_by_account = {
        str(item["account"]): item
        for item in panel_values.rows(public_logins.get("accounts"), 16)
        if isinstance(item.get("account"), str)
    }
    login_servers_by_account: dict[str, list[Mapping[str, Any]]] = {}
    for item in panel_values.rows(public_logins.get("servers"), 64):
        if isinstance(item.get("account"), str):
            login_servers_by_account.setdefault(str(item["account"]), []).append(item)
    pool_flight = (
        in_flight_by_pool
        if in_flight_by_pool is not None
        else _cached_in_flight_by_pool(ctx)
    )
    burn_snapshot = (
        pool_burn
        if pool_burn is not None
        else (stored_pool_burn(ctx) if ctx is not None else {})
    )
    burn_pools = panel_values.mapping(panel_values.mapping(burn_snapshot).get("pools"))

    active_pools = subscriptions.paced_pool_ids()
    resolved_tasks = tasks_dir if tasks_dir is not None else (ctx.roots.batch_state_dir / "tasks" if ctx is not None else None)
    plan_credit_accounts = {
        str(model["account"])
        for model in panel_values.mapping(panel_values.mapping(pace_cfg).get("credit_pools")).values()
        if isinstance(model, Mapping)
        and model.get("enabled") is True
        and model.get("reading") == "plan_credits"
        and isinstance(model.get("account"), str)
    }
    accounts: list[dict[str, Any]] = []
    seen_login_keys: set[str] = set()
    fallbacks = dispatch_pace.fallback_siblings(states, current_time)
    for provider_entry in subs_snap.get("providers") or []:
        if not isinstance(provider_entry, Mapping):
            continue
        provider_id = str(provider_entry.get("provider") or "")
        for row in provider_entry.get("accounts") or []:
            if not isinstance(row, Mapping):
                continue
            account_name = row.get("account")
            if isinstance(account_name, str):
                seen_login_keys.add(_SIGN_IN_ACCOUNT_BY_ROW.get(account_name, account_name))
            if panel_values.mapping(row.get("plan")).get("ended") is True:
                continue
            if not isinstance(account_name, str) or account_name not in active_pools:
                continue
            pool_id = active_pools[account_name]
            login_key = _SIGN_IN_ACCOUNT_BY_ROW.get(account_name, account_name)
            recent_burn, recent_workers = _recent_pool_burn_inputs(
                panel_values.mapping(burn_pools.get(pool_id))
            )
            shared_use = (
                subscriptions.grok_shared_use(row, states.get(pool_id), now=current_time, tasks_dir=resolved_tasks)
                if pool_id == subscriptions.GROK_POOL else None
            )
            accounts.append(
                compute_account_pace(
                    account_name,
                    pool_id,
                    provider_id,
                    row,
                    states.get(pool_id),
                    login_row=login_by_account.get(login_key),
                    logins_state=logins_state,
                    now=current_time,
                    server_login_rows=login_servers_by_account.get(login_key),
                    in_flight=None if pool_flight is None else pool_flight.get(pool_id, 0),
                    recent_burn_pp_per_h=recent_burn,
                    recent_avg_workers=recent_workers,
                    has_credit_pool=account_name in plan_credit_accounts,
                    has_fallback=fallbacks.get(pool_id, False),
                    shared_use=shared_use,
                )
            )

    bound_s = int(subscriptions.STALE_AFTER_S)
    judged = [acct for acct in accounts if not subscriptions.is_watch_only(acct["account"])]
    fresh_stamps = [
        acct["reading"]["read_at"]
        for acct in judged
        if acct["reading"]["status"] == "fresh" and isinstance(acct["reading"]["read_at"], str)
    ]
    all_stamps = [
        acct["reading"]["read_at"]
        for acct in judged
        if isinstance(acct["reading"]["read_at"], str)
    ]
    any_stale = any(acct["reading"]["status"] == "stale" for acct in judged)
    any_unknown = any(acct["status"] == "unknown" for acct in judged)

    observed_at: str | None
    age_s: float | None
    section_state: str
    section_reason: str | None
    if not accounts:
        observed_at, age_s, section_state, section_reason = None, None, "unknown", "no_active_accounts"
    elif not fresh_stamps:
        observed_at = min(all_stamps) if all_stamps else None
        obs_dt = subscriptions._moment(observed_at)
        age_s = round(max(0.0, (current_time - obs_dt).total_seconds()), 1) if obs_dt is not None else None
        section_state = "stale" if any_stale and observed_at is not None else "unknown"
        section_reason = "stale_reading" if section_state == "stale" else "no_pace_reading"
    else:
        observed_at = min(fresh_stamps)
        obs_dt = subscriptions._moment(observed_at)
        age_s = round(max(0.0, (current_time - obs_dt).total_seconds()), 1) if obs_dt is not None else None
        if any_stale:
            section_state, section_reason = "partial", "some_accounts_stale"
        elif any_unknown:
            section_state, section_reason = "partial", "some_accounts_unknown"
        else:
            section_state, section_reason = "fresh", None

    out: dict[str, Any] = {
        "schema_version": PACE_SCHEMA_VERSION,
        "generated_at": _isoformat_z(current_time),
        "source": "subscriptions,account_logins",
        "observed_at": observed_at,
        "age_s": age_s,
        "bound_s": bound_s,
        "state": section_state,
        "reason": section_reason,
        "active_count": len(accounts),
        "accounts": accounts,
    }
    if credit_pools is not None:
        out["credit_pools"] = credit_pools
    other_server_sign_ins = [
        {
            "account": login_acct,
            "sign_in": _pace_sign_in(
                login_acct,
                None,
                logins_state,
                current_time,
                server_rows=server_rows,
            ),
        }
        for login_acct, server_rows in login_servers_by_account.items()
        if login_acct not in seen_login_keys
    ]
    if other_server_sign_ins:
        out["other_server_sign_ins"] = other_server_sign_ins
    return out


@router.get("/pace/v1")
async def state_pace(request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Compact per-account weekly subscription pace from existing reader caches only.

    Local-only (shared body-read guard), ``Cache-Control: no-store``, zero live
    network or CLI probes on request.
    """
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    payload = await asyncio.to_thread(build_pace_snapshot, ctx=ctx)
    headers = panel_values.snapshot_headers(
        payload.get("age_s"),
        payload.get("bound_s", subscriptions.STALE_AFTER_S),
        stale=payload.get("state") == "stale",
        unavailable=payload.get("state") == "unknown",
    )
    headers["Cache-Control"] = "no-store"
    return JSONResponse(content=payload, headers=headers)
