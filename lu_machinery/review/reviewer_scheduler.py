"""Deterministic, side-effect-free balancing for eligible formal reviewers.

Hard policy remains in :mod:`reviewer_resolver`.  This module intentionally
does not query Fleet Comms, CodexBar, or process state: callers pass a bounded
routing-budget snapshot and this code makes one reproducible choice from it.
Allowance observations remain diagnostic metadata. Selection uses workload,
in-flight counts and failures after eligibility, never remaining usage or pace.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from lu_machinery.fleet import credit_lane
from lu_machinery.fleet.claude_account_lane import CLAUDE_LANE, is_claude_lane_key, require_bound
from lu_machinery.review.family_exclusions import GEMINI_API_ROUTE
from lu_machinery.review.model_catalog import load_model_catalog, usage_pool_for_seat


@dataclass(frozen=True)
class RoutingMetrics:
    """The route-local signals used only after hard eligibility succeeds.

    ``quota_fresh``, ``inflight`` and ``failures`` are None when the snapshot
    does not observe them: unknown, never stored as fresh or zero (#9740 F5).
    """

    completed_input_bytes: int | None = None
    active_reserved_input_bytes: int | None = None
    quota_remaining_pct: float | None = None
    quota_fresh: bool | None = None
    inflight: int | None = None
    failures: int | None = None
    circuit_open: bool = False
    capacity_exhausted: bool = False

    @property
    def load_bytes(self) -> int | None:
        if self.completed_input_bytes is None and self.active_reserved_input_bytes is None:
            return None
        return (self.completed_input_bytes or 0) + (self.active_reserved_input_bytes or 0)


def _number(value: object, *, minimum: float = 0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        return None
    return float(value)


def _optional_integer(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def codex_account_key(candidate: Any) -> str | None:
    """The usage bucket named by the dispatch invocation; omitted resolves the live default account."""
    if candidate.route != "codex":
        return None
    from lu_machinery.review.role_resolution import invocation_codex_account

    label = invocation_codex_account(getattr(candidate, "invocation", ""), resolve_default=True)
    if label not in {"sub", "b-sub"}:
        raise ValueError("Codex review requires a subscription account")
    return "codex:b" if label == "b-sub" else "codex:a"


def agy_account_key(candidate: Any) -> str | None:
    """Account b's routing pool when the invocation or live default resolves to account b; account a is None."""
    if candidate.route != "agy":
        return None
    from lu_machinery.agent_runtime.agy_accounts import DEFAULT_AGY_ACCOUNT, agy_pool
    from lu_machinery.review.role_resolution import invocation_agy_account

    label = invocation_agy_account(getattr(candidate, "invocation", ""), resolve_default=True)
    return None if label == DEFAULT_AGY_ACCOUNT else agy_pool(label, candidate.concrete_model)


def gemini_api_provider(candidate: Any) -> str | None:
    """The Gemini API endpoint (``gemini-a``) a seat's invocation bills, or None on every other route (#3162)."""
    if candidate.route != GEMINI_API_ROUTE:
        return None
    from lu_machinery.review.role_resolution import invocation_provider

    return invocation_provider(getattr(candidate, "invocation", "")) or ""


def bind_codex_review_account(candidate: Any, snapshot: Mapping[str, object] | None) -> Any:
    """Pin an unpinned Codex review candidate's invocation to the account judged in a multi-account snapshot.

    In a routing-budget snapshot carrying ``codex_accounts`` (where both ``codex:a`` and ``codex:b`` are
    tracked), the returned invocation explicitly names ``--codex-account <label>`` (``sub`` for account a,
    ``b-sub`` for account b) so dispatch runs on the exact account whose allowance or prepaid credits the
    resolver evaluated (#2552). Snapshot-blind and single-account callers keep the catalog invocation unchanged.
    """
    if (
        candidate.route != "codex"
        or "--codex-account" in getattr(candidate, "invocation", "")
        or not isinstance(snapshot, Mapping)
        or not isinstance(snapshot.get("codex_accounts"), Mapping)
        or not snapshot["codex_accounts"]
    ):
        return candidate
    from lu_machinery.review.role_resolution import invocation_codex_account

    label = invocation_codex_account(getattr(candidate, "invocation", ""), resolve_default=True)
    return replace(candidate, invocation=f"{candidate.invocation} --codex-account {label}")


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _parse_moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else None


def _signed_pace_deficit(pace_row: object) -> float | None:
    """The pool's signed pace deficit (negative when ahead of pace), or ``None`` when it is not known."""
    if (
        not isinstance(pace_row, Mapping)
        or pace_row.get("status") != "cool"
        or pace_row.get("stale") is True
        or pace_row.get("conserve") is True
    ):
        return None
    return _finite_number(pace_row.get("pace_deficit_pct_per_hour"))


def _future_reset(
    pace_row: object, record: object, *, claude_gpt: bool, now: datetime
) -> datetime | None:
    candidates: list[object] = []
    if isinstance(pace_row, Mapping):
        candidates.extend((pace_row.get("weekly_resets_at"), pace_row.get("resets_at"), pace_row.get("target_at")))
    if isinstance(record, Mapping):
        codexbar = record.get("codexbar")
        if claude_gpt:
            windows = record.get("claude_gpt_windows")
            weekly = windows.get("weekly") if isinstance(windows, Mapping) else None
            if isinstance(weekly, Mapping):
                candidates.append(weekly.get("resets_at"))
            if isinstance(codexbar, Mapping):
                candidates.append(codexbar.get("secondary_resets_at"))
        elif isinstance(codexbar, Mapping):
            candidates.append(codexbar.get("weekly_resets_at"))
        candidates.append(record.get("resets_at"))
    for raw in candidates:
        moment = _parse_moment(raw)
        if moment is not None and moment > now:
            return moment
    return None


def bind_agy_review_account(candidate: Any, snapshot: Mapping[str, object] | None) -> Any:
    """``candidate`` on AGY account b when b ranks ahead of account a, else unchanged.

    Both Gemini and Claude/GPT models on an unpinned AGY route compare account b's own ``agy_accounts`` pool row
    (``agy:gemini:b`` or ``agy:claude_gpt:b``) against account a's corresponding meter (``agents.gemini`` for
    Gemini, or ``agents.gemini.claude_gpt_windows`` for Claude/GPT). The choice reads the routing-budget snapshot
    only: b needs its ``agy_accounts`` row (published only while the fleet has two AGY accounts), a fresh reading,
    and an open pool that is not ``near_cap``. When both accounts have fresh readings, an account in its last
    day before the reset with more than the target left goes first, earliest reset first
    (:func:`lu_machinery.dispatcher.pool_pace.in_final_day`). Otherwise the ranking is:
    (1) highest signed ``pace_deficit_pct_per_hour`` (the least ahead when both are ahead of pace; skipped
    unless both paces are known), (2) earliest future reset, (3) largest remaining room
    (any fresh b when a's reading is unknown). The bound candidate's invocation names ``--agy-account b``, so
    the dispatch runs where its capacity was judged. This is an account choice for one seat, not a seat selection
    signal.
    """
    from lu_machinery.agent_runtime.agy_accounts import agy_pool, is_claude_gpt_model
    from lu_machinery.agent_runtime.model_pause import (
        AGY_B_CLAUDE_WINDOW_LANE,
        AGY_CLAUDE_WINDOW_LANE,
        _agy_claude_windows_used_pct,
        _reading_window_passed,
        probe_timestamp_fresh,
    )
    from lu_machinery.dispatcher.pool_pace import in_final_day

    if (candidate.route != "agy"
            or "--agy-account" in getattr(candidate, "invocation", "")
            or agy_account_key(candidate) is not None
            or not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("agents"), Mapping)):
        return candidate
    claude_gpt = is_claude_gpt_model(candidate.concrete_model)
    pool_b = agy_pool("b", candidate.concrete_model)
    pool_a = agy_pool("a", candidate.concrete_model)
    accounts, pools = snapshot.get("agy_accounts"), snapshot.get("pools")
    account_b = accounts.get(pool_b) if isinstance(accounts, Mapping) else None
    pace_b = pools.get(pool_b) if isinstance(pools, Mapping) else None
    pace_a = pools.get(pool_a) if isinstance(pools, Mapping) else None
    if (
        not isinstance(account_b, Mapping)
        or credit_lane.plan_closed({"pool_pace": pace_b if isinstance(pace_b, Mapping) else {}})
        or (isinstance(pace_b, Mapping) and pace_b.get("status") == "near_cap")
    ):
        return candidate
    diagnostics = snapshot.get("diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, Mapping) else None
    now = datetime.now(UTC)
    max_age_s = credit_lane.probe_max_age_s()

    if claude_gpt:
        def claude_room(lane: str, record: Mapping[str, object]) -> float | None:
            freshness, _ = credit_lane.observation_freshness(record, diagnostics, max_age_s)
            if (
                freshness != credit_lane.FRESH
                or not probe_timestamp_fresh(record, now=now, max_age_s=max_age_s)
                or _reading_window_passed(snapshot, lane, None, now)
            ):
                return None
            used = _agy_claude_windows_used_pct(snapshot, lane=lane, now=now)
            return max(0.0, 100.0 - used) if used is not None else None

        agents = snapshot.get("agents")
        record_a: Mapping[str, object] | None = agents.get("gemini") if isinstance(agents, Mapping) else None
        room_b = claude_room(AGY_B_CLAUDE_WINDOW_LANE, account_b)
        room_a = claude_room(AGY_CLAUDE_WINDOW_LANE, record_a) if isinstance(record_a, Mapping) else None
    else:
        def room(record: Mapping[str, object]) -> float | None:
            freshness, _ = credit_lane.observation_freshness(record, diagnostics, max_age_s)
            if freshness != credit_lane.FRESH or not probe_timestamp_fresh(record, now=now, max_age_s=max_age_s):
                return None
            return credit_lane.plan_remaining_pct(record)

        record_a = _route_record(candidate, snapshot, prefer_route=True)
        room_b = room(account_b)
        room_a = room(record_a)

    if room_b is None:
        return candidate
    a_closed = (
        credit_lane.plan_closed({"pool_pace": pace_a if isinstance(pace_a, Mapping) else {}})
        or (isinstance(pace_a, Mapping) and pace_a.get("status") == "near_cap")
    )
    if room_a is None or a_closed:
        return replace(candidate, invocation=f"{candidate.invocation} --agy-account b")
    reset_b = _future_reset(pace_b, account_b, claude_gpt=claude_gpt, now=now)
    reset_a = _future_reset(pace_a, record_a, claude_gpt=claude_gpt, now=now)
    final_a, final_b = in_final_day(reset_a, room_a, now), in_final_day(reset_b, room_b, now)
    if final_a != final_b or (final_a and reset_a != reset_b):
        b_first = not final_a or (final_b and reset_a is not None and reset_b is not None and reset_b < reset_a)
        return replace(candidate, invocation=f"{candidate.invocation} --agy-account b") if b_first else candidate
    min_room = 100.0 - credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT
    def_b = _signed_pace_deficit(pace_b)
    def_a = _signed_pace_deficit(pace_a)
    if def_b is not None and def_a is not None and def_b != def_a:
        if def_b > def_a and room_b > min_room:
            return replace(candidate, invocation=f"{candidate.invocation} --agy-account b")
        if def_a > def_b and room_a > min_room:
            return candidate
    if reset_b is not None and reset_a is not None and reset_b != reset_a:
        if reset_b < reset_a and room_b > min_room:
            return replace(candidate, invocation=f"{candidate.invocation} --agy-account b")
        if reset_a < reset_b and room_a > min_room:
            return candidate
    if room_b <= room_a:
        return candidate
    return replace(candidate, invocation=f"{candidate.invocation} --agy-account b")


def _route_record(
    candidate: Any, snapshot: Mapping[str, object] | None, *, prefer_route: bool = False
) -> Mapping[str, object]:
    """``candidate``'s lane record in ``snapshot`` (empty when absent), with its pool's plan closure.

    Monitor serves a drain-plan closure (``conserve``) in its top-level ``pools`` verdict even when
    a lane record carries no ``pool_pace`` (its budget-config fallback). A non-Claude seat whose pool
    that verdict closes reads the closure on its record, as the Claude account binding already does
    (#2439).
    """
    record = _lane_record(candidate, snapshot, prefer_route=prefer_route)
    if not isinstance(snapshot, Mapping) or isinstance(record.get("pool_pace"), Mapping):
        return record
    pools = snapshot.get("pools")
    pool = _candidate_pool(candidate) if isinstance(pools, Mapping) else None
    verdict = pools.get(pool) if isinstance(pools, Mapping) and pool is not None else None
    if not isinstance(verdict, Mapping) or verdict.get("conserve") is not True:
        return record
    return {**record, "pool_pace": {"pool": pool, "conserve": True}}


def _candidate_pool(candidate: Any) -> str | None:
    """The Monitor pool a non-Claude seat draws; Claude seats read theirs through the account binding."""
    from lu_machinery.orchestration.dispatch_admission import meter_pool, subscription_meter

    if candidate.route == CLAUDE_LANE:
        return None
    if candidate.route == "codex":
        return codex_account_key(candidate)
    if agy_pool_key := agy_account_key(candidate):
        return agy_pool_key
    meter = subscription_meter(candidate.route, model=candidate.concrete_model)
    return meter_pool(meter) if meter is not None else None


def _lane_record(
    candidate: Any, snapshot: Mapping[str, object] | None, *, prefer_route: bool = False
) -> Mapping[str, object]:
    """``candidate``'s lane record in ``snapshot`` (empty when absent).

    A routing-budget snapshot's claude lane is one account's meter, so a
    candidate whose keys reach it reads only an account-bound snapshot
    (``claude_account_lane.bind_snapshot``), whose claude records, canonical
    or alias (``claude-<model>``, ``anthropic``), are all the bound account's
    (#10770). A candidate with any such key raises ``AccountRequired`` on an
    unbound snapshot rather than reading a meter or its absence. A flat
    health map holds no meter and is read as is.
    """
    if not isinstance(snapshot, Mapping) or gemini_api_provider(candidate) is not None:
        return {}  # the API credit has no lane: ``opencode`` is DeepSeek's and ``google`` is AGY's
    keys = (
        candidate.name, candidate.route, candidate.concrete_model, getattr(candidate, "family", ""),
        *sorted(candidate.health_keys),
    )
    catalog = load_model_catalog()
    if prefer_route or usage_pool_for_seat(candidate.route, catalog) != candidate.route:
        # Allowance belongs to the canonical seat; model health aliases must
        # not hide an exhausted shared window. Aliases remain a fallback.
        keys = (candidate.route, *keys)
    agents = snapshot.get("agents")
    if agy_pool_key := agy_account_key(candidate):
        # AGY account b reads only its own row, never account a's meter or flat health alias.
        if not isinstance(agents, Mapping):
            # A legacy flat map labels account b only under its own pool key, as codex:b below.
            status = snapshot.get(agy_pool_key)
            return {"status": status.strip().lower()} if isinstance(status, str) else {}
        accounts = snapshot.get("agy_accounts")
        record = accounts.get(agy_pool_key) if isinstance(accounts, Mapping) else None
        return record if isinstance(record, Mapping) else {}
    if not isinstance(agents, Mapping):
        # Account b must never inherit account a's flat health alias.
        if codex_account_key(candidate) == "codex:b":
            status = snapshot.get("codex:b")
            return {"status": status.strip().lower()} if isinstance(status, str) else {}
        # Legacy injected maps carry status labels without allowance observations.
        for key in keys:
            status = snapshot.get(key)
            if isinstance(status, str):
                return {"status": status.strip().lower()}
        return {}
    account_key = codex_account_key(candidate)
    if account_key:
        accounts = snapshot.get("codex_accounts")
        record = accounts.get(account_key) if isinstance(accounts, Mapping) else agents.get(account_key)
        if isinstance(record, Mapping):
            return record
        if account_key == "codex:b":
            return {}
    agents = credit_lane.shared_usage_agents(agents, catalog=catalog)
    if candidate.route == CLAUDE_LANE or any(is_claude_lane_key(key) for key in keys):
        require_bound(snapshot, reading=f"reviewer candidate {candidate.name}")
    for key in keys:
        record = agents.get(key)
        if isinstance(record, Mapping):
            return record
    return {}


def _quota_remaining(record: Mapping[str, object], scheduler: Mapping[str, object]) -> float | None:
    """The owner's tightest plan window; a scheduling-only observation can only tighten it."""
    plan = credit_lane.plan_remaining_pct(record)
    scheduling = _number(scheduler.get("quota_remaining_pct"))
    known = [value for value in (plan, scheduling) if value is not None]
    return min(known) if known else None


def _quota_fresh(record: Mapping[str, object], scheduler: Mapping[str, object], diagnostics: object) -> bool | None:
    """Scheduler-provided ``quota_stale`` first, else the owner's observation freshness; unknown is None."""
    stale = scheduler.get("quota_stale")
    if isinstance(stale, bool):
        return not stale
    freshness, _ = credit_lane.observation_freshness(
        record,
        diagnostics if isinstance(diagnostics, Mapping) else None,
        credit_lane.probe_max_age_s(),
    )
    return {credit_lane.FRESH: True, credit_lane.STALE: False}.get(freshness)


def metrics_for(candidate: Any, snapshot: Mapping[str, object] | None) -> RoutingMetrics:
    """Extract route-local scheduler metrics from one API snapshot; unobserved values stay None."""
    record = _route_record(candidate, snapshot)
    diagnostics = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else None
    runtime = record.get("runtime") if isinstance(record.get("runtime"), Mapping) else {}
    scheduler = record.get("scheduler") if isinstance(record.get("scheduler"), Mapping) else {}
    in_flight = snapshot.get("in_flight") if isinstance(snapshot, Mapping) else None
    # A snapshot ``in_flight`` map is an observation: an absent route there ran nothing.
    flight_key = "codex:b" if codex_account_key(candidate) == "codex:b" else candidate.route
    inflight_value = in_flight.get(flight_key, 0) if isinstance(in_flight, Mapping) else None
    if agy_account_key(candidate):
        # AGY account b counts only its own pool's tasks, published on its row; absent stays unknown.
        inflight_value = record.get("in_flight")

    completed = scheduler.get("completed_input_bytes", record.get("completed_input_bytes"))
    reserved = scheduler.get("active_reserved_input_bytes", record.get("active_reserved_input_bytes"))
    failures = scheduler.get("failures", runtime.get("error", record.get("failures")))
    circuit_open = bool(scheduler.get("circuit_open", record.get("circuit_open", runtime.get("circuit_open", False))))
    return RoutingMetrics(
        completed_input_bytes=_optional_integer(completed),
        active_reserved_input_bytes=_optional_integer(reserved),
        quota_remaining_pct=_quota_remaining(record, scheduler),
        quota_fresh=_quota_fresh(record, scheduler, diagnostics),
        inflight=_optional_integer(scheduler.get("inflight", inflight_value)),
        failures=_optional_integer(failures),
        circuit_open=circuit_open,
        capacity_exhausted=bool(scheduler.get("capacity_exhausted", False)),
    )


def circuit_exclusion_reason(candidate: Any, snapshot: Mapping[str, object] | None) -> str | None:
    """Return a hard operational exclusion without balancing candidates."""
    metrics = metrics_for(candidate, snapshot)
    if metrics.circuit_open:
        return "route circuit is open — transport is operationally unavailable"
    if metrics.capacity_exhausted:
        return "credential bucket has no unreserved concurrency slot"
    return None


def stable_tie_break(*, exact_head: str | None, policy_version: str, candidate_name: str) -> str:
    """Stable final tie-break; never derive traffic from YAML insertion order."""
    material = "\0".join((exact_head or "no-exact-head", policy_version, candidate_name))
    return sha256(material.encode("utf-8")).hexdigest()


def selection_key(
    candidate: Any, *, snapshot: Mapping[str, object] | None, exact_head: str | None, policy_version: str
) -> tuple[object, ...]:
    """Return a total order for candidates that already passed every hard gate."""
    metrics = metrics_for(candidate, snapshot)
    weight = float(candidate.capacity_weight)
    load = metrics.load_bytes
    load_unknown = load is None
    normalized_load = (load / weight) if load is not None else 0.0
    return (
        load_unknown,
        normalized_load,
        (metrics.inflight is None, metrics.inflight or 0),
        (metrics.failures is None, metrics.failures or 0),
        stable_tie_break(exact_head=exact_head, policy_version=policy_version, candidate_name=candidate.name),
    )
