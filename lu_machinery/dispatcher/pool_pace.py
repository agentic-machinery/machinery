"""The account an unpinned dispatch runs on: the eligible route furthest under its pace (min-max).

Owner order 2026-12-05: every paid pool should be used up at its target, and the choice is code,
never a person or a model. Monitor publishes each pool's pace on ``/api/state/routing-budget``:
``pools`` (weekly subscription windows, :func:`lu_machinery.api.subscriptions.pool_status`) and
``credit_pools`` (:func:`lu_machinery.api.subscriptions.credit_pool_status`), both computed with the
reset models in ``lu_machinery/config/pool_pace.yaml``. ``pace_deficit_pct_per_hour`` is the burn the
pool needs to reach its target minus its current burn; above zero the pool is behind.

:func:`choose` reads that snapshot (cache-only, the same reader as the shadow funding selector) and
picks, among the routes of the dispatch's agent, the one whose usable pools have the highest signed
deficit: the most behind pace or, when every route is ahead of pace, the least ahead, so no account
runs dry while a sibling still has room (#2906). Equal deficits take the earliest future reset, then
the most remaining room, then the default, then the first label in sorted order.

A subscription window in its last day goes before all of that (:func:`in_final_day`, owner order
2026-12-20): what it has left is lost at the reset, so it takes the work first, earliest reset first,
even when its own or a sibling's pace is unknown.

An account ahead of its even line (:func:`line`, operator order 2026-12-24) is taken only when no other
account can be: admission lets ordinary new work wait there until the line has caught up.

Hard filters come first: a used-up or reserved pool (``near_cap``) is unusable, and
``refusal(label)`` applies the same admission gates a pinned label meets (binding, plan and
model pauses, credit period, recent rate limits). A credit pool that only API or batch jobs can
spend (``use: api_batch``) is never a route. Anything unknown keeps the default account: an
unreadable, old or malformed snapshot, or, with no account in its last day, an eligible subscription
pool whose pace is unknown. So does
having no eligible route (``none_behind_pace``). The returned record lists every candidate's inputs; the
sign of the chosen ``deficit_pct_per_hour`` tells a route behind pace from the least-ahead one.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

SCHEMA = "account-choice.v1"
# The routing-budget snapshot is cached by Monitor; older than this, its pace is not current.
MAX_BUDGET_AGE_S = 900.0
# Owner order 2026-12-20: in the last 24 hours before a reset, spend the allowance down to about 5% left.
FINAL_DAY_HOURS, TARGET_LEFT_PCT = 24.0, 5.0
# Operator order 2026-12-24: further ahead of its even line than this, an account takes no ordinary new work.
LINE_TOLERANCE_PCT = 1.0  # not-a-parameter: one step of the meters, which report whole points
_POOL_FIELDS = ("status", "pace_reason", "target_model", "target_at", "weekly_resets_at", "resets_at",
                "used_pct", "required_burn_pct_per_hour", "burn_pct_per_hour",
                "pace_deficit_pct_per_hour", "in_flight", "extra_workers",
                "spend_down", "credit_balance", "headroom_source")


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


def is_current(budget: Mapping[str, Any] | None, now: datetime) -> bool:
    """Whether the routing-budget snapshot is readable and recent enough to rank by."""
    generated = _moment(budget.get("generated_at")) if budget is not None else None
    return generated is not None and 0 <= (now - generated).total_seconds() <= MAX_BUDGET_AGE_S


def subscription_rows(agent: str, budget: Mapping[str, Any] | None, now: datetime) -> dict[str, Mapping[str, Any]]:
    """Keep negative and unknown verdicts for exclusion. Only trust rows from a current snapshot."""
    if budget is None or not is_current(budget, now):
        return {}
    return {label: row for label, pools in (_routes(agent, budget) or {}).items()
            for kind, _pool, row in pools if kind == "subscription"}


def funded(row: Mapping[str, Any]) -> bool:
    """Only a measured, spendable credit balance qualifies for the trial preference."""
    return (row.get("spend_down") is True and row.get("status") == "cool" and row.get("stale") is not True
            and row.get("spend_allowed") is not False and (_number(row.get("credit_balance")) or 0) > 0)


def measured_deficit(row: Mapping[str, Any] | None) -> float | None:
    """Required burn minus measured burn (%/h): positive is behind pace. ``None`` when either is unknown.

    Unlike ``pace_deficit_pct_per_hour`` it also exists for a ``spend_down`` pool, whose published deficit is null.
    """
    if not row or row.get("status") != "cool" or row.get("stale") is True:
        return None
    required, burn = (_number(row.get(f"{name}_pct_per_hour")) for name in ("required_burn", "burn"))
    if required is None or burn is None:
        return _number(row.get("pace_deficit_pct_per_hour")) if "burn_pct_per_hour" not in row else None
    return _number(required - burn)


def _pool_inputs(row: Mapping[str, Any]) -> dict[str, Any]:
    return {field: row.get(field) for field in _POOL_FIELDS if field in row}


def _pool_reset(row: Mapping[str, Any], now: datetime) -> datetime | None:
    for field in ("weekly_resets_at", "resets_at", "target_at"):
        moment = _moment(row.get(field))
        if moment is not None and moment > now:
            return moment
    return None


def _used(row: Mapping[str, Any]) -> float | None:
    """The weekly use, unrounded where Monitor sends it."""
    exact = _number(row.get("used_pct_exact"))
    return _number(row.get("used_pct")) if exact is None else exact


def _pool_room(row: Mapping[str, Any]) -> float | None:
    used = _used(row)
    return 100.0 - used if used is not None and 0.0 <= used <= 100.0 else None


def in_final_day(reset: datetime | None, room: float | None, now: datetime) -> bool:
    """Whether a weekly window resets within a day and still has more than the target left to spend."""
    return (reset is not None and room is not None and room > TARGET_LEFT_PCT
            and 0 < (reset - now).total_seconds() <= FINAL_DAY_HOURS * 3600.0)


def line(row: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """The pool's use beside its even line: all of it spread evenly from the last real reset to the next one.

    A bound drain plan's deadline ends the line instead of the reset, and after it the line stays at its end.
    An unused week without a reset time has not begun: nothing in it is ahead. ``starts_at`` is when an account that is
    more than ``LINE_TOLERANCE_PCT`` ahead takes ordinary new work again if nothing more is spent; it is None
    for an account that takes it now. Without a current reading ``unknown`` says why, and nobody waits for it.
    A pool that spends down credits has no line, and in its last day (:func:`in_final_day`) nothing holds a pool.
    """
    if row.get("spend_down") is True:
        return {"starts_at": None}
    used, start = _used(row), _moment(row.get("window_started_at"))
    reset = _moment(row.get("weekly_resets_at"))
    deadline = _moment(row.get("drain_deadline_at"))
    if row.get("status") == "unknown" or used is None:
        return {"unknown": str(row.get("pace_reason") or "no_reading"), "starts_at": None}
    if used == 0 and reset is None:
        return {"used_pct": used, "line_pct": 0.0, "starts_at": None}
    if start is None or reset is None or not start <= now < reset:
        return {"unknown": "no_window", "starts_at": None}
    end = deadline if deadline is not None and deadline > start else reset
    line_pct = round(100.0 * min(1.0, (now - start) / (end - start)), 1)
    result: dict[str, Any] = {"used_pct": round(used, 1), "line_pct": line_pct, "starts_at": None}
    opens = start + (end - start) * ((used - LINE_TOLERANCE_PCT) / 100.0)
    if 100.0 - used > TARGET_LEFT_PCT:
        opens = min(opens, reset - timedelta(hours=FINAL_DAY_HOURS))
    if opens > now:
        result["starts_at"] = opens.isoformat(timespec="seconds").replace("+00:00", "Z")
    return result


def rank_key(
    final_day: bool, deficit: float, reset: datetime | None, room: float | None,
) -> tuple[tuple[int, float], float, tuple[int, float], tuple[int, float]]:
    """Sort key (smaller is preferred): final day by earliest reset, highest deficit, earliest reset, most room."""
    return (
        (0, reset.timestamp()) if final_day and reset is not None else (1, 0.0),
        -deficit,
        (0, reset.timestamp()) if reset is not None else (1, 0.0),
        (0, -room) if room is not None else (1, 0.0),
    )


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

    ranked: dict[str, tuple[bool, float, datetime | None, float | None]] = {}
    unknown: list[str] = []
    on_line: dict[str, tuple[bool, float, datetime | None, float | None]] = {}  # pace unknown, but not ahead of its line
    for label in sorted(routes):
        candidate: dict[str, Any] = {"pools": {}, "deficit_pct_per_hour": None, "excluded": None, "starts_at": None}
        record["candidates"][label] = candidate
        usable: list[tuple[bool, float, datetime | None, float | None]] = []
        pace_unknown = follows_line = False
        for kind, pool, row in routes[label]:
            candidate["pools"][pool] = {"kind": kind, **_pool_inputs(row)}
            deficit = _number(row.get("pace_deficit_pct_per_hour"))
            reset, room = _pool_reset(row, now), _pool_room(row)
            if kind == "subscription":
                even = line(row, now)
                candidate["starts_at"] = even["starts_at"]
                follows_line = row.get("status") == "cool" and "used_pct" in even and even["starts_at"] is None
            final_day = kind == "subscription" and in_final_day(reset, room, now)
            if row.get("status") == "near_cap":
                continue
            if kind == "subscription" and row.get("spend_down") is True:
                credit_balance = _number(row.get("credit_balance"))
                if row.get("status") == "cool" and credit_balance is not None and credit_balance > 0:
                    effective_deficit = max(0.0, deficit) if deficit is not None else 0.0
                    usable.append((final_day, effective_deficit, reset, room))
                else:
                    pace_unknown = True
                continue
            # A cool row has a fresh reading, and in its last day the reset decides: a missing pace does not exclude it.
            if (row.get("status") == "cool" and (deficit is not None or final_day)
                    and (kind == "credit" or row.get("target_model"))):
                usable.append((final_day, deficit if deficit is not None else -math.inf, reset, room))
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
            if follows_line:
                on_line[label] = (False, -math.inf, reset, room)
            continue
        best = min(usable, key=lambda item: rank_key(*item))
        ranked[label] = best
        candidate["final_day"] = best[0]
        candidate["deficit_pct_per_hour"] = best[1] if math.isfinite(best[1]) else None
    default_waits = (record["candidates"].get(default) or {}).get("starts_at") is not None
    if default_waits:  # new work would only wait there: an account on its line takes it, its burn measured or not
        ranked.update(on_line)
        if any(record["candidates"][label]["starts_at"] is None for label in ranked):
            unknown = []
    if unknown and not any(rank[0] for rank in ranked.values()):  # a proven last-day account needs no sibling's pace
        return keep_default("pace_unknown:" + ",".join(unknown))
    if not ranked:
        return keep_default("none_behind_pace")
    ahead = {label for label in ranked if record["candidates"][label]["starts_at"] is not None}
    chosen = min(ranked, key=lambda label: (
        label in ahead, *rank_key(*ranked[label]), 0 if label == default else 1, label))
    record.update(chosen=chosen, source="pace",
                  reason="default_ahead_of_line" if default_waits and chosen in on_line else "largest_deficit")
    return record


def summary(record: Mapping[str, Any]) -> str:
    """One stderr line naming the choice and every candidate's deficit or exclusion."""
    parts = []
    for label, candidate in (record.get("candidates") or {}).items():
        deficit = candidate.get("deficit_pct_per_hour")
        parts.append(f"{label} {deficit:+.3f}%/h" if isinstance(deficit, float) else f"{label} {candidate.get('excluded') or 'last day, pace unknown'}")
        if candidate.get("starts_at"):
            parts[-1] += f", ahead of its line until {candidate['starts_at']}"
    detail = "; ".join(parts) or "no candidates"
    return (f"dispatcher: {record.get('agent')} account {record.get('chosen')} ({record.get('source')}: "
            f"{record.get('reason')}; {detail})")
