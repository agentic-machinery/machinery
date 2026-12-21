"""The model a dispatch runs on, chosen from its job kind (#3103).

``model_catalog.yaml`` ``job_routing`` is the approved table: each job kind lists tiers of equal models, with
hard limits per row. :func:`choose` drops every model without an eligible account, then takes the one whose
pool is furthest behind pace: the highest measured deficit (required burn minus measured burn) over its eligible
accounts. The account within the provider stays the pace choice of :func:`pool_pace.choose`. A provider's last
day before a reset orders its own accounts only; it never beats a larger deficit of another provider.

Unknown is never a preference: a model without a measured deficit ranks after every measured one, in row order.
Unknown also never lifts a limit: without a current reading a pool-limited model is not eligible.
:func:`check_selected` applies the table's limits to the finally selected model and account of every dispatch,
explicit pins included.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from lu_machinery.dispatcher import pool_pace
from lu_machinery.dispatcher.store import RefusalError, RefusalReason

SCHEMA = "job-choice.v1"


class JobRoutingRefused(RefusalError):
    """The table allows no model for this request, or not the one it names."""


class NoEligibleModel(JobRoutingRefused):
    """All tiers were exhausted. Keep the candidate inputs without naming a winner."""

    def __init__(self, record: dict[str, Any]):
        super().__init__(RefusalReason.JOB_NO_ELIGIBLE_MODEL,
                         f"job_no_eligible_model: {record['job_kind']}: {_exclusions(record['candidates'])}")
        self.job_choice = record


def _invalid(detail: str) -> JobRoutingRefused:
    return JobRoutingRefused(RefusalReason.JOB_KIND_INVALID, f"job_kind_invalid: {detail}")


def row(kind: str, catalog: Mapping[str, Any]) -> Mapping[str, Any]:
    """The table row of ``kind``; refuses an unknown kind and one another command routes."""
    jobs = catalog["job_routing"]["jobs"]
    if kind not in jobs:
        raise _invalid(f"unknown job kind {kind!r}; known: {', '.join(sorted(jobs))}")
    if "via" in jobs[kind]:
        raise _invalid(f"{kind} is routed by the reviewer resolver: run `python -m lu_machinery.review.closeout_cli "
                       "resolve-reviewer` and execute the command it returns")
    job: Mapping[str, Any] = jobs[kind]
    return job


def check_scope(kind: str, paths: list[str]) -> None:
    """Check the same claims as commit ownership. A glob can reach its whole fixed directory."""
    from lu_machinery.guardrails.delegate_ownership import ClaimKind, normalize_claim, owned_path_matcher
    from lu_machinery.review.security_paths import is_security_sensitive_change

    if not paths:
        raise _invalid(f"{kind} needs --owned-path (or --research-owned-path when read-only), so that "
                       "security-sensitive work can be refused")
    for raw in paths:
        claim = normalize_claim(raw)
        path = claim.norm
        if claim.kind is ClaimKind.UNKNOWN:
            path = re.split(r"[*?\[]", path, maxsplit=1)[0].rpartition("/")[0]
        if owned_path_matcher(raw) is None or is_security_sensitive_change((), [path]):
            raise _invalid(f"{kind} refuses security-sensitive or unclassifiable paths; use a security job kind")


def check_write_scope(kind: str, paths: list[str], repo_key: str, catalog: Mapping[str, Any]) -> None:
    """Use the registered repository at admission and again when extending ownership."""
    job = row(kind, catalog)
    if job.get("security_paths") == "refuse" or (repo_key == "machinery" and kind != "machinery_security_code"):
        check_scope(kind, paths)


def check_request(kind: str, catalog: Mapping[str, Any], request: Mapping[str, Any]) -> None:
    """Apply the row's own limits, which hold for a chosen and for an explicit model.

    ``request`` holds the dispatch options. A read-only task names its scope with ``--research-owned-path``.
    """
    from lu_machinery.review.language_lane import is_ukrainian_review, language_lane_enabled

    job, mode = row(kind, catalog), request["mode"]
    if mode not in job["modes"]:
        raise _invalid(f"{kind} runs in mode {' or '.join(job['modes'])}, not {mode}")
    if job.get("security_paths") == "refuse":
        paths = list(request.get("owned_path") or ())
        if mode == "read-only":
            paths.extend(request.get("research_owned_path") or ())
        check_scope(kind, paths)
    if mode == "workspace-write" and kind != "ukrainian_writing" and language_lane_enabled(request.get("language_lane")):
        raise _invalid(f"{kind} refuses Ukrainian writing (--language-lane); use ukrainian_writing")
    if job.get("review") and _family(request.get("review_author_model"), catalog) is None:
        raise _invalid(f"{kind} needs --review-author-model with a catalog model, to keep the author's family out")
    if job.get("review") == "ukrainian" and not is_ukrainian_review(request):
        raise _invalid(f"{kind} needs --review-profile ukrainian")


def _family(model: str | None, catalog: Mapping[str, Any]) -> str | None:
    from lu_machinery.review.model_catalog import canonical_model_id

    identity = canonical_model_id(model, dict(catalog)) if model else None
    return catalog["models"][identity].get("family") if identity else None


def wire_model(model: str, agent: str, catalog: Mapping[str, Any]) -> str:
    """The id ``--model`` takes for a table model on its agent."""
    from lu_machinery.review.model_catalog import JOB_AGENT_TRANSPORTS

    return str(catalog["models"][model].get("routing_wire_ids", {}).get(JOB_AGENT_TRANSPORTS[agent], model))


def limit_refusal(kind: str | None, model: str, account: str, rows: Mapping[str, Mapping[str, Any]],
                  catalog: Mapping[str, Any]) -> str | None:
    """Why the table keeps ``model`` off ``account`` now, or ``None``. ``rows`` are the agent's current pool rows."""
    table, reading = catalog["job_routing"], rows.get(account)
    for limit in table["pool_limits"]:
        if limit["model"] == model and kind not in limit["only"]:
            deficit = pool_pace.measured_deficit(reading)
            if deficit is None or deficit < 0:
                state = "unknown" if deficit is None else f"{deficit:+.3f}%/h"
                return f"{model} is limited to {', '.join(limit['only'])} while its pool is over pace ({state})"
    return None


def _account(agent: str, default: str, budget: Mapping[str, Any] | None, refusal: Callable[[str], str | None],
             rows: Mapping[str, Mapping[str, Any]], now: datetime, *, fixed: bool) -> tuple[dict[str, Any], list[str]]:
    """The provider's account choice and its eligible labels. ``chosen`` is ``None`` when no account is eligible.

    ``pool_pace.choose`` returns the default account when every account is excluded; here that drops the model.
    """
    record: dict[str, Any]
    if fixed:
        record = {"schema": pool_pace.SCHEMA, "agent": agent, "default": default, "chosen": default,
                  "source": "default", "reason": "review_keeps_default", "candidates": {}}
    else:
        record = pool_pace.choose(agent, default, budget, refusal, now=now)
    candidates = record["candidates"]
    if not candidates:  # one fixed account, or no usable snapshot: only the default account can be judged
        why = "no_capacity" if rows.get(default, {}).get("status") == "near_cap" else refusal(default)
        candidates[default] = {"pools": pool_pace.fixed_pool_inputs(agent, default, budget, now),
                               "deficit_pct_per_hour": pool_pace.measured_deficit(rows.get(default)), "excluded": why}
    eligible = [label for label, item in candidates.items() if item["excluded"] in (None, "pace_unknown")]
    if not eligible:
        record["chosen"] = None
    elif record["chosen"] not in eligible:
        record.update(chosen=eligible[0], source="pace", reason="default_not_eligible")
    return record, eligible


def choose(
    kind: str,
    catalog: Mapping[str, Any],
    budget: Mapping[str, Any] | None,
    *,
    refusal: Callable[[str, str, str], str | None],
    default_account: Callable[[str], str],
    author_model: str | None = None,
    fixed_account: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The choice record of one dispatch: model, agent, effort, account choice and every candidate's inputs.

    ``refusal(agent, wire model, account)`` applies the admission gates. Raises :class:`JobRoutingRefused`, naming
    every refusal, when no tier has an eligible model.
    """
    now = now or datetime.now(UTC)
    table, job = catalog["job_routing"], row(kind, catalog)
    author = _family(author_model, catalog)
    if job.get("review") and author is None:
        raise _invalid(f"{kind} needs --review-author-model: the author's family never reviews")
    generated = (budget or {}).get("generated_at")
    record: dict[str, Any] = {
        "schema": SCHEMA, "job_kind": kind,
        "table_sha256": hashlib.sha256(json.dumps(table, sort_keys=True).encode()).hexdigest(),
        "budget_generated_at": generated, "budget_current": pool_pace.is_current(budget, now), "candidates": {},
    }
    for number, tier in enumerate(job["tiers"], start=1):
        ranked: list[tuple[float, int, str, dict[str, Any]]] = []
        for order, model in enumerate(tier):
            agent = table["routes"][model]["agent"]
            candidate: dict[str, Any] = {"agent": agent, "tier": number, "deficit_pct_per_hour": None, "excluded": None}
            record["candidates"][model] = candidate
            if job.get("review") and catalog["models"][model]["family"] == author:
                candidate["excluded"] = "author_family"
                continue
            rows = pool_pace.subscription_rows(agent, budget, now)
            wire = wire_model(model, agent, catalog)

            def account_refusal(label: str, model=model, agent=agent, wire=wire, rows=rows) -> str | None:
                return limit_refusal(kind, model, label, rows, catalog) or refusal(agent, wire, label)

            account, eligible = _account(agent, default_account(agent), budget, account_refusal, rows, now,
                                         fixed=fixed_account or bool(job.get("review")))
            candidate["accounts"] = account["candidates"]
            if account["chosen"] is None:
                candidate["excluded"] = "no_eligible_account"
                continue
            known = [deficit for label in eligible if (deficit := pool_pace.measured_deficit(rows.get(label))) is not None]
            if known:
                candidate["deficit_pct_per_hour"] = max(known)
            ranked.append((-max(known) if known else float("inf"), order, model, account))
        if ranked:
            deficit, _order, model, account = min(ranked, key=lambda item: item[:2])
            route = table["routes"][model]
            reason = ("only_eligible" if len(ranked) == 1
                      else "row_order_pace_unknown" if deficit == float("inf") else "furthest_behind_pace")
            record.update(model=model, agent=route["agent"], wire_model=wire_model(model, route["agent"], catalog),
                          effort=route["effort"], tier=number, account=account["chosen"], account_choice=account,
                          reason=reason)
            return record
    raise NoEligibleModel(record)


def _exclusions(candidates: Mapping[str, Mapping[str, Any]]) -> str:
    parts = []
    for model, item in candidates.items():
        accounts = "; ".join(f"{label}: {account['excluded']}" for label, account in item.get("accounts", {}).items()
                             if account["excluded"])
        parts.append(f"{model}: {item['excluded']}" + (f" ({accounts})" if accounts else ""))
    return " | ".join(parts)


def identity(agent: str, model: str, catalog: Mapping[str, Any]) -> str | None:
    """The catalog id a ``--model`` value names on ``agent``, through every alias, or ``None`` when unknown."""
    from lu_machinery.dispatcher.checks import _normalize_native_claude_alias
    from lu_machinery.review.model_catalog import canonical_model_id

    return canonical_model_id(_normalize_native_claude_alias(agent, model, dict(catalog)), dict(catalog))


def route(args, aliases: Mapping[str, str], prompt: Callable[[], bytes],
          budget: Callable[[], Mapping[str, Any] | None]) -> dict[str, Any] | None:
    """Resolve a job kind or keep the caller's explicit model and optional reason.

    Returns the choice record, or ``None`` for an explicit model. ``prompt`` and ``budget`` are read only to choose.
    """
    from lu_machinery.review.model_catalog import load_model_catalog

    kind = getattr(args, "job_kind", None)
    catalog = load_model_catalog()
    if kind is not None:
        check_request(kind, catalog, vars(args))
    if args.model is not None:
        if args.agent is None:
            raise _invalid("--model needs --agent")
        if kind is not None and args.effort is None:
            model = identity(aliases.get(args.agent, args.agent), args.model, catalog)
            args.effort = catalog["job_routing"]["routes"].get(model, {}).get("effort")
        return None
    if kind is None:
        raise _invalid("name a --job-kind, or --agent and --model")
    if row(kind, catalog).get("pick") == "named":
        raise _invalid(f"{kind} asks one member at a time: name it with --agent and --model")
    pins = [f"--{name.replace('_', '-')}" for name in
            ("agent", "model_reason", "claude_account", "codex_account", "agy_account", "provider", "print_advisory_binding")
            if getattr(args, name, None) not in (None, False)]
    if pins:
        raise _invalid(f"--job-kind picks the model and account; {', '.join(pins)} needs an explicit --model")
    from lu_machinery.dispatcher.admission import default_account, review_typed

    record = choose(kind, catalog, budget(), refusal=_gates(args, prompt(), catalog), author_model=args.review_author_model,
                    fixed_account=review_typed(vars(args)) or bool(args.risk),
                    default_account=lambda agent: default_account(agent)[0])
    args.agent, args.model, args.effort = record["agent"], record["wire_model"], args.effort or record["effort"]
    record["effort"] = args.effort
    return record


def _gates(args, prompt: bytes, catalog: Mapping[str, Any]) -> Callable[[str, str, str], str | None]:
    """The admission gates a pinned model and account meet, as a refusal of one candidate.

    Admission checks the chosen candidate again; here they keep the table from picking one it would refuse.
    """
    import argparse
    import functools

    from lu_machinery.dispatcher import admission, checks, git, providers
    from lu_machinery.dispatcher.environment import orchestrator_identity

    orchestrator = args.mode == "orchestrator"
    mode = "workspace-write" if orchestrator else args.mode
    repo = git.resolve_repo(args.repo)[0]

    def candidate(agent: str, model: str) -> argparse.Namespace:
        return argparse.Namespace(**{**vars(args), "agent": agent, "model": model, "mode": mode})

    @functools.cache
    def model_refusal(agent: str, model: str) -> str | None:
        trial = candidate(agent, model)
        try:
            if mode == "read-only" and (why := providers.read_only_refusal(agent)):
                return why
            if orchestrator:
                orchestrator_identity(getattr(args, "stream", None) or "", agent=agent, model=model)
            checks.check_model_admission(agent, model, mode, vars(trial), prompt)
            # A job kind cannot grant a helper its task family (#2643). The full helper
            # check still inspects the actual start tree once dispatch has resolved it.
            roles = catalog["models"][identity(agent, model, catalog)]["roles"]
            if "mechanical_only" in roles and trial.research_task_family not in set(roles) - {"mechanical_only"}:
                return "MECHANICAL_TASK_REFUSED: declare a catalog-eligible --research-task-family"
            checks.check_bounded_advisory(trial, model, repo, prompt)
        except (OSError, ValueError) as exc:
            return f"{type(exc).__name__}: {str(exc)[:200]}"
        return None

    def refusal(agent: str, model: str, account: str) -> str | None:
        record = {**vars(candidate(agent, model)), "mode": args.mode}
        return model_refusal(agent, model) or admission.account_refusal(agent, model, account, record)

    return refusal


def account_limits(args, agent: str, budget: Callable[[], Mapping[str, Any] | None],
                   now: datetime | None = None) -> Callable[[str], str | None]:
    """Why the table keeps the selected ``args.model`` off an account now. Reads the budget only for a limited model."""
    from lu_machinery.review.model_catalog import load_model_catalog

    catalog = load_model_catalog()
    model = identity(agent, args.model, catalog)
    if model is None or not _is_limited(model, catalog):
        return lambda account: None
    now = now or datetime.now(UTC)
    rows = pool_pace.subscription_rows(agent, budget(), now)
    return lambda account: limit_refusal(getattr(args, "job_kind", None), model, account, rows, catalog)


def check_selected(args, agent: str, account: str | None, budget: Callable[[], Mapping[str, Any] | None],
                   *, repo_key: str, choice: Mapping[str, Any] | None = None) -> None:
    """Refuse a finally selected model and account the table does not allow, whichever path selected them.

    A read-only review on a catalogued review candidate is exempt from the never list only: the reviewer resolver
    and its ladders decide that seat, not this table. Every other limit still applies to it.
    """
    from lu_machinery.dispatcher.admission import review_typed
    from lu_machinery.review.model_catalog import load_model_catalog
    from lu_machinery.review.record_cf_verdict import _review_candidates

    catalog = load_model_catalog()
    model = identity(agent, args.model, catalog)
    reviewer = (model is not None and args.mode == "read-only" and review_typed(vars(args))
                and bool(_review_candidates({**vars(args), "agent": agent}, model)))
    if model in catalog["job_routing"]["never"] and not reviewer:
        raise JobRoutingRefused(RefusalReason.MODEL_NOT_ROUTABLE,
                                f"model_not_routable: {model} is on the routing table's never list")
    table = catalog["job_routing"]
    kind = getattr(args, "job_kind", None)
    if kind is None and table["routes"].get(model, {}).get("listed_only"):
        raise JobRoutingRefused(RefusalReason.MODEL_NOT_ROUTABLE,
                                f"model_not_routable: {model} runs only for the job kinds that list it")
    if kind is not None:
        job = row(kind, catalog)
        if not any(model in tier for tier in job.get("tiers", ())):
            raise JobRoutingRefused(RefusalReason.MODEL_NOT_ROUTABLE,
                                    f"model_not_routable: {model} runs only for the job kinds that list it")
        route = table["routes"][model]
        if agent != route["agent"] or (kind == "machinery_security_code" and args.effort != route["effort"]):
            raise _invalid(f"{kind} needs {route['agent']} at {route['effort']} effort")
        if job.get("review") and _family(args.review_author_model, catalog) == catalog["models"][model]["family"]:
            raise _invalid(f"{kind} refuses the author's family")
        if args.mode == "workspace-write" and "workspace-write" in job["modes"]:
            check_write_scope(kind, args.owned_path, repo_key, catalog)
    if choice is not None:
        candidate = choice["candidates"][choice["model"]]
        resolved = candidate["accounts"].get(account)
        if (model != choice["model"] or account != choice["account"] or resolved is None
                or resolved["excluded"] not in (None, "pace_unknown")):
            raise _invalid("the resolved model or account differs from the eligible job choice")
    if why := account_limits(args, agent, budget)(account or ""):
        raise JobRoutingRefused(RefusalReason.MODEL_NOT_ROUTABLE, f"model_not_routable: {why}")


def _is_limited(model: str, catalog: Mapping[str, Any]) -> bool:
    """Whether the table limits ``model`` by a pool reading, so a check needs the budget snapshot."""
    table = catalog["job_routing"]
    return any(limit["model"] == model for limit in table["pool_limits"])


def summary(record: Mapping[str, Any]) -> str:
    """One stderr line naming the choice and every candidate's deficit or exclusion."""
    parts = []
    for model, item in record["candidates"].items():
        deficit = item["deficit_pct_per_hour"]
        parts.append(f"{model} " + (item["excluded"] or ("pace unknown" if deficit is None else f"{deficit:+.3f}%/h")))
    return (f"dispatcher: job kind {record['job_kind']} -> {record['model']} on {record['agent']} account "
            f"{record['account']} ({record['reason']}; {'; '.join(parts)})")
