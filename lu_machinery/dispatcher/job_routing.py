"""Observe the job-kind table (#3103) without granting, refusing or changing a launch.

Only use the snapshot already read for this dispatch. This is a comparison of table
and pool preferences, never an assertion that another provider would pass admission.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from lu_machinery.agent_runtime.model_pause import dispatch_roles
from lu_machinery.config_layer import load_config
from lu_machinery.dispatcher import pool_pace
from lu_machinery.fleet.credit_lane import reserve_held
from lu_machinery.orchestration.dispatch_admission import is_read_only_review, meter_pool, subscription_meter
from lu_machinery.review.language_lane import is_ukrainian_review
from lu_machinery.review.model_catalog import canonical_model_id, load_model_catalog

SCHEMA = "job-shadow.v1"


def load_table() -> dict:
    """Keep the trial data out of the live model catalog and its admission checks."""
    table = load_config("job_routing.yaml").data
    if not isinstance(table, dict):
        raise ValueError("expected a job routing mapping")
    return table


def infer_kind(task: Mapping[str, Any], jobs: Mapping[str, Any]) -> str:
    """Classify structured metadata only. Never inspect prompts or infer a job from its model."""
    from lu_machinery.review.security_paths import is_security_sensitive_change

    family = str(task.get("research_task_family") or "").lower().replace("-", "_")
    role = task.get("research_role")
    kube = task.get("repo") in {"kube-dojo", "kubedojo-labs"}
    if task.get("orchestrator") or task.get("mode") == "orchestrator":
        return "kubedojo_coordinator" if kube else "coordinator"
    if family in jobs and family != "security_code":
        return family
    if task.get("mode") == "workspace-write":
        paths = task.get("owned_paths") or task.get("owned_path") or ()
        if paths and is_security_sensitive_change((), paths):
            return "machinery_security_code" if task.get("repo") == "machinery" else "security_code"
        if is_ukrainian_review(task):
            return "ukrainian_writing"
        if kube and ("lesson" in family or role == "author"):
            return "kubedojo_writing"
        if family in {"security", "security_code", "concurrency", "launcher"}:
            return "machinery_security_code" if task.get("repo") == "machinery" else "security_code"
        if family == "bounded_implementation":
            return "bounded_code"
        return "mechanical" if family == "routine_mechanical" else "everyday_code"
    if is_ukrainian_review(task):
        return "ukrainian_review"
    if is_read_only_review(task) or role in {"review", "reviewer"} or family == "review":
        return "kubedojo_review" if kube and not task.get("pr") else "code_review"
    if role in {"advisor", "advisory"} or family in {"design", "advisory", "new_design"}:
        return "advice"
    if family in {"bounded_investigation", "scouting"}:
        return "bounded_code"
    if family in {"mechanical_classification", "routine_mechanical"}:
        return "mechanical"
    return "kubedojo_research" if kube else "fact_gathering"


def _identity(agent: str, model: str, catalog: dict) -> str | None:
    from lu_machinery.dispatcher.checks import _normalize_native_claude_alias

    return canonical_model_id(_normalize_native_claude_alias(agent, model, catalog), catalog)


def grok_effort(model: str, kind: str | None, task: Mapping[str, Any]) -> str | None:
    """The one effort of a Grok run that writes, coordinates, advises, votes or reviews; for other reading the default (#3980).

    Writing has the route's own effort under every label, a coordinator turn its own low one. A reading job with an effort of its own in the table keeps
    it, by its label or by its facts. Another effort is refused there, never mapped. A model without a row keeps what
    the caller gave: admission refuses it by name later.
    """
    table = load_table()
    route = table["routes"].get(canonical_model_id(model) or "")
    given = str(task["effort"]) if task.get("effort") else None
    if route is None:
        return given
    turn = bool(task.get("stream"))  # dispatch runs a coordinator turn in write mode
    writes = task.get("mode") == "workspace-write" and not turn
    special = route.get("efforts", {})
    # A label, a family and a role can name different jobs. Any of them that has its own effort decides.
    roles = {"advice": "advice", "council": "council", "review": "code_review"}
    signs = (kind, infer_kind(task, table["jobs"]), *(roles.get(role) for role in sorted(dispatch_roles(task))))
    if turn:
        signs = (infer_kind({**task, "mode": "orchestrator"}, table["jobs"]),)
    own = None if writes else next((special[name] for name in signs if name in special), None)
    wanted = str(own or route["effort"])
    if given not in (None, wanted) and (writes or own):
        what = "writing and coding" if writes else "coordinator turns" if turn else "reviews, advice and council"
        raise ValueError(f"grok_effort_refused: {what} run "
                         f"at --effort {wanted} on this model, not {given} (config/job_routing.yaml, #3980)")
    return given or wanted


def _pool(agent: str, model: str, label: str | None) -> str | None:
    meter = subscription_meter(agent, model=model, **{f"{agent}_account": label}
                               if agent in {"agy", "claude", "codex"} else {})
    return meter_pool(meter) if meter else None


def _account(
    kind: str, model: str, table: dict, budget: Mapping | None, now: datetime, *, for_review: bool = False,
) -> dict:
    """Rank providers by their best measured subscription deficit. Within a provider
    keep the existing account order, including last-day resets.
    """
    from lu_machinery.dispatcher.admission import default_account

    agent = table["routes"][model]["agent"]
    rows = pool_pace.subscription_rows(agent, budget, now)
    if not pool_pace.is_current(budget, now) or not rows:
        return {
            "pool": None,
            "pools": {},
            "excluded": "budget_unavailable",
            "account_reason": "budget_unavailable",
            "deficit_pct_per_hour": None,
            "starts_at": None,
            "verdict": None,
        }
    try:
        # Grok has one account: the one its pool's route names. The other agents have a default among several.
        default = next(iter(rows)) if agent == "grok" else default_account(agent)[0]
    except (OSError, ValueError):
        return {"pool": None, "excluded": "default_unavailable"}
    preference = table["credit_preference"]
    funded = next((label for label, row in rows.items()
                   if model in preference["models"] and _pool(agent, model, label) == preference["pool"]
                   and pool_pace.funded(row)), None)
    if funded:
        default = funded
    limited = any(limit["model"] == model and kind not in limit["only"] for limit in table["pool_limits"])

    def exclude(label: str) -> str | None:
        row = rows.get(label, {})
        if (row.get("status") in ("near_cap", "unknown") or row.get("stale") is True or row.get("spend_allowed") is False
                or (row.get("spend_down") is True and not pool_pace.funded(row))):
            return "no_capacity"
        used = row.get("used_pct_exact")
        if agent == "grok" and isinstance(used, (int, float)) and reserve_held(100.0 - used, row.get("owner_reserve_pct")):
            return "owner_reserve"
        if limited and label != funded:
            deficit = pool_pace.measured_deficit(row)
            if deficit is None or deficit < 0:
                return "pool_limit"
        return None

    paced = {} if funded else pool_pace.choose(agent, default, budget, exclude, now=now, for_review=for_review)
    candidates = paced.get("candidates") or {default: {"excluded": exclude(default)}}
    accounts = {}
    for label, candidate in candidates.items():
        pool = _pool(agent, model, label)
        if pool is None:
            continue
        verdict = candidate.get("verdict")
        if verdict is None and (row := rows.get(label)) is not None:
            verdict = pool_pace.account_verdict(row, now, pool=pool).get("verdict")
        accounts[pool] = {
            "excluded": candidate["excluded"],
            "deficit_pct_per_hour": pool_pace.measured_deficit(rows.get(label)),
            "starts_at": None if for_review else candidate.get("starts_at"),
            "verdict": verdict,
        }
    eligible = [pool for pool, item in accounts.items() if item["excluded"] in (None, "pace_unknown")]
    chosen = _pool(agent, model, paced.get("chosen", default))
    if chosen not in eligible:
        chosen = next(iter(eligible), None)
    # Preserve final-day account ordering, but an unmeasured default cannot borrow a sibling's score.
    selected = accounts[chosen] if chosen is not None else {}
    score = None
    if selected.get("excluded") is None and selected.get("deficit_pct_per_hour") is not None:
        known = (accounts[pool]["deficit_pct_per_hour"] for pool in eligible)
        score = max((value for value in known if value is not None), default=None)
    reason = "funded_preference" if funded else paced["reason"]
    return {"pool": chosen, "pools": accounts, "excluded": None if chosen else "no_eligible_account",
            "account_reason": reason.partition(":")[0],
            "deficit_pct_per_hour": score,
            "starts_at": selected.get("starts_at"),
            "verdict": selected.get("verdict")}


def choose(kind: str, table: dict, catalog: dict, budget: Mapping | None, *, author_model: str | None = None,
           named_model: str | None = None, now: datetime | None = None) -> dict:
    """A missing reading ranks last and cannot lift a pool limit. Row order breaks ties.

    Across families, candidates within their even line and not ``too_fast`` outrank ones ahead of
    their line or ``too_fast``. When every allowed model in a tier is ahead of its even line, wait
    with ``wait_over_line`` rather than failing ``no_eligible_model`` or dropping to a weaker tier.
    """
    now = now or datetime.now(UTC)
    # Only subscription accounts compete here. API credits can even share an account label.
    if budget is not None and "credit_pools" in budget:
        budget = {"generated_at": budget.get("generated_at"), "pools": budget.get("pools")}
    job = table["jobs"][kind]
    result: dict[str, Any] = {"model": None, "pool": None, "candidates": {},
                              "budget_current": pool_pace.is_current(budget, now)}
    if "via" in job:
        return dict(result, reason=job["via"])
    for_review = bool(job.get("review"))
    author = _identity("claude", author_model, catalog) if author_model else None
    if for_review and not author:
        return dict(result, reason="author_family_unknown")
    for number, tier in enumerate(job["tiers"], start=1):
        eligible_candidates = []
        for order, model in enumerate(tier):
            excluded = None
            if model in table["never"] or model not in table["routes"] or catalog["models"][model]["lifecycle"] != "active":
                excluded = "not_routable"
            elif catalog["models"][model].get("modes") == []:
                excluded = "model_not_open"
            elif job.get("pick") == "named" and model != named_model:
                excluded = "not_named"
            elif for_review and catalog["models"][model]["family"] == catalog["models"][author]["family"]:
                excluded = "author_family"
            if excluded:
                result["candidates"][model] = {"excluded": excluded}
                continue
            account = _account(kind, model, table, budget, now, for_review=for_review)
            result["candidates"][model] = account
            if account["pool"] is not None:
                deficit = account["deficit_pct_per_hour"]
                over_line = (not for_review) and account.get("starts_at") is not None
                eligible_candidates.append((
                    over_line,
                    account.get("verdict"),
                    deficit,
                    order,
                    model,
                    account["pool"],
                    account.get("starts_at"),
                ))
        if eligible_candidates:
            has_measured_peer = any(
                (not over_line) and verdict in ("ok", "too_slow")
                for over_line, verdict, _deficit, _order, _model, _pool, _starts_at in eligible_candidates
            )
            ranked = [
                (
                    1 if over_line else 0,
                    1 if (has_measured_peer and not over_line and verdict == "too_fast") else 0,
                    -deficit if deficit is not None else float("inf"),
                    order,
                    model,
                    pool,
                    starts_at,
                )
                for over_line, verdict, deficit, order, model, pool, starts_at in eligible_candidates
            ]
            held_line, _yield_fast, score, _, model, pool, starts_at = min(ranked)
            if held_line:
                return dict(result, model=model, pool=pool, reason="wait_over_line", wait_until=starts_at, tier=number)
            reason = ("named_member" if job.get("pick") == "named" else "only_eligible" if len(ranked) == 1
                      else "row_order_pace_unknown" if score == float("inf") else "furthest_behind_pace")
            return dict(result, model=model, pool=pool, reason=reason, tier=number)
    return dict(result, reason="no_eligible_model")


def shadow(task: Mapping[str, Any], kind: str | None, budget: Mapping | None, *, refused: bool = False) -> dict:
    """Only copy bounded, value-safe diagnostics. No prompt, private errors or raw budget rows."""
    agent, model = task["agent"], task.get("model") or ""
    actual = None if refused else model
    pool = None if refused else (task.get("credit_pool") or _pool(agent, model, task.get(f"{agent}_account")))
    result: dict[str, Any] = dict(schema=SCHEMA, shadow_only=True, job_kind=None,
                                  source="explicit" if kind is not None else "inferred",
                                  actual_model=actual, actual_pool=pool, model=None, pool=None, match=None)
    table = load_table()
    if kind is None:
        kind = infer_kind(task, table["jobs"])
    if kind not in table["jobs"]:
        return dict(result, reason="unknown_job_kind")
    result.update(job_kind=kind, table_sha256=hashlib.sha256(json.dumps(table, sort_keys=True).encode()).hexdigest())
    job = table["jobs"][kind]
    mode = "orchestrator" if task.get("orchestrator") else task["mode"]
    if "modes" in job and mode not in job["modes"]:
        return dict(result, reason="mode_mismatch")
    catalog = load_model_catalog()
    identity = _identity(agent, model, catalog)
    result.update(choose(kind, table, catalog, budget, named_model=identity, author_model=task.get("review_author_model")))
    if result["model"] and actual:
        result["match"] = (identity, pool) == (result["model"], result["pool"])
    return result
