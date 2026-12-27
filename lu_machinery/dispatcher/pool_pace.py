"""One subscription account verdict and account choice rule for Monitor, pages, and dispatch.

Owner order 2026-12-05 and 2026-12-25 (#3584): every paid pool should be used before its reset,
and the verdict and account choice live in one place:

* **Verdict** (:func:`account_verdict`, :func:`pool_verdicts`): computed from the measured burn
  of the last three hours (``VERDICT_BURN_WINDOW_HOURS``): ``ok``, ``too_fast`` (empties before
  the reset), ``too_slow`` (more than ``TOO_SLOW_EXPIRE_PCT`` = 8 % would expire unused),
  ``used_up``, or ``unknown``. Carries ``projected_expire_pct``, ``runs_out_at``, and
  ``required_burn_pct_per_hour``.
* **36-hour full-speed rule** (:func:`in_full_speed_window`, :func:`line`): an account resetting
  within 36 hours (``FALLBACK_FULL_SPEED_HOURS``) that has another usable account of the same kind
  to fall back on (:func:`fallback_siblings`) runs at full speed; the even line does not hold it
  back. Without a fallback sibling, the existing 24-hour final-day rule (:func:`in_final_day`)
  applies. A ``too_slow`` verdict also wins over the even line, at any distance from the reset.
* **Account choice** (:func:`choose`): the account that resets first is used first. An account that is
  ``too_fast`` gives up that place to a sibling measured ``ok`` or ``too_slow`` that can take the work now.

  A sibling cannot take it now while it is kept for reviews (:func:`is_review_reserved`, currently
  ``agy:gemini:b``), ahead of its even line, or at or below ``TARGET_LEFT_PCT`` remaining. Equal resets break
  ties by highest pace deficit, most remaining room, default label, then sorted label. The record's ``reason``
  names the first of these rules that separates the chosen account from the next best (``CHOICE_RULES``).

Hard filters come first: a used-up or reserved pool (``near_cap``) is unusable, and
``refusal(label)`` applies the same admission gates a pinned label meets (binding, plan and
model pauses, credit period, recent rate limits). A credit pool that only API or batch jobs can
spend (``use: api_batch``) is never a route. Anything unknown keeps the default account: an
unreadable, old or malformed snapshot, or, with no account in its full-speed window, an eligible
subscription pool whose pace is unknown. So does having no eligible route (``none_behind_pace``).
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError, configured_state_root

SCHEMA = "account-choice.v1"
# The routing-budget snapshot is cached by Monitor; older than this, its pace is not current.
MAX_BUDGET_AGE_S = 900.0
# Owner order 2026-12-20: in the last 24 hours before a reset, spend the allowance down to about 5% left.
FINAL_DAY_HOURS, TARGET_LEFT_PCT = 24.0, 5.0
# Owner rule 2026-12-25 (#3584): within 36 hours of reset with another usable account of the same kind,
# run at full speed and do not let the even line hold the account back.
FALLBACK_FULL_SPEED_HOURS = 36.0  # not-a-parameter: owner rule (#3584)
# Owner rule 2026-12-25 (#3584): verdict window (3h burn) and expiring-allowance threshold (>8% -> too_slow).
VERDICT_BURN_WINDOW_HOURS = 3.0  # not-a-parameter: owner rule (#3584)
TOO_SLOW_EXPIRE_PCT = 8.0  # not-a-parameter: owner rule (#3584)
# Same exhaustion floor and early-runout tolerance as Monitor's routing verdict.
EXHAUSTED_USED_PCT = 99.0  # not-a-parameter: routing near-cap line (#2216)
EARLY_RUNOUT_TOLERANCE_S = 3600.0  # not-a-parameter: runs out >1h before reset
_MAX_ETA_S = 400 * 86400.0  # not-a-parameter: beyond any monthly or weekly window
# Operator order 2026-12-24: further ahead of its even line than this, an account takes no ordinary new work.
LINE_TOLERANCE_PCT = 1.0  # not-a-parameter: one step of the meters, which report whole points
# Owner rule 2026-12-27 (#3584): resets within one hour count as equal; announced resets target 95% at T-2h.
RESET_TIE_WINDOW_S = 3600.0  # not-a-parameter: equal-deadline cluster window (#3584)
ANNOUNCED_RESET_RESERVE_HOURS = 2.0  # not-a-parameter: target reached 2h before announced reset (#3584)
DEFAULT_ANNOUNCED_TARGET_PCT = 95.0  # not-a-parameter: remaining 5% stays for reviews until reset (#3584)
LOCAL_OVERRIDES_ENV = "LU_ACCOUNT_PACE_OVERRIDES"
_OVERRIDE_RESET_TOLERANCE_S = 300.0  # not-a-parameter: window_resets_at match tolerance
_OVERRIDES_MAX_DEPTH = 16  # not-a-parameter: JSON parser depth bound for local override file
_ANNOUNCED_RESET_CAP_PCT = 99.5  # not-a-parameter: final-2h announced-reset ceiling (#3584)
_OVERRIDE_KEYS = frozenset({
    "announced_reset_at", "announced_target_pct", "outside_points", "outside_until",
    "outside_used_at_start", "used_at_start", "window_resets_at",
})

VERDICTS = ("ok", "too_fast", "too_slow", "used_up", "unknown")
VERDICT_LABELS: dict[str, str] = {
    "ok": "ok",
    "too_fast": "too fast",
    "too_slow": "too slow",
    "used_up": "used up",
    "unknown": "unknown",
}

# What each place of the sort key in :func:`choose` is called when it decides, in the order of the key.
CHOICE_RULES = ("sibling_kept_for_reviews", "sibling_ahead_of_line", "sibling_too_fast", "full_speed_window",
                "sibling_at_target", "earliest_reset", "largest_deficit", "most_room", "default_account", "first_label")
# Every reason of a paced choice: a rule, no second account to compare with, or the default waiting on its line.
CHOICE_REASONS = frozenset({*CHOICE_RULES, "only_eligible", "default_ahead_of_line"})

_POOL_FIELDS = ("status", "pace_reason", "target_model", "target_at", "weekly_resets_at", "resets_at",
                "used_pct", "required_burn_pct_per_hour", "burn_pct_per_hour", "burn_3h_pct_per_hour",
                "pace_deficit_pct_per_hour", "in_flight", "extra_workers",
                "spend_down", "credit_balance", "headroom_source", "reserved_for_reviews", "has_fallback",
                "announced_reset_at", "announced_target_pct", "outside_points", "outside_until")


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _moment(value: object) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        try:
            return value.astimezone(UTC)
        except OverflowError:
            return None
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.astimezone(UTC) if moment.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def pool_kind(pool_id: str | None, row: Mapping[str, Any] | None = None) -> str | None:
    """Group accounts of the same kind so fallback siblings are matched accurately.

    A two-part ``provider:account`` key (single-character account suffix such as ``:a``/``:b``) groups
    by provider; a quota-group key (``provider:group`` or ``provider:group:account``) groups by
    ``provider:group``. Synthetic pool keys without ``:`` fall back to ``row["route"]["agent"]``.
    """
    if isinstance(pool_id, str) and ":" in pool_id:
        parts = pool_id.split(":")
        if len(parts) >= 2 and len(parts[1]) > 1:
            return f"{parts[0]}:{parts[1]}"
        return parts[0]
    if isinstance(row, Mapping):
        route = row.get("route")
        if isinstance(route, Mapping):
            agent = route.get("agent")
            if isinstance(agent, str) and agent:
                return agent
    return pool_id if isinstance(pool_id, str) and pool_id else None


def is_review_reserved(pool_id: str | None, row: Mapping[str, Any] | None = None) -> bool:
    """Whether an account is kept for reviews (configured via ``reserved_for_reviews`` in ``pool_pace.yaml``)."""
    del pool_id
    return isinstance(row, Mapping) and row.get("reserved_for_reviews") is True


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


def load_local_overrides(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read optional per-account announced-reset and outside-work overrides. Missing or invalid returns ``{}``."""
    if path is None:
        if (env_val := os.environ.get(LOCAL_OVERRIDES_ENV)) is not None:
            path = Path(env_val) if env_val.strip() else None
        else:
            try:
                root = configured_state_root()
            except MachineryConfigError:
                root = None
            path = root / "account_pace_overrides.json" if root is not None else None
        if path is None:
            return {}
    try:
        raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_OVERRIDES_MAX_DEPTH)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    return {pool: {k: v for k, v in entry.items() if k in _OVERRIDE_KEYS}
            for pool, entry in raw.items() if isinstance(pool, str) and isinstance(entry, Mapping)}


def _window_matches(row: Mapping[str, Any], reset: datetime | None) -> bool:
    if "window_resets_at" not in row or row["window_resets_at"] is None:
        return True
    bound = _moment(row["window_resets_at"])
    return bound is not None and reset is not None and abs((bound - reset).total_seconds()) <= _OVERRIDE_RESET_TOLERANCE_S


def _active_announced_reset(row: Mapping[str, Any], reset: datetime | None, now: datetime) -> tuple[datetime, float] | None:
    """Return ``(announced_reset_at, target_pct_2h_before)`` when an announced earlier reset is active."""
    ann = _moment(row.get("announced_reset_at"))
    if ann is None or now >= ann or (reset is not None and ann >= reset) or not _window_matches(row, reset):
        return None
    target = _number(row.get("announced_target_pct"))
    return ann, (target if target is not None and 0.0 < target <= 100.0 else DEFAULT_ANNOUNCED_TARGET_PCT)


def _active_outside_points(
    row: Mapping[str, Any], reset: datetime | None, now: datetime, raw_used: float | None = None,
) -> float:
    """Remaining percentage points reserved for outside work; expires at ``outside_until`` or the reset."""
    points, until = _number(row.get("outside_points")), _moment(row.get("outside_until"))
    if (points is None or until is None or not 0.0 < points <= 100.0 or not _window_matches(row, reset)
            or now >= (min(until, reset) if reset is not None else until)):
        return 0.0
    used = _used(row) if raw_used is None else raw_used
    start_used = _number(row.get("outside_used_at_start") if "outside_used_at_start" in row else row.get("used_at_start"))
    if used is not None and start_used is not None and 0.0 <= start_used <= 100.0:
        return max(0.0, points - max(0.0, used - start_used))
    return points


def apply_local_overrides(statuses: dict[str, dict[str, Any]], now: datetime, *, path: Path | None = None) -> None:
    """Merge active announced-reset and outside-work overrides into Monitor's pool rows once."""
    for pool, entry in load_local_overrides(path).items():
        if not isinstance(state := statuses.get(pool), dict):
            continue
        reset = _moment(state.get("weekly_resets_at") or state.get("resets_at"))
        merged = {**state, **entry}
        if (ann := _active_announced_reset(merged, reset, now)) is not None:
            state["announced_reset_at"], state["announced_target_pct"] = _iso(ann[0]), ann[1]
        if (rem := _active_outside_points(merged, reset, now)) > 0.0:
            state["outside_points"] = round(rem, 1)
            if (until := _moment(entry.get("outside_until"))) is not None:
                state["outside_until"] = _iso(until)


def _pool_reset(row: Mapping[str, Any], now: datetime) -> datetime | None:
    base: datetime | None = None
    for field in ("weekly_resets_at", "resets_at", "target_at"):
        moment = _moment(row.get(field))
        if moment is not None and moment > now:
            base = moment
            break
    announced = _active_announced_reset(row, base, now)
    return announced[0] if announced is not None else base


def _used(row: Mapping[str, Any]) -> float | None:
    """The weekly use, unrounded where Monitor sends it."""
    exact = _number(row.get("used_pct_exact"))
    return _number(row.get("used_pct")) if exact is None else exact


def _pool_room(row: Mapping[str, Any], now: datetime | None = None) -> float | None:
    used = _used(row)
    if used is None or not 0.0 <= used <= 100.0:
        return None
    if now is not None:
        reset = _moment(row.get("weekly_resets_at") or row.get("resets_at"))
        used = min(100.0, used + _active_outside_points(row, reset, now, raw_used=used))
    return 100.0 - used


def _usable_fallback(row: Mapping[str, Any], now: datetime) -> bool:
    """Whether ``row`` is an active, usable account another account of the same kind can fall back on."""
    if (row.get("status") != "cool" or row.get("stale") is True
            or row.get("conserve") is True or row.get("ended") is True):
        return False
    reset = _moment(row.get("weekly_resets_at") or row.get("resets_at"))
    if reset is not None and reset <= now:
        return False
    if row.get("spend_down") is True and funded(row):
        return True
    room = _pool_room(row, now)
    return room is None or room > TARGET_LEFT_PCT


def fallback_siblings(pools: Mapping[str, Mapping[str, Any]] | None, now: datetime) -> dict[str, bool]:
    """For each pool in ``pools``, whether another usable account of the same kind exists to fall back on."""
    if not isinstance(pools, Mapping):
        return {}
    by_kind: dict[str, list[tuple[str, bool]]] = {}
    kinds: dict[str, str | None] = {}
    for pool_id, row in pools.items():
        if not isinstance(pool_id, str) or not isinstance(row, Mapping):
            continue
        kind = pool_kind(pool_id, row)
        kinds[pool_id] = kind
        if kind is not None:
            by_kind.setdefault(kind, []).append((pool_id, _usable_fallback(row, now)))
    result: dict[str, bool] = {}
    for pool_id, kind in kinds.items():
        if kind is None:
            result[pool_id] = False
        else:
            result[pool_id] = any(other_id != pool_id and usable for other_id, usable in by_kind.get(kind, ()))
    return result


def in_full_speed_window(
    reset: datetime | None, room: float | None, now: datetime, *, has_fallback: bool = False,
) -> bool:
    """Whether a weekly window is in its full-speed drain window and still has more than ``TARGET_LEFT_PCT`` left.

    36 hours before reset when another usable account of the same kind exists to fall back on;
    24 hours otherwise (:func:`in_final_day`).
    """
    window_hours = FALLBACK_FULL_SPEED_HOURS if has_fallback else FINAL_DAY_HOURS
    return (reset is not None and room is not None and room > TARGET_LEFT_PCT
            and 0 < (reset - now).total_seconds() <= window_hours * 3600.0)


def in_final_day(reset: datetime | None, room: float | None, now: datetime) -> bool:
    """Whether a weekly window resets within 24 hours and still has more than the target left to spend."""
    return in_full_speed_window(reset, room, now, has_fallback=False)


def _even_line(row: Mapping[str, Any], now: datetime, *, has_fallback: bool | None = None) -> dict[str, Any]:
    """The pool's use beside its even line: all of it spread evenly from the last real reset to the next one.

    A bound drain plan's deadline ends the line instead of the reset, and after it the line stays at its end.
    An unused week without a reset time has not begun: nothing in it is ahead. ``starts_at`` is when an account that is
    more than ``LINE_TOLERANCE_PCT`` ahead takes ordinary new work again if nothing more is spent; it is None
    for an account that takes it now. Without a current reading ``unknown`` says why, and nobody waits for it.
    A pool that spends down credits has no line. Nothing holds a pool in its full-speed window
    (:func:`in_full_speed_window`: 36 hours with a fallback sibling, 24 hours without).
    """
    if row.get("spend_down") is True:
        return {"starts_at": None}
    raw_used, start = _used(row), _moment(row.get("window_started_at"))
    reset = _moment(row.get("weekly_resets_at"))
    deadline = _moment(row.get("drain_deadline_at"))
    if row.get("status") == "unknown" or raw_used is None:
        return {"unknown": str(row.get("pace_reason") or "no_reading"), "starts_at": None}
    if raw_used == 0 and reset is None:
        return {"used_pct": raw_used, "line_pct": 0.0, "starts_at": None}
    if start is None or reset is None or not start <= now < reset:
        return {"unknown": "no_window", "starts_at": None}
    used = min(100.0, raw_used + _active_outside_points(row, reset, now, raw_used=raw_used))
    announced = _active_announced_reset(row, reset, now)
    if announced is not None:
        ann_reset, target_pct = announced
        ramp_end = ann_reset - timedelta(hours=ANNOUNCED_RESET_RESERVE_HOURS)
        if ramp_end > start:
            if now < ramp_end:
                line_pct = round(target_pct * min(1.0, (now - start) / (ramp_end - start)), 1)
                if used - LINE_TOLERANCE_PCT >= target_pct:
                    opens = ramp_end
                else:
                    frac = max(0.0, (used - LINE_TOLERANCE_PCT) / target_pct)
                    opens = start + (ramp_end - start) * min(1.0, frac)
            else:
                tail = max(0.5, _ANNOUNCED_RESET_CAP_PCT - target_pct)
                line_pct = round(min(_ANNOUNCED_RESET_CAP_PCT, target_pct + tail * ((now - ramp_end) / (ann_reset - ramp_end))), 1)
                frac = min(1.0, max(0.0, (used - LINE_TOLERANCE_PCT - target_pct) / tail))
                opens = ramp_end + (ann_reset - ramp_end) * frac
            ann_result: dict[str, Any] = {"used_pct": round(used, 1), "line_pct": line_pct, "starts_at": None}
            if opens > now:
                ann_result["starts_at"] = min(opens, ann_reset).isoformat(timespec="seconds").replace("+00:00", "Z")
            return ann_result
    fallback = bool(row.get("has_fallback")) if has_fallback is None else bool(has_fallback)
    full_speed_hours = FALLBACK_FULL_SPEED_HOURS if fallback else FINAL_DAY_HOURS
    end = deadline if deadline is not None and deadline > start else reset
    line_pct = round(100.0 * min(1.0, (now - start) / (end - start)), 1)
    result: dict[str, Any] = {"used_pct": round(used, 1), "line_pct": line_pct, "starts_at": None}
    opens = start + (end - start) * ((used - LINE_TOLERANCE_PCT) / 100.0)
    if 100.0 - used > TARGET_LEFT_PCT:
        opens = min(opens, reset - timedelta(hours=full_speed_hours))
    if opens > now:
        result["starts_at"] = opens.isoformat(timespec="seconds").replace("+00:00", "Z")
    return result


def line(row: Mapping[str, Any], now: datetime, *, has_fallback: bool | None = None) -> dict[str, Any]:
    """:func:`_even_line`, which holds no account whose verdict is ``too_slow``.

    What is not used at the reset is lost, so an account that would let more than ``TOO_SLOW_EXPIRE_PCT`` expire takes
    work now, however far ahead of its line one busy day put it. Without a measured recent burn the line still holds.
    """
    result = _even_line(row, now, has_fallback=has_fallback)
    if (result["starts_at"] is not None
            and account_verdict(row, now, has_fallback=has_fallback)["verdict"] == "too_slow"):
        result["starts_at"] = None
    return result


def account_verdict(
    row: Mapping[str, Any],
    now: datetime,
    *,
    pool: str | None = None,
    has_fallback: bool | None = None,
    reserved_for_reviews: bool | None = None,
    burn_pct_per_hour: float | None = None,
    use_row_burn: bool = True,
    too_slow_pct: float = TOO_SLOW_EXPIRE_PCT,
    read_at: datetime | str | None = None,
    reading_status: str | None = None,
    reading_age_s: float | None = None,
    reading_reason: str | None = None,
    deadline_at: datetime | str | None = None,
) -> dict[str, Any]:
    """The single pace verdict for one subscription account from its last-3-hour burn.

    Returns one of ``VERDICTS`` (``ok``, ``too_fast``, ``too_slow``, ``used_up``, ``unknown``),
    along with ``projected_expire_pct``, ``runs_out_at``, ``runs_out_before_reset_s``,
    ``required_burn_pct_per_hour``, ``burn_pct_per_hour``, ``held_by_line``, ``line_starts_at``,
    ``full_speed``, ``has_fallback``, ``reserved_for_reviews``, ``ends_with``, and ``reason``.
    """
    now = now.astimezone(UTC)
    fallback = bool(row.get("has_fallback")) if has_fallback is None else bool(has_fallback)
    reserved = is_review_reserved(pool, row) if reserved_for_reviews is None else bool(reserved_for_reviews)

    read_dt = _moment(read_at) if read_at is not None else _moment(row.get("meter_read_at") or row.get("read_at"))
    age_s = _number(reading_age_s)
    if age_s is None and read_dt is not None:
        age_s = (now - read_dt).total_seconds()

    def build(
        verdict: str,
        reason: str | None,
        *,
        used_pct: float | None = None,
        projected_expire_pct: float | None = None,
        runs_out_at: str | None = None,
        runs_out_before_reset_s: int | None = None,
        required_burn: float | None = None,
        burn: float | None = None,
        held_by_line: bool = False,
        line_starts_at: str | None = None,
        full_speed: bool = False,
        ends_with: str | None = None,
        resets_in_s: float | None = None,
    ) -> dict[str, Any]:
        return {
            "verdict": verdict,
            "verdict_label": VERDICT_LABELS[verdict],
            "reason": reason,
            "used_pct": used_pct,
            "projected_expire_pct": projected_expire_pct,
            "runs_out_at": runs_out_at,
            "runs_out_before_reset_s": runs_out_before_reset_s,
            "required_burn_pct_per_hour": required_burn,
            "burn_pct_per_hour": burn,
            "held_by_line": held_by_line,
            "line_starts_at": line_starts_at,
            "full_speed": full_speed,
            "has_fallback": fallback,
            "reserved_for_reviews": reserved,
            "ends_with": ends_with,
            "resets_in_s": resets_in_s,
        }

    stale_row = row.get("stale") is True
    if reading_status is not None:
        if reading_status not in ("fresh", "stale", "stale_last_good") or (read_dt is None and age_s is None):
            return build("unknown", str(reading_reason or "no_reading"))
        if (reading_status != "fresh" or stale_row
                or (age_s is not None and age_s > MAX_BUDGET_AGE_S)
                or (read_dt is not None and (now - read_dt).total_seconds() > MAX_BUDGET_AGE_S)):
            return build("unknown", "stale_reading")
    else:
        if stale_row or (age_s is not None and age_s > MAX_BUDGET_AGE_S):
            return build("unknown", "stale_reading")
        if "meter_read_at" in row and read_dt is None and age_s is None:
            return build("unknown", str(reading_reason or row.get("pace_reason") or "no_reading"))
        if row.get("status") == "unknown" and _used(row) is None:
            return build("unknown", str(reading_reason or row.get("pace_reason") or "no_reading"))

    used = _used(row)
    if used is None or not 0.0 <= used <= 100.0:
        return build("unknown", str(reading_reason or "no_weekly"))
    shown_used = round(used, 1)
    reset = _moment(row.get("weekly_resets_at") or row.get("resets_at"))
    resets_in_s = None if reset is None else (reset - now).total_seconds()
    if row.get("reset_passed") is True or (resets_in_s is not None and resets_in_s <= 0):
        return build("unknown", "reset_passed", used_pct=shown_used, resets_in_s=resets_in_s)

    even = _even_line(row, now, has_fallback=fallback)
    line_starts_at = even.get("starts_at")
    held_by_line = line_starts_at is not None
    outside_pts = _active_outside_points(row, reset, now, raw_used=used)
    eff_used = min(100.0, used + outside_pts)
    room = max(0.0, 100.0 - eff_used)
    announced = _active_announced_reset(row, reset, now)
    full_speed = announced is None and in_full_speed_window(reset, room, now, has_fallback=fallback)

    if burn_pct_per_hour is not None:
        burn = _number(burn_pct_per_hour)
    elif not use_row_burn:
        burn = None
    elif "burn_3h_pct_per_hour" in row:
        burn = _number(row.get("burn_3h_pct_per_hour"))
    elif isinstance(row.get("unspent_headroom"), Mapping) and "burn_pct_per_hour" in row["unspent_headroom"]:
        burn = _number(row["unspent_headroom"].get("burn_pct_per_hour"))
    else:
        burn = _number(row.get("burn_pct_per_hour"))
    if burn is not None and burn < 0:
        burn = None

    dl = _moment(deadline_at) if deadline_at is not None else _moment(row.get("drain_deadline_at"))
    by_plan = dl is not None and reset is not None and now < dl < reset
    end: datetime | None = announced[0] if announced is not None else (dl if by_plan and dl is not None else reset)
    ends_with = (
        "announced_reset" if announced is not None else (("plan" if by_plan else "reset") if end is not None else None)
    )
    required = (room * 3600.0 / (end - now).total_seconds()) if (end is not None and end > now) else None
    anchor = read_dt or now

    if used >= 100.0 or (used >= EXHAUSTED_USED_PCT and (end is None or burn is None)):
        return build(
            "used_up", "weekly_used_up",
            used_pct=shown_used, projected_expire_pct=0.0,
            runs_out_at=_iso(anchor),
            runs_out_before_reset_s=max(0, round((end - now).total_seconds())) if end is not None else None,
            required_burn=required, burn=burn,
            held_by_line=held_by_line, line_starts_at=line_starts_at,
            full_speed=full_speed, ends_with=ends_with, resets_in_s=resets_in_s,
        )
    if outside_pts > 0.0 and eff_used >= 100.0:
        # Outside work never marks the subscription used_up and never opens a paid route.
        return build(
            "too_fast", "outside_share_full",
            used_pct=shown_used, projected_expire_pct=0.0,
            runs_out_at=_iso(anchor),
            runs_out_before_reset_s=max(0, round((end - now).total_seconds())) if end is not None else None,
            required_burn=required, burn=burn,
            held_by_line=held_by_line, line_starts_at=line_starts_at,
            full_speed=False, ends_with=ends_with, resets_in_s=resets_in_s,
        )
    if reset is None or end is None:
        return build(
            "unknown", "reset_unknown",
            used_pct=shown_used, required_burn=None, burn=burn,
            held_by_line=held_by_line, line_starts_at=line_starts_at,
            full_speed=full_speed, ends_with=None, resets_in_s=resets_in_s,
        )
    if burn is None:
        return build(
            "unknown", "recent_use_unknown",
            used_pct=shown_used, required_burn=required, burn=None,
            held_by_line=held_by_line, line_starts_at=line_starts_at,
            full_speed=full_speed, ends_with=ends_with, resets_in_s=resets_in_s,
        )

    runs_out_dt: datetime | None = None
    if burn > 0.0:
        eta_s = room * 3600.0 / burn
        if 0.0 <= eta_s <= _MAX_ETA_S:
            runs_out_dt = anchor + timedelta(seconds=eta_s)
    if runs_out_dt is not None and (short_s := (end - runs_out_dt).total_seconds()) > EARLY_RUNOUT_TOLERANCE_S:
        raw_eta_s = (100.0 - used) * 3600.0 / burn if burn > 0.0 else None
        raw_early = (raw_eta_s is not None and 0.0 <= raw_eta_s <= _MAX_ETA_S
                     and (end - (anchor + timedelta(seconds=raw_eta_s))).total_seconds() > EARLY_RUNOUT_TOLERANCE_S)
        if used >= EXHAUSTED_USED_PCT and raw_early:
            return build(
                "used_up", "weekly_used_up",
                used_pct=shown_used, projected_expire_pct=0.0,
                runs_out_at=_iso(anchor),
                runs_out_before_reset_s=max(0, round((end - now).total_seconds())),
                required_burn=required, burn=burn,
                held_by_line=held_by_line, line_starts_at=line_starts_at,
                full_speed=full_speed, ends_with=ends_with, resets_in_s=resets_in_s,
            )
        return build(
            "too_fast", "runs_out_before_reset",
            used_pct=shown_used, projected_expire_pct=0.0,
            runs_out_at=_iso(runs_out_dt),
            runs_out_before_reset_s=round(short_s),
            required_burn=required, burn=burn,
            held_by_line=held_by_line, line_starts_at=line_starts_at,
            full_speed=full_speed, ends_with=ends_with, resets_in_s=resets_in_s,
        )

    hours_from_read = max(0.0, (end - anchor).total_seconds() / 3600.0)
    left = max(0.0, room - burn * hours_from_read)
    projected_expire = round(left, 1)
    if left > too_slow_pct:
        return build(
            "too_slow", "too_slow",
            used_pct=shown_used, projected_expire_pct=projected_expire,
            required_burn=required, burn=burn,
            held_by_line=False, line_starts_at=None,  # the verdict wins over the line, as in :func:`line`
            full_speed=full_speed, ends_with=ends_with, resets_in_s=resets_in_s,
        )
    return build(
        "ok", "on_pace",
        used_pct=shown_used, projected_expire_pct=projected_expire,
        required_burn=required, burn=burn,
        held_by_line=held_by_line, line_starts_at=line_starts_at,
        full_speed=full_speed, ends_with=ends_with, resets_in_s=resets_in_s,
    )


def pool_verdicts(
    pools: Mapping[str, Mapping[str, Any]],
    now: datetime,
    *,
    too_slow_pct: float = TOO_SLOW_EXPIRE_PCT,
) -> dict[str, dict[str, Any]]:
    """Compute :func:`account_verdict` for every pool in ``pools``, resolving sibling fallbacks once."""
    fallbacks = fallback_siblings(pools, now)
    return {
        pool_id: account_verdict(
            row,
            now,
            pool=pool_id,
            has_fallback=fallbacks.get(pool_id, False),
            too_slow_pct=too_slow_pct,
        )
        for pool_id, row in pools.items()
        if isinstance(pool_id, str) and isinstance(row, Mapping)
    }


def giving_way(accounts: Mapping[str, tuple[object, float | None]]) -> set[str]:
    """The ``too_fast`` accounts among siblings, given as (verdict, room), that lose their first place.

    None does unless a sibling is measured ``ok`` or ``too_slow`` with room above target: an unknown one proves
    nothing, and one at its last share would only run dry.
    """
    if not any(verdict in ("ok", "too_slow") and (room is None or room > TARGET_LEFT_PCT)
               for verdict, room in accounts.values()):
        return set()
    return {name for name, (verdict, _room) in accounts.items() if verdict == "too_fast"}


def reset_buckets(resets: Mapping[str, datetime | None]) -> dict[str, int]:
    """Group resets within ``RESET_TIE_WINDOW_S`` (1h) into equal deadline buckets, seam-free."""
    ordered = sorted(((dt.timestamp(), name) for name, dt in resets.items() if dt is not None))
    buckets: dict[str, int] = {}
    bucket = 0
    prev_ts: float | None = None
    for ts, name in ordered:
        if prev_ts is not None and ts - prev_ts > RESET_TIE_WINDOW_S:
            bucket += 1
        buckets[name] = bucket
        prev_ts = ts
    return buckets


def effective_rank_inputs(
    row: Mapping[str, Any], now: datetime, *, has_fallback: bool = False, verdict: Mapping[str, Any] | None = None,
) -> tuple[bool, float | None, datetime | None, float | None]:
    """Effective ``(full_speed, deficit, reset, room)`` after active announced-reset and outside overrides."""
    base_reset = _moment(row.get("weekly_resets_at") or row.get("resets_at"))
    announced = _active_announced_reset(row, base_reset, now)
    outside_pts = _active_outside_points(row, base_reset, now)
    reset = announced[0] if announced is not None else _pool_reset(row, now)
    room = _pool_room(row, now)
    full_speed = announced is None and in_full_speed_window(reset, room, now, has_fallback=has_fallback)
    deficit = _number(row.get("pace_deficit_pct_per_hour"))
    if announced is not None or outside_pts > 0.0:
        v = verdict if verdict is not None else account_verdict(row, now, has_fallback=has_fallback)
        req, burn = _number(v.get("required_burn_pct_per_hour")), _number(v.get("burn_pct_per_hour"))
        if req is not None and burn is not None:
            deficit = req - burn
    return full_speed, deficit, reset, room


def rank_key(
    full_speed: bool,
    deficit: float,
    reset: datetime | None,
    room: float | None,
    *,
    reserved: bool = False,
    too_fast: bool = False,
    reset_bucket: int | None = None,
    all_too_fast: bool = False,
) -> tuple[int, int, tuple[int, float], int, tuple[int, float], float, tuple[int, float]]:
    """Sort key (smaller is preferred): non-reserved, not too fast, full-speed window, room above target, earliest
    reset (within 1h tied via ``reset_bucket``), deficit, room. When ``all_too_fast`` is true, deadline slots tie so
    the least overspent sibling (highest deficit) wins."""
    at_target = room is not None and room <= TARGET_LEFT_PCT
    reset_val = float(reset_bucket) if reset_bucket is not None else (reset.timestamp() if reset is not None else 0.0)
    reset_slot = (0, 0.0) if all_too_fast else ((0, reset_val) if reset is not None else (1, 0.0))
    fs_slot = (1, 0.0) if all_too_fast else ((0, reset_val) if full_speed and reset is not None else (1, 0.0))
    return (
        1 if reserved else 0,
        1 if too_fast else 0,
        fs_slot,
        1 if at_target else 0,
        reset_slot,
        -deficit,
        (0, -room) if room is not None else (1, 0.0),
    )


def choose(
    agent: str,
    default: str,
    budget: Mapping[str, Any] | None,
    refusal: Callable[[str], str | None],
    *,
    now: datetime | None = None,
    for_review: bool = False,
) -> dict[str, Any]:
    """The account choice record; ``chosen`` is the label to run on, ``source`` ``pace`` or ``default``.

    ``budget`` is the routing-budget snapshot, or ``None`` when it could not be read.
    ``refusal(label)`` returns why the label cannot run this dispatch now, or ``None``.
    ``for_review`` allows review-reserved accounts (currently ``agy:gemini:b``) to take priority
    instead of staying reserved behind non-reserved siblings.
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

    raw_pools = budget.get("pools")
    fallbacks = fallback_siblings(raw_pools, now) if isinstance(raw_pools, Mapping) else {}

    ranked: dict[str, tuple[bool, float, datetime | None, float | None, bool]] = {}
    unknown: list[str] = []
    on_line: dict[str, tuple[bool, float, datetime | None, float | None, bool]] = {}  # pace unknown, not ahead of line
    for label in sorted(routes):
        candidate: dict[str, Any] = {"pools": {}, "deficit_pct_per_hour": None, "excluded": None, "starts_at": None}
        record["candidates"][label] = candidate
        usable: list[tuple[bool, float, datetime | None, float | None, bool]] = []
        pace_unknown = follows_line = False
        sub_reserved = False
        for kind, pool, row in routes[label]:
            candidate["pools"][pool] = {"kind": kind, **_pool_inputs(row)}
            has_fb = bool(row["has_fallback"]) if isinstance(row.get("has_fallback"), bool) else fallbacks.get(pool, False)
            reserved = (not for_review) and is_review_reserved(pool, row)
            if kind == "subscription":
                sub_reserved = reserved
                even = line(row, now, has_fallback=has_fb)
                candidate["starts_at"] = even["starts_at"]
                candidate["has_fallback"] = has_fb
                candidate["reserved_for_reviews"] = is_review_reserved(pool, row)
                verdict_info = account_verdict(row, now, pool=pool, has_fallback=has_fb)
                candidate["verdict"] = verdict_info["verdict"]
                full_speed, deficit, reset, room = effective_rank_inputs(row, now, has_fallback=has_fb, verdict=verdict_info)
                follows_line = row.get("status") == "cool" and "used_pct" in even and even["starts_at"] is None
            else:
                deficit, reset, room, full_speed = _number(row.get("pace_deficit_pct_per_hour")), _pool_reset(row, now), _pool_room(row, now), False
            if row.get("status") == "near_cap":
                continue
            if kind == "subscription" and row.get("spend_down") is True:
                credit_balance = _number(row.get("credit_balance"))
                if row.get("status") == "cool" and credit_balance is not None and credit_balance > 0:
                    effective_deficit = max(0.0, deficit) if deficit is not None else 0.0
                    usable.append((full_speed, effective_deficit, reset, room, reserved))
                else:
                    pace_unknown = True
                continue
            # A cool row has a fresh reading, and in its full-speed window the reset decides:
            # a missing pace does not exclude it.
            if (row.get("status") == "cool" and (deficit is not None or full_speed)
                    and (kind == "credit" or row.get("target_model"))):
                usable.append((full_speed, deficit if deficit is not None else -math.inf, reset, room, reserved))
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
                on_line[label] = (False, -math.inf, reset, room, sub_reserved)
            continue
        best = min(usable, key=lambda item: rank_key(item[0], item[1], item[2], item[3], reserved=item[4]))
        ranked[label] = best
        candidate["final_day"] = best[0]
        candidate["full_speed"] = best[0]
        candidate["deficit_pct_per_hour"] = best[1] if math.isfinite(best[1]) else None
    default_waits = (not for_review) and ((record["candidates"].get(default) or {}).get("starts_at") is not None)
    if default_waits:  # new work would only wait there: an account on its line takes it, its burn measured or not
        ranked.update(on_line)
        if any(record["candidates"][label]["starts_at"] is None for label in ranked):
            unknown = []
    if unknown and not any(rank[0] for rank in ranked.values()):  # a proven full-speed account needs no sibling's pace
        return keep_default("pace_unknown:" + ",".join(unknown))
    if not ranked:
        return keep_default("none_behind_pace")
    ahead = set() if for_review else {label for label in ranked if record["candidates"][label]["starts_at"] is not None}
    behind = giving_way({label: (record["candidates"][label].get("verdict"), rank[3]) for label, rank in ranked.items()})
    buckets = reset_buckets({label: rank[2] for label, rank in ranked.items()})
    non_reserved = [label for label, rank in ranked.items() if not rank[4]]
    all_too_fast = (len(non_reserved) >= 2
                    and all(record["candidates"][label].get("verdict") == "too_fast" for label in non_reserved))

    def key(label: str) -> tuple[Any, ...]:
        """One place per name in ``CHOICE_RULES``."""
        full_speed, deficit, reset, room, reserved = ranked[label]
        rank = rank_key(
            full_speed, deficit, reset, room,
            reserved=reserved, too_fast=label in behind,
            reset_bucket=buckets.get(label), all_too_fast=all_too_fast,
        )
        return (rank[0], label in ahead, *rank[1:], label != default, label)

    chosen, *others = sorted(ranked, key=key)
    reason = "only_eligible"
    if others:
        reason = next(rule for rule, mine, other in zip(CHOICE_RULES, key(chosen), key(others[0]), strict=True)
                      if mine != other)
    if reason == "sibling_ahead_of_line" and default in ahead:
        reason = "default_ahead_of_line"
    record.update(chosen=chosen, source="pace", reason=reason)
    return record


def summary(record: Mapping[str, Any]) -> str:
    """One stderr line naming the choice and every candidate's deficit or exclusion."""
    parts = []
    for label, candidate in (record.get("candidates") or {}).items():
        deficit = candidate.get("deficit_pct_per_hour")
        parts.append(f"{label} {deficit:+.3f}%/h" if isinstance(deficit, float) else f"{label} {candidate.get('excluded') or 'full speed, pace unknown'}")
        if candidate.get("starts_at"):
            parts[-1] += f", ahead of its line until {candidate['starts_at']}"
    detail = "; ".join(parts) or "no candidates"
    return (f"dispatcher: {record.get('agent')} account {record.get('chosen')} ({record.get('source')}: "
            f"{record.get('reason')}; {detail})")
