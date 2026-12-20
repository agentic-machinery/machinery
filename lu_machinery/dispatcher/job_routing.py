"""The model a dispatch runs on, chosen from its job kind (#3103).

``model_catalog.yaml`` ``job_routing`` is the approved table: each job kind lists tiers of equal models, with
hard limits per row. :func:`choose` drops every model without an eligible account, then takes the one whose
pool is furthest behind pace: the highest measured deficit (required burn minus measured burn) over its eligible
accounts. The account within the provider stays the pace choice of :func:`pool_pace.choose`. A provider's last
day before a reset orders its own accounts only; it never beats a larger deficit of another provider.

Unknown is never a preference: a model without a measured deficit ranks after every measured one, in row order.
Unknown also never lifts a limit: without a current reading a pool-limited or reset-limited model is not eligible.
:func:`check_selected` applies the table's limits to the finally selected model and account of every dispatch,
explicit pins included.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from lu_machinery.dispatcher import pool_pace
from lu_machinery.dispatcher.store import RefusalError, RefusalReason

SCHEMA = "job-choice.v1"


class JobRoutingRefused(RefusalError):
    """The table allows no model for this request, or not the one it names."""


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


def _scope(paths: list[str]) -> list[str]:
    """The paths to classify: each one normalized, and a pattern by its fixed ancestor too.

    The classifier matches literal paths, so ``lu_machinery/**`` or ``docs/../lu_machinery`` must not hide one.
    """
    scope = []
    for path in paths:
        fixed = re.split(r"[*?\[]", path, maxsplit=1)[0]
        if fixed != path:
            scope.append(posixpath.normpath(fixed.rpartition("/")[0] or "."))
        scope.append(posixpath.normpath(path))
    return scope


def check_request(kind: str, catalog: Mapping[str, Any], request: Mapping[str, Any]) -> None:
    """Apply the row's own limits, which hold for a chosen and for an explicit model.

    ``request`` holds the dispatch options. A read-only task names its scope with ``--research-owned-path``.
    """
    from lu_machinery.review.language_lane import is_ukrainian_review, language_lane_enabled
    from lu_machinery.review.security_paths import is_security_sensitive_change

    job, mode = row(kind, catalog), request["mode"]
    owned = _scope([*(request.get("owned_path") or ()), *(request.get("research_owned_path") or ())])
    if mode not in job["modes"]:
        raise _invalid(f"{kind} runs in mode {' or '.join(job['modes'])}, not {mode}")
    if job.get("security_paths") == "refuse":
        if not owned:
            raise _invalid(f"{kind} needs --owned-path (or --research-owned-path when read-only), so that "
                           "security-sensitive work can be refused")
        if any(path.startswith(("/", "..")) for path in owned) or is_security_sensitive_change((), owned):
            raise _invalid(f"{kind} refuses security-sensitive owned paths; use a security job kind")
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
                  catalog: Mapping[str, Any], now: datetime) -> str | None:
    """Why the table keeps ``model`` off ``account`` now, or ``None``. ``rows`` are the agent's current pool rows."""
    table, reading = catalog["job_routing"], rows.get(account)
    hours = table["routes"].get(model, {}).get("max_hours_to_reset")
    if hours is not None:
        listed = kind is not None and any(model in tier for tier in table["jobs"].get(kind, {}).get("tiers", ()))
        if not listed:
            return f"{model} runs only for the job kinds that list it"
        left = pool_pace.hours_to_reset(reading, now)
        if left is None or left > hours:
            return f"{model} runs only within {hours} h of the account's reset ({'unknown' if left is None else f'{left:.1f} h left'})"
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
        candidates[default] = {"pools": {}, "deficit_pct_per_hour": None, "excluded": why}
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
                return limit_refusal(kind, model, label, rows, catalog, now) or refusal(agent, wire, label)

            account, eligible = _account(agent, default_account(agent), budget, account_refusal, rows, now,
                                         fixed=bool(job.get("review")))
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
    raise JobRoutingRefused(
        RefusalReason.JOB_NO_ELIGIBLE_MODEL, f"job_no_eligible_model: {kind}: {_exclusions(record['candidates'])}")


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
    """Set ``args.agent``, ``model`` and ``effort`` from ``--job-kind``; check an explicit ``--model``'s reason.

    Returns the choice record, or ``None`` for an explicit model. ``prompt`` and ``budget`` are read only to choose.
    """
    from lu_machinery.review.model_catalog import load_model_catalog

    kind, reason = getattr(args, "job_kind", None), getattr(args, "model_reason", None)
    catalog = load_model_catalog()
    if kind is not None:
        check_request(kind, catalog, vars(args))
    if args.model is not None:
        if args.agent is None:
            raise JobRoutingRefused(RefusalReason.MODEL_REASON_REQUIRED, "model_reason_required: --model needs --agent")
        if reason is None or not reason.strip():
            raise JobRoutingRefused(RefusalReason.MODEL_REASON_REQUIRED,
                                    "model_reason_required: --model needs --model-reason; or name a --job-kind")
        if kind is not None and (job := row(kind, catalog)).get("pick") == "named":
            members = [model for tier in job["tiers"] for model in tier]
            if identity(aliases.get(args.agent, args.agent), args.model, catalog) not in members:
                raise _invalid(f"{kind} members are {', '.join(members)}")
        return None
    if kind is None:
        raise JobRoutingRefused(RefusalReason.MODEL_REASON_REQUIRED,
                                "model_reason_required: name a --job-kind, or --agent, --model and --model-reason")
    if row(kind, catalog).get("pick") == "named":
        raise _invalid(f"{kind} asks one member at a time: name it with --agent, --model and --model-reason")
    pins = [f"--{name.replace('_', '-')}" for name in
            ("agent", "model_reason", "claude_account", "codex_account", "agy_account", "provider", "print_advisory_binding")
            if getattr(args, name, None) not in (None, False)]
    if pins:
        raise _invalid(f"--job-kind picks the model and account; {', '.join(pins)} needs an explicit --model")
    from lu_machinery.dispatcher.admission import default_account

    record = choose(kind, catalog, budget(), refusal=_gates(args, prompt()), author_model=args.review_author_model,
                    default_account=lambda agent: default_account(agent)[0])
    args.agent, args.model, args.effort = record["agent"], record["wire_model"], args.effort or record["effort"]
    return record


def _gates(args, prompt: bytes) -> Callable[[str, str, str], str | None]:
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
    return lambda account: limit_refusal(getattr(args, "job_kind", None), model, account, rows, catalog, now)


def check_selected(args, agent: str, account: str | None, budget: Callable[[], Mapping[str, Any] | None]) -> None:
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
    if why := account_limits(args, agent, budget)(account or ""):
        raise JobRoutingRefused(RefusalReason.MODEL_NOT_ROUTABLE, f"model_not_routable: {why}")


def _is_limited(model: str, catalog: Mapping[str, Any]) -> bool:
    """Whether the table limits ``model`` by a pool reading, so a check needs the budget snapshot."""
    table = catalog["job_routing"]
    return ("max_hours_to_reset" in table["routes"].get(model, {})
            or any(limit["model"] == model for limit in table["pool_limits"]))


def summary(record: Mapping[str, Any]) -> str:
    """One stderr line naming the choice and every candidate's deficit or exclusion."""
    parts = []
    for model, item in record["candidates"].items():
        deficit = item["deficit_pct_per_hour"]
        parts.append(f"{model} " + (item["excluded"] or ("pace unknown" if deficit is None else f"{deficit:+.3f}%/h")))
    return (f"dispatcher: job kind {record['job_kind']} -> {record['model']} on {record['agent']} account "
            f"{record['account']} ({record['reason']}; {'; '.join(parts)})")
