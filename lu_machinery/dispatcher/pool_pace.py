"""The account an unpinned dispatch runs on: the eligible route furthest behind pace.

Owner order 2026-12-05: every paid pool should be used up at its target, and the choice is code,
never a person or a model. Monitor publishes each pool's pace on ``/api/state/routing-budget``:
``pools`` (weekly subscription windows, :func:`lu_machinery.api.subscriptions.pool_status`) and
``credit_pools`` (:func:`lu_machinery.api.subscriptions.credit_pool_status`), both computed with the
reset models in ``lu_machinery/config/pool_pace.yaml``. ``pace_deficit_pct_per_hour`` is the burn the
pool needs to reach its target minus its current burn; above zero the pool is behind.

:func:`choose` reads that snapshot (cache-only, the same reader as the shadow funding selector) and
picks, among the routes of the dispatch's agent, the one whose usable pools have the largest
positive deficit. Hard filters come first: a used-up or reserved pool (``near_cap``) is unusable,
and ``refusal(label)`` applies the same admission gates a pinned label meets (binding, plan and
model pauses, credit period, recent rate limits). A credit pool that only API or batch jobs can
spend (``use: api_batch``) is never a route. Anything unknown keeps the default account: an
unreadable, old or malformed snapshot, a subscription pool whose pace is unknown, no route behind pace, or a
tie that does not include the default. A tie including the default keeps the default; any other
tie takes the first label in sorted order. The returned record lists every candidate's inputs.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

SCHEMA = "account-choice.v1"
# The routing-budget snapshot is cached by Monitor; older than this, its pace is not current.
MAX_BUDGET_AGE_S = 900.0
_POOL_FIELDS = ("status", "pace_reason", "target_model", "target_at", "required_burn_pct_per_hour",
                "burn_pct_per_hour", "pace_deficit_pct_per_hour", "in_flight", "extra_workers")


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else None


def _routes(agent: str, budget: Mapping[str, Any]) -> dict[str, list[tuple[str, str, Mapping[str, Any]]]] | None:
    """Route label -> (kind, pool id, row) for every pool the agent's dispatches draw on.

    ``None`` when a present ``pools`` or ``credit_pools`` value, a row or a row's route is
    malformed: such a row could belong to any route, so no route can be ranked against it.
    """
    routes: dict[str, list[tuple[str, str, Mapping[str, Any]]]] = {}
    for kind, key in (("subscription", "pools"), ("credit", "credit_pools")):
        if key not in budget:
            continue
        rows = budget[key]
        if not isinstance(rows, Mapping):
            return None
        for pool, row in rows.items():
            if not isinstance(pool, str) or not isinstance(row, Mapping):
                return None
            route = row.get("route")
            if route is not None and not (
                    isinstance(route, Mapping) and isinstance(route.get("agent"), str)
                    and isinstance(route.get("account"), str)):
                return None
            if kind == "credit" and row.get("use") != "dispatch":
                continue  # API credits never pay for agent CLI work
            if route is not None and route["agent"] == agent:
                routes.setdefault(route["account"], []).append((kind, pool, row))
    return routes


def _pool_inputs(row: Mapping[str, Any]) -> dict[str, Any]:
    return {field: row.get(field) for field in _POOL_FIELDS if field in row}


def choose(
    agent: str,
    default: str,
    budget: Mapping[str, Any] | None,
    refusal: Callable[[str], str | None],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The account choice record; ``chosen`` is the label to run on, ``source`` ``pace`` or ``default``.

    ``budget`` is the routing-budget snapshot, or ``None`` when it could not be read.
    ``refusal(label)`` returns why the label cannot run this dispatch now, or ``None``.
    """
    now = now or datetime.now(UTC)
    record: dict[str, Any] = {"schema": SCHEMA, "agent": agent, "default": default, "chosen": default,
                              "source": "default", "reason": None, "budget_generated_at": None, "candidates": {}}

    def keep_default(reason: str) -> dict[str, Any]:
        record["reason"] = reason
        return record

    if budget is None:
        return keep_default("budget_unreadable")
    generated = _moment(budget.get("generated_at"))
    record["budget_generated_at"] = budget.get("generated_at") if generated is not None else None
    if generated is None or not 0 <= (now - generated).total_seconds() <= MAX_BUDGET_AGE_S:
        return keep_default("budget_stale")
    routes = _routes(agent, budget)
    if routes is None:
        return keep_default("budget_malformed")
    if not routes:
        return keep_default("no_paced_route")

    deficits: dict[str, float] = {}
    unknown: list[str] = []
    for label in sorted(routes):
        candidate: dict[str, Any] = {"pools": {}, "deficit_pct_per_hour": None, "excluded": None}
        record["candidates"][label] = candidate
        usable: list[float] = []
        pace_unknown = False
        for kind, pool, row in routes[label]:
            candidate["pools"][pool] = {"kind": kind, **_pool_inputs(row)}
            deficit = _number(row.get("pace_deficit_pct_per_hour"))
            if row.get("status") == "near_cap":
                continue
            if row.get("status") == "cool" and deficit is not None and (kind == "credit" or row.get("target_model")):
                usable.append(deficit)
            elif kind == "subscription":
                pace_unknown = True  # an unmeasured credit pool adds nothing; an unknown window is unknown
        if not usable and not pace_unknown:
            candidate["excluded"] = "no_capacity"
            continue
        if (why := refusal(label)) is not None:
            candidate["excluded"] = f"refused: {why}"
            continue
        if pace_unknown:
            candidate["excluded"] = "pace_unknown"
            unknown.append(label)
            continue
        candidate["deficit_pct_per_hour"] = deficits[label] = max(usable)
    if unknown:
        return keep_default("pace_unknown:" + ",".join(unknown))
    behind = {label: deficit for label, deficit in deficits.items() if deficit > 0}
    if not behind:
        return keep_default("none_behind_pace")
    top = max(behind.values())
    leaders = sorted(label for label, deficit in behind.items() if deficit == top)
    chosen = default if default in leaders else leaders[0]
    record.update(chosen=chosen, source="pace", reason="largest_deficit")
    return record


def summary(record: Mapping[str, Any]) -> str:
    """One stderr line naming the choice and every candidate's deficit or exclusion."""
    parts = []
    for label, candidate in (record.get("candidates") or {}).items():
        deficit = candidate.get("deficit_pct_per_hour")
        parts.append(f"{label} {deficit:+.3f}%/h" if isinstance(deficit, float) else f"{label} {candidate.get('excluded')}")
    detail = "; ".join(parts) or "no candidates"
    return (f"dispatcher: {record.get('agent')} account {record.get('chosen')} ({record.get('source')}: "
            f"{record.get('reason')}; {detail})")
