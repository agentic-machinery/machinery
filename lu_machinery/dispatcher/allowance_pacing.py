"""Allowance admission after eligibility and fixed host caps (#3103).

A shadow hold still launches and is counted as real in-flight work, but never
deducts a hypothetical partial debit. An enforced hold is retryable on the same
route. No path here can select a different account or relax a harder gate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.api import subscriptions
from lu_machinery.api.subscriptions import _moment, _number
from lu_machinery.dispatcher import pace_ledger as ledger
from lu_machinery.dispatcher.pool_pace import FINAL_DAY_HOURS, MAX_BUDGET_AGE_S, TARGET_LEFT_PCT
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.orchestration.dispatch_admission import meter_pool, subscription_meter


@dataclass(frozen=True)
class Window:
    name: str
    observed: float
    remaining: float
    reset: float
    target: float
    protected: float = 0.0
    burn: float | None = None  # window units/hour


class _Hold(ValueError):
    """Fixed reason safe to copy to a refusal."""


def pool_for(spec: TaskSpec, config: Mapping) -> str | None:
    meter = subscription_meter(spec.agent, model=spec.model, claude_account=spec.claude_account,
                               codex_account=spec.codex_account, agy_account=getattr(spec, "agy_account", None))
    if meter:
        return meter_pool(meter)
    if spec.agent == "opencode":
        from lu_machinery.dispatcher.providers.opencode import openai_credit_pool

        return openai_credit_pool(spec.provider)
    account = spec.claude_account if spec.agent == "claude" else spec.codex_account
    return next((key for key, row in config["credit_pools"].items()
                 if row["use"] == "dispatch" and row["route"] == {"agent": spec.agent, "account": account}), None)


def _timestamp(value: object) -> float:
    moment = _moment(value)
    if moment is None:
        raise _Hold("meter_missing")
    return moment.timestamp()


def _reading(row: Mapping, now: float) -> float:
    when = _timestamp(row.get("meter_read_at"))
    if not 0 <= now - when <= MAX_BUDGET_AGE_S or row.get("stale") is True:
        raise _Hold("meter_stale")
    if row.get("status") != "cool":
        raise _Hold("pool_unavailable")
    return when


def _remaining(row: Mapping) -> float:
    used = _number(row.get("used_pct"))
    if used is None or not 0 <= used <= 100:
        raise _Hold("meter_invalid")
    return 100.0 - used


def _credit(budget: Mapping, pool: str, now: float, config: Mapping) -> Window:
    model = config["credit_pools"][pool]
    row = budget["credit_pools"][pool]
    observed = _reading(row, now)
    balance, target = _number(row.get("balance")), _timestamp(row.get("target_at"))
    if (model["use"] != "dispatch" or not model["enabled"] or row.get("unit") != model["unit"]
            or balance is None or balance <= 0 or row.get("spend_lower_bound") is True
            or target <= now or row.get("route") != model["route"]):
        raise _Hold("credit_unavailable")
    burn = _number(row.get("burn_pct_per_hour"))
    return Window(model["unit"], observed, balance, target, target, burn=None if burn is None else balance * burn / 100)


def windows(pool: str, budget: Mapping | None, now: float, config: Mapping, priority: bool) -> list[Window]:
    """Use Monitor's effective reset model, bound DrainPlan target and reserves."""
    from lu_machinery.fleet.account_watch import _snapshot_stale

    if (not budget or _snapshot_stale(budget, datetime.fromtimestamp(now, UTC))
            or budget.get("expired") is True or now - _timestamp(budget.get("generated_at")) > MAX_BUDGET_AGE_S):
        raise _Hold("budget_stale")
    if pool in config["credit_pools"]:
        return [_credit(budget, pool, now, config)]
    row = budget["pools"][pool]
    observed = _reading(row, now)
    model = config["subscription_pools"].get(pool, {})
    # Monitor switches a marked subscription back to weekly pacing only on
    # measured depletion. Old snapshots without that evidence still fail closed.
    expected_spend_down = model.get("spend_down", False)
    if (expected_spend_down and row.get("spend_down") is False and row.get("credit_used_up") is True
            and _number(row.get("credit_balance")) == 0 and row.get("headroom_source") == "plan"):
        expected_spend_down = False
    if (row.get("spend_down", False) is not expected_spend_down
            or (model.get("owner_reserve_pct") is not None
                and row.get("owner_reserve_pct") != model["owner_reserve_pct"])):
        raise _Hold("policy_mismatch")
    if (row.get("spend_allowed") is not True or row.get("conserve") is not False
            or row.get("target_reason") not in ("reset", "plan") or row.get("stale") is not False):
        raise _Hold("plan_unavailable")
    remaining = _remaining(row)
    reset, target = _timestamp(row.get("weekly_resets_at")), _timestamp(row.get("target_at"))
    if not now < target <= reset or reset - observed > model.get("window_hours", 168) * 3600 + 300:
        raise _Hold("weekly_reset_invalid")
    for field in ("owner_reserve_pct", "cto_reserve_pct"):
        if row.get(field) is not None and not subscriptions._percent_in_range(row[field]):
            raise _Hold("reserve_invalid")
    floor = subscriptions.protected_balance(row)
    if reset - now <= FINAL_DAY_HOURS * 3600:
        floor = max(floor, TARGET_LEFT_PCT)
    if not priority:
        floor += config["pacing"]["priority_reserve_pct"]
    primary = Window("weekly", observed, remaining, reset, target, floor, _number(row.get("burn_pct_per_hour")))
    if row.get("spend_down") is True:
        # Back the last weekly dispatches with credits before the generic floor
        # strands the allowance. Never spend an explicit owner or CTO reserve.
        balance = _number(row.get("credit_balance"))
        if balance is None or balance <= 0:
            raise _Hold("credit_unavailable")
        bounds = config["pacing"]["windows"]["weekly"]
        explicit = row.get("owner_reserve_pct") or row.get("cto_reserve_pct")
        if remaining == 0 or (not explicit and remaining <= floor + bounds["uncertainty"] + bounds["ceiling"]):
            primary = _credit(budget, pool + ":credits", now, config)
            if balance != primary.remaining:
                raise _Hold("credit_inconsistent")
    session = row["session"]
    end = _timestamp(session.get("resets_at"))
    if end <= now or end - observed > 5 * 3600 + 300:
        raise _Hold("five_hour_reset_invalid")
    return [primary, Window("five_hour", observed, _remaining(session), end, end)]


def _live_tokens(budget: Mapping | None, pool: str) -> dict[str, int]:
    """Only named, measured consumers can increase a running reservation."""
    row = (budget or {}).get("pools", {}).get(pool, {})
    measured = row.get("measured_burn")
    if not isinstance(measured, Mapping) or measured.get("reading_state") != "known":
        return {}
    consumers = measured.get("consumers")
    if not isinstance(consumers, Mapping) or not isinstance(consumers.get("top_consumers"), list):
        return {}
    return {item["task"]: item["last_hour_tokens"] for item in consumers["top_consumers"]
            if isinstance(item, Mapping) and isinstance(item.get("task"), str)
            and item.get("estimated") is False and type(item.get("last_hour_tokens")) is int
            and 0 < item["last_hour_tokens"] < 2**63}


def _project(
    state: ledger.Pool, window: Window, now: float, policy: dict, model: str, kind: str,
    children: int, parent: ledger.Run | None, live_tokens: dict[str, int],
) -> dict[str, Any]:
    from lu_machinery.api.pool_burn_attribution import attributed_costs

    name, observed = window.name, window.observed
    bounds = policy["windows"][name]
    history = state.history.setdefault(name, [])
    point = (observed, window.remaining, window.reset)
    if history and (observed < history[-1][0] or (observed == history[-1][0] and history[-1] != point)):
        raise _Hold("meter_inconsistent")
    if not history or history[-1] != point:
        history.append(point)
        del history[:-ledger.HISTORY]
    costs = attributed_costs(history, {key: run.model_dump() for key, run in state.runs.items()})
    samples = sorted(cost for key, cost in costs.items()
                     if (state.runs[key].model, state.runs[key].kind) == (model, kind))
    estimate = samples[math.ceil(0.75 * len(samples)) - 1] if samples else bounds["cold"]
    cost = min(bounds["ceiling"], max(bounds["floor"], estimate))
    # Last-hour tokens are a lower bound for longer jobs. Grow only, using the
    # same window's attributed history. Never use live estimates as training data.
    total_tokens = sum(state.runs[k].tokens or 0 for k in costs)
    if total_tokens:
        per_token = sum(costs.values()) / total_tokens
        for run in state.runs.values():
            if run.end is None and name in run.cost and run.task in live_tokens:
                overage = live_tokens[run.task] * per_token - run.cost[name]
                run.extra[name] = max(run.extra.get(name, 0), overage)
    # A same-pool child takes over one prepaid share, never the parent's own.
    transfer = parent.cost.get(name, 0.0) if parent else 0.0
    debit = cost * (1 + children) - transfer
    outstanding = sum(run.cost.get(name, 0.0) * (1 + run.children) + run.extra.get(name, 0.0)
                      for run in state.runs.values()
                      if run.end is None or run.end > observed)
    free = max(0.0, window.remaining - window.protected - bounds["uncertainty"] - outstanding)
    rate = free / (window.target - now)
    prev = state.buckets.get(name)
    tokens = 0.0
    since = now
    burn = window.burn
    if burn is not None and burn < 0:
        raise _Hold("meter_invalid")
    if len(history) >= 2:
        at, left, reset = history[-2]
        if reset == window.reset and left >= window.remaining and observed - at >= 60:
            burn = max(burn or 0, (left - window.remaining) * 3600 / (observed - at))
    if prev and (prev.at > now or prev.observed > observed):
        raise _Hold("clock_regressed")
    if (prev and prev.reset == window.reset and prev.target == window.target
            and observed - prev.observed <= MAX_BUDGET_AGE_S
            and (len(history) < 2 or history[-2][1] >= window.remaining or prev.observed == observed)):
        # Only a complete, same-window attribution can return excess. Replaying a
        # cached meter or a terminal record must never issue a second refund.
        since = prev.since
        adjustment = 0.0
        for key, actual in costs.items():
            charged = state.runs[key]
            if charged.start >= since and charged.charged and name in charged.cost and name not in charged.reconciled:
                adjustment += charged.cost[name] - actual
                charged.reconciled.append(name)
        tokens = min(bounds["burst"], free, max(0.0, prev.tokens + min(rate, prev.rate) * (now - prev.at) + adjustment))
    state.buckets[name] = ledger.Bucket(since=since, at=now, observed=observed, tokens=tokens, rate=rate,
                                        reset=window.reset, target=window.target)
    exhaustion = free * 3600 / burn if burn and burn > 0 else None
    if exhaustion is not None and not math.isfinite(exhaustion):
        raise _Hold("meter_invalid")
    reason = "admit"
    if exhaustion is not None and exhaustion < window.target - now and exhaustion <= policy["lead_seconds"]:
        reason = "handoff"
    elif free < debit or window.remaining <= window.protected + bounds["uncertainty"]:
        reason = "protected_balance"
    elif tokens < debit:
        reason = "refill"
    return dict(reason=reason, cost=cost, samples=len(samples), debit=debit, free=free, outstanding=outstanding,
                protected=window.protected, tokens=tokens, rate_per_hour=rate * 3600, target=window.target,
                reset=window.reset, observed=observed, projected_exhaustion_s=exhaustion)


def decide(
    root: Path, spec: TaskSpec, hold: dict, budget: Mapping | None, *, now: datetime | None = None,
    preview: bool = False, review: bool = False, retry: bool = False,
) -> dict[str, Any]:
    """The decision stored verbatim on both successful dispatches and retryable refusals."""
    options = getattr(spec, "options", {})
    coordinator = "orchestrator" in hold
    kind = options.get("job_kind") or ("coordinator" if coordinator else "review" if review else spec.mode)
    decision: dict[str, Any] = dict(mode="shadow", pool=None, job_kind=kind, windows={}, tracked=False, admit=False)
    try:
        config = subscriptions.read_pace_config()
        policy = config["pacing"]
        pool = pool_for(spec, config)
        if not pool:
            return dict(decision, reason="unmetered_route")
        mode = policy["modes"].get(pool, "shadow")
        if policy["modes"].get(pool + ":credits") == "enforce":
            # Never silently fall through to a shadow subscription on a broken credit meter.
            mode = "enforce"
        decision.update(pool=pool, mode=mode)
    except (subscriptions.PaceConfigError, KeyError, TypeError, ValueError):
        return dict(decision, mode="enforce", reason="policy_invalid")
    try:
        with ledger.transaction(root, pool, preview=preview) as state:
            stamp = (now or datetime.now(UTC)).timestamp()
            nonce = hold["run_nonce"]
            ledger.reconcile(state, root, stamp)
            previous = state.runs.get(nonce)
            if previous and (not retry or previous.task != spec.task_id or previous.end is not None):
                return dict(decision, reason="duplicate_reservation", mode="enforce")
            parent = None if retry else state.runs.get(hold.get("parent_run_nonce", ""))
            if parent and (parent.task != hold.get("parent_task_id") or not parent.children
                           or parent.end is not None or not parent.charged):
                parent = None
            children = policy["expected_children"] if coordinator and not retry else 0
            decision["expected_children"] = children
            try:
                required = windows(pool, budget, stamp, config, options.get("repo", "public") == "public")
                if not any(w.name == "credits" for w in required):
                    decision["mode"] = policy["modes"].get(pool, "shadow")
                live = _live_tokens(budget, pool)
                projections = {w.name: _project(state, w, stamp, policy, spec.model, kind, children, parent, live)
                               for w in required}
            except (_Hold, KeyError, AttributeError, TypeError, OverflowError) as exc:
                state.buckets.clear()
                return dict(decision, reason=str(exc) if isinstance(exc, _Hold) else "meter_invalid")
            reasons = [p["reason"] for p in projections.values() if p["reason"] != "admit"]
            decision.update(windows=projections, admit=not reasons,
                            reason="handoff" if "handoff" in reasons else reasons[0] if reasons else "admit")
            if not preview and (not reasons or decision["mode"] == "shadow"):
                if not reasons:
                    for name, p in projections.items():
                        state.buckets[name].tokens -= p["debit"]
                    if parent:
                        parent.children -= 1
                if previous:
                    for name, p in projections.items():
                        previous.extra[name] = previous.extra.get(name, 0) + p["cost"]
                else:
                    state.runs[nonce] = ledger.Run(
                        task=spec.task_id, model=spec.model, kind=kind, start=stamp,
                        check_after=stamp + ledger.CHECK_AFTER_S,
                        cost={name: p["cost"] for name, p in projections.items()}, charged=not reasons, children=children,
                    )
                decision["tracked"] = True
    except (OSError, ValueError, RuntimeError, OverflowError):
        return dict(decision, reason="ledger_fault", tracked=False, admit=False)
    return decision


def observe(root: Path, budget: Mapping, now: datetime, config: Mapping) -> list[tuple[str, str, str]]:
    """Account-watch ticks feed quota history between dispatches, including during idle periods.

    No launches or IPC inside the transaction. Only enforced pools return warning recipients.
    """
    stamp = now.timestamp()
    policy = config["pacing"]
    warnings: list[tuple[str, str, str]] = []
    for pool in ledger.read(root).pools:
        with ledger.transaction(root, pool) as state:
            ledger.reconcile(state, root, stamp)
            try:
                required = windows(pool, budget, stamp, config, priority=False)
                live = _live_tokens(budget, pool)
                projections = [_project(state, w, stamp, policy, "", "", 0, None, live) for w in required]
            except (_Hold, KeyError, AttributeError, TypeError, OverflowError):
                state.buckets.clear()
                continue
            if ((policy["modes"].get(pool) == "enforce"
                 or (policy["modes"].get(pool + ":credits") == "enforce" and required[0].name == "credits"))
                    and any(p["reason"] == "handoff" for p in projections)):
                warnings.extend((pool, nonce, run.task) for nonce, run in state.runs.items() if run.end is None)
    return warnings
