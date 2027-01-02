"""Dispatch input, review independence and resource admission checks."""

import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn
from urllib.parse import unquote

import yaml

from lu_machinery.agent_runtime import bounded_advisory as advisory
from lu_machinery.agent_runtime.mechanical_admission import MechanicalAdmissionRefused, refuse_mechanical_task
from lu_machinery.agent_runtime.retired_seat_admission import CommitTree, worktree_trees
from lu_machinery.ai_agent_bridge.routing_guard import (
    SAVANT_MODEL,
    SAVANT_PROVIDER,
    RoutingGuardError,
    assert_model_routing_allowed,
    savant_request_store,
)
from lu_machinery.common import git_credentials, json_depth, profile
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import git, store
from lu_machinery.dispatcher.scope import _literal_root
from lu_machinery.dispatcher.store import RefusalError, RefusalReason
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.review.model_catalog import (
    CURSOR_APPROVED_WIRE_PINS,
    CURSOR_AUTO_OUTSIDE_CODING_TASK_CODE,
    CURSOR_NO_APPROVED_PIN_CODE,
    REVIEW_ACTIVITY,
    activity_role_refusal,
    advisory_role_policy,
    apply_cursor_model_pins,
    canonical_model_id,
    cursor_pinned_models,
    effort_refusal,
    fast_variant_refusal,
    is_cursor_auto_selector,
    load_current_model_catalog,
    load_model_catalog,
    mode_refusal,
    retired_model_refusal,
    unknown_model_refusal,
)

_NATIVE_CLAUDE_ALIASES = frozenset({"haiku", "opus", "sonnet", "fable"})


def check_trial_shadow(agent: str, model: str, record: dict) -> dict:
    """Bind a read-only trial to a successful qualified task on identical input."""
    from lu_machinery.agent_runtime import model_pause
    from lu_machinery.dispatcher.admission import review_typed
    from lu_machinery.review.model_catalog import activity_role_refusal, load_model_catalog

    role, task_id = record.get("trial_role"), record.get("trial_qualified_task")
    if not role and not task_id and not record.get("trial_label"):
        return {}

    def refuse() -> NoReturn:
        raise model_pause.ModelRoleRefused("MODEL_ROLE_TRIAL_REFUSED: a labelled, qualified matching shadow is required")

    if not role or not task_id or record.get("mode") != "read-only":
        refuse()
    if record.get("schema_version") == 2 and record.get("trial_label") != "trial":
        refuse()
    if any(record.get(key) for key in ("require_review_verdict", "review_attempt", "advisory_role", "advisory_binding")):
        refuse()
    role = model_pause.normalize_role(role)
    roles = model_pause.dispatch_roles(record, review=review_typed(record) or bool(record.get("risk")))
    if roles != {role}:
        refuse()
    policy = model_pause.load_role_policy()
    now = model_pause.datetime.now(model_pause.UTC)
    if not any(model_pause._names(model).intersection(model_pause._names(entry["model"]))
               and role in {model_pause.normalize_role(item) for item in entry["roles"]}
               and (start := model_pause._utc(entry["start"])) is not None
               and (review_date := model_pause._utc(entry["review_date"])) is not None
               and start <= now < review_date
               for entry in policy["trials"]):
        refuse()
    qualified = store.read(task_id, missing_ok=True)
    if (not qualified or qualified.get("status") != "done"
            or any(qualified.get(key) for key in ("trial_label", "trial_role", "trial_qualified_task"))
            or qualified.get("task_id") == record.get("task_id")):
        refuse()
    head = record.get("worktree_base_sha") or record.get("pinned_head")
    if (not is_commit_id(head)
            or qualified.get("worktree_base_sha") != head
            or not record.get("prompt_sha256")
            or qualified.get("prompt_sha256") != record["prompt_sha256"]
            or not record.get("repository_id") or qualified.get("repository_id") != record["repository_id"]
            or not qualified.get("run_nonce")
            or record.get("trial_qualified_nonce", qualified["run_nonce"]) != qualified["run_nonce"]):
        refuse()
    if role not in model_pause.dispatch_roles(qualified, review=review_typed(qualified)):
        refuse()
    identity = canonical_model_id(qualified.get("model"))
    trial_identity = canonical_model_id(model)
    catalog = load_model_catalog()["models"]
    if (not identity or not trial_identity or catalog[identity]["lifecycle"] != "active"
            or catalog[trial_identity]["lifecycle"] != "active" or identity == trial_identity):
        refuse()
    model_pause.refuse_model_roles(identity, {role})
    # A completed task alone confers no catalog authority for a role.
    allowed = {"authoring": {"coding", "implementation", "agentic_coding", "document_authoring"},
               "driving": {"orchestration"}}
    for participant in (identity, trial_identity):
        if role in {"review", "advice"}:
            if activity_role_refusal(participant, "review" if role == "review" else "consult"):
                refuse()
        elif not set(catalog[participant]["roles"]).intersection(allowed.get(role, {role})):
            refuse()
    if role == "review":
        from lu_machinery.fleet.claude_account_lane import account_from_record
        from lu_machinery.review.record_cf_verdict import (
            RecordError,
            _task_required_capabilities,
            collect_branch_review_facts,
            default_branch_review_base,
        )
        from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES, evaluate_candidate

        for key in ("review_author_model", "review_profile", "review_mode"):
            if qualified.get(key) != record.get(key):
                refuse()
        try:
            qualified_caps = _task_required_capabilities(qualified)
            record_caps = _task_required_capabilities(
                record if "review_required_capabilities" in record
                else {"review_required_capabilities": record.get("required_capability")}
            )
        except RecordError:
            refuse()
        if qualified_caps != record_caps:
            refuse()
        risk = record.get("review_risk") or record.get("risk")
        if not risk or qualified.get("review_risk") != risk:
            refuse()
        repo, info = git.resolve_repo(qualified.get("repo"))
        tip, base = default_branch_review_base(repo, head)
        facts = collect_branch_review_facts(
            repository=info["github"], repo_root=repo, base_tip_sha=base, head_sha=head,
            task_root=store.tasks_dir(), authorship_exclude_sha=tip,
            owned_paths=tuple(record.get("owned_paths") or record.get("owned_path") or ()),
            subject_seats=record.get("review_subject_seats") or record.get("subject_seat") or (),
            subject_families=record.get("review_subject_families") or record.get("subject_family") or (),
        )
        inputs = facts.resolver_inputs(
            author_model=qualified.get("review_author_model") or "", risk=risk,
            review_profile=qualified.get("review_profile") or "code", structural=True,
            required_capabilities=qualified_caps,
            claude_account=account_from_record(qualified, agent=qualified["agent"]),
        )
        if not any(candidate.route == qualified["agent"]
                   and canonical_model_id(candidate.concrete_model) == identity
                   and evaluate_candidate(candidate, inputs).status == "eligible"
                   for candidate in REVIEW_CANDIDATES.values()):
            refuse()
        # Advisory evaluation retains the risk and capability filters; it cannot fill a formal seat.
        if not any(candidate.route == agent
                   and canonical_model_id(candidate.concrete_model) == trial_identity
                   and evaluate_candidate(candidate, replace(inputs, formal_review=False)).status == "eligible"
                   for candidate in REVIEW_CANDIDATES.values()):
            refuse()
    return {"trial_label": "trial", "trial_qualified_nonce": qualified["run_nonce"]}


def _normalize_native_claude_alias(agent: str, model: str, catalog: dict[str, Any] | None = None) -> str:
    """The catalog id a bare Claude alias names; every other pin is unchanged.

    ``opus``, ``sonnet``, ``haiku`` and ``fable``, with an optional ``[1m]``, are not
    catalog ids. Admission resolves them before unknown or retired-model checks.
    """
    alias = model.strip().casefold().split("[", 1)[0].strip()
    if agent.strip().casefold() != "claude" or alias not in _NATIVE_CLAUDE_ALIASES:
        return model
    if catalog is None:
        from lu_machinery.agent_runtime.model_pause import _newest_claude

        resolved = _newest_claude(alias)
    else:
        models = catalog.get("models") or {}
        prefix = f"claude-{alias}-"
        ids = [
            mid for mid, info in models.items()
            if isinstance(mid, str) and mid.startswith(prefix)
            and isinstance(info, dict) and info.get("family") == "anthropic"
        ]
        resolved = max(
            ids,
            key=lambda mid: tuple(int(part) for part in mid[len(prefix):].split("-") if part.isdigit()),
        ) if ids else None
    if resolved is None:
        raise ValueError("cannot resolve native Claude model alias for bounded admission")
    return resolved


def check_coordinator_model(agent: str, model: str) -> None:
    """Authorize a new turn at stream entry, before the general workspace-write checks."""
    catalog = load_current_model_catalog()
    seat = catalog["orchestrator_seats"].get(agent, {}).get("model_id")
    family = catalog["models"].get(seat, {}).get("family")
    transport = "agy" if agent == "agy" else f"native_{agent}"
    identity = canonical_model_id(_normalize_native_claude_alias(agent, model, catalog), catalog)
    eligible = []
    for name, spec in catalog["models"].items():
        # Unlike automatic driver selection, explicit dispatch pins can use a fallback model.
        if (spec["family"] != family or transport not in spec["transports"]
                or spec["lifecycle"] not in {"active", "fallback"}):
            continue
        # AGY also certifies one launcher selector without granting its other variants the role.
        has_role = "orchestration" in spec["roles"]
        if not has_role and not (agent == "agy" and name == seat):
            continue
        selector = spec.get("routing_wire_ids", {}).get(transport, name)
        if identity == name and (has_role or model in (name, selector)):
            return
        eligible.append(selector)
    raise ValueError(
        f"orchestrator_model_refused: {model!r} cannot coordinate for {agent}. "
        f"Eligible models: {', '.join(sorted(eligible)) or 'none'}"
    )


# Path parts that hold Ukrainian lessons, articles, word data and translations in any fleet repository.
_UKRAINIAN_PATH_PARTS = frozenset({"curriculum", "wiki", "lexicon"})
_UK_LOCALE = re.compile(r"(?:^|[/._-])uk(?:[/._-]|$)")
# Trees of lessons, drafts, sound, language records and translations, by repository key (``config/fleet_repos.yaml``).
_CONTENT_TREES = {
    "public": ("site/src/content", "site/src/data", "site/src/pages/a1", "site/src/pages/bio", "site/src/pages/hist",
               "site/src/pages/readings", "site/page-versions", "site/public/audio", "plans", "registry", "data"),
    "kube-dojo": ("src/content/docs/uk", "src/pages/uk"),
}


def _content_trees(repo: object) -> tuple[str, ...]:
    """The Ukrainian trees of the repository that ``--repo`` (a key, an owner/name or nothing for the default) names."""
    from lu_machinery.review.reviewer_resolver import UKRAINIAN_CONTENT_PATHS

    rows = git_credentials.repository_registry(git._fleet_repos_path())
    key = next((key for key, row in rows.items()
                if (repo in (key, row.get("github"), row.get("alternate_github")) if repo else row.get("default"))), None)
    trees = _CONTENT_TREES.get(str(key), ())
    return (*UKRAINIAN_CONTENT_PATHS, *trees) if key is not None and rows[key].get("default") else trees


def _ukrainian_path(path: str, trees: tuple[str, ...], *, folders: bool = True) -> bool:
    """Whether ``path`` is Ukrainian content or, as a folder or a glob, reaches one of the repository's ``trees``."""
    from lu_machinery.agent_runtime.mechanical_admission import CYRILLIC
    from lu_machinery.fleet.claude_account_lane import no_claude_account
    from lu_machinery.review.reviewer_resolver import ResolverInputs, is_ukrainian_content_change

    literal = (_literal_root(path) or "") if folders else path
    parts = PurePosixPath(literal).parts
    if set(PurePosixPath(path).parts) & _UKRAINIAN_PATH_PARTS or _UK_LOCALE.search(path) or CYRILLIC.search(path):
        return True
    for tree in (PurePosixPath(name).parts for name in trees):
        # A file is judged as it is, a folder by what it may hold. No literal part means the whole repository.
        if parts[:len(tree)] == tree or (folders and tree[:len(parts)] == parts):
            return True
    return is_ukrainian_content_change(ResolverInputs(
        author_model="", claude_account=no_claude_account(), owned_paths=(PurePosixPath(path).as_posix(), literal)))


def _is_grok(model: str | None) -> bool:
    catalog = load_model_catalog()
    return bool(catalog["models"].get(canonical_model_id(model, catalog) or "", {}).get("family") == "xai")


def check_grok_language(model: str | None, options: dict, *, kind: object = None, changed: Iterable[str] = ()) -> None:
    """Refuse every Ukrainian task for a Grok model, in every mode (#3980).

    The task's profile, lane, family, track and page, its job kind and every path it names decide. ``changed`` adds
    the files of the commit it starts from. A brief's own words are not judged here: the rules cover those.
    """
    if not _is_grok(model):
        return
    from lu_machinery.dispatcher.providers import is_ukrainian_content_task

    named = []
    for field in ("owned_path", "research_owned_path", "read_path", "input", "sparse_include"):
        value = options.get(field)
        # A provider's or a peer's second check has the lists as text; main has judged them already.
        named += [item.strip() for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []
    trees = _content_trees(options.get("repo"))
    found = next((path for path in named if _ukrainian_path(path, trees)), None) or next(
        (path for path in changed if _ukrainian_path(path, trees, folders=False)), None)
    found = found or (f"--page {options['page']}" if options.get("page") else None)
    if trees and options.get("mode") == "workspace-write" and not options.get("owned_path"):
        found = found or "without --owned-path the run may write anywhere in this repository"
    # The routing table takes a family for a kind of job too, with either spelling.
    marked = any(str(name or "").strip().casefold().startswith("ukrainian") for name in (kind, options.get("research_task_family")))
    if found is None and not marked and not is_ukrainian_content_task(options):
        return
    where = f" ({found})" if found is not None else ""
    raise ValueError(f"GROK_UKRAINIAN_REFUSED: no Grok model writes, reviews or judges Ukrainian content{where}. "
                     "Use a seat of the Ukrainian route (agents_extensions/shared/rules/model-assignment.md, #3980)")


def check_grok_start(model: str | None, repo: Path, head: str, options: dict) -> None:
    """Refuse a Grok run on a commit whose change against the default branch has Ukrainian content.

    A borrowed tree is refused in both modes: it can stand on a landed lesson, or hold files no check of a commit sees.
    """
    if not _is_grok(model):
        return
    if options.get("cwd"):
        raise ValueError("grok_borrowed_tree_refused: a Grok run never borrows a tree with --cwd. Name the commit with "
                         "--pinned-head or --branch, and dispatch makes a tree of its own (#3980)")
    from lu_machinery.review.record_cf_verdict import default_branch_review_base

    _tip, base = default_branch_review_base(repo, head)
    names = git._git(repo, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, head, raw=True)
    if base == head and (options.get("pinned_head") or options.get("branch") or options.get("base") not in (None, "origin/main")):
        # It has landed already, so the branch adds nothing. What was asked for is the commit itself.
        names = git._git(repo, "diff-tree", "--no-commit-id", "--root", "-r", "-m", "--no-renames", "--name-only", "-z",
                         head, raw=True)
    check_grok_language(model, options, changed=[name for name in names.split("\0") if name])


_REPEATABLE_SELECTORS = frozenset({
    "subject_seat", "subject_family", "review_subject_seats", "review_subject_families",
    "required_capability", "review_required_capabilities",
})


def check_model_admission(agent: str, model: str, mode: str, options: dict, prompt: bytes) -> None:
    """Refuse an unknown model, a reviewer without a review role, and keep the temporary reviewer exception closed.

    An explicit pin with no catalog id is refused after native Claude alias
    normalization and before the red-team exemption. Cursor's ``auto`` selector
    has no catalog id and keeps its own gate. Retired pins are refused before
    checking transport selectors. Red-team-only pins need the scoped check below.
    A review-typed request needs a catalog review role (#9583) before any worktree or provider
    starts; the verdict recorder's later refusal would only discard a run that already happened.
    """
    from lu_machinery.agent_runtime.model_pause import dispatch_roles
    from lu_machinery.review.language_lane import is_ukrainian_review, language_lane_enabled

    # First, and on the spelling as given: identity lookup drops what asks for the fast variant.
    if refusal := fast_variant_refusal(agent, model):
        raise ValueError(refusal)
    catalog = load_model_catalog()
    # C-5307 restores an explicit review pin, not Cursor Auto or other catalog ids.
    if agent == "cursor" and not (cursor_pinned_models(catalog) or CURSOR_APPROVED_WIRE_PINS):
        raise ValueError(
            f"there is no approved Cursor model pin ({CURSOR_NO_APPROVED_PIN_CODE}); "
            "a new pin is an operator decision (GROK-CANCEL-1110)"
        )
    if agent == "cursor":
        if is_cursor_auto_selector(model):
            raise ValueError(
                f"Cursor dispatch requires an exact approved wire pin ({CURSOR_AUTO_OUTSIDE_CODING_TASK_CODE})"
            )
        apply_cursor_model_pins(model, catalog)
    normalized_model = _normalize_native_claude_alias(agent, model, catalog)
    identity = canonical_model_id(normalized_model, catalog)
    if identity is None and not (agent == "cursor" and is_cursor_auto_selector(model)):
        raise ValueError(unknown_model_refusal(model))
    red_team_only = catalog["models"].get(identity, {}).get("red_team_only")
    # Every role refuses a retired catalog model, not only review (product #12946).
    if not red_team_only and (refusal := retired_model_refusal(normalized_model, catalog)):
        raise ValueError(refusal)
    if agent == "agy":
        from lu_machinery.dispatcher.providers.agy import _agy_model_ids, transport_model

        # A generic effort suffix still names a catalog model (gemini-4-argon-xhigh), but agy
        # attests only the selectors the catalog lists, so that run could never succeed.
        listed = _agy_model_ids()
        wire_model = transport_model(model)
        if wire_model not in listed:
            names = sorted(name for name in listed if canonical_model_id(name, catalog) == identity)
            raise ValueError(f"model {model!r} is not an AGY selector the model catalog lists for "
                             f"{identity}; listed: {', '.join(names) or 'none'}")
    # Operator 2026-11-17: an effort outside the model's catalog list is refused, never mapped.
    if refusal := effort_refusal(identity, options.get("effort"), catalog):
        raise ValueError(refusal)
    if refusal := mode_refusal(identity, mode, catalog):
        raise ValueError(refusal)
    check_grok_language(identity, options)
    if not red_team_only:
        # Coordinator roles are checked at turn entry. Infer review from every review flag, --risk,
        # --review-mode, --language-lane, the subject selectors and a review research role.
        # Provider re-checks read the task's str()-serialized options, where an unused repeatable
        # selector (--subject-seat, --subject-family) arrives as "[]"; that empty selector must not
        # type the run as a review. Only those list fields are normalized: a scalar review flag
        # given the literal value "[]" (--review-mode '[]') still types the run as a review.
        typed = {key: value for key, value in options.items()
                 if key not in _REPEATABLE_SELECTORS or value not in ([], "[]")}
        typed["language_lane"] = language_lane_enabled(typed.get("language_lane"))
        reviewed = identity is not None and (
            "review" in dispatch_roles(typed) or (mode == "read-only" and bool(typed.get("branch")))
            or bool(typed.get("required_capability") or typed.get("review_required_capabilities"))
        )
        role_model = model if agent == "agy" else identity
        if reviewed and (refusal := activity_role_refusal(role_model, REVIEW_ACTIVITY, catalog)):
            raise ValueError(refusal)
        if reviewed:
            # Provider rechecks can receive the caller's alias rather than the CLI's resolved route.
            from lu_machinery.config_layer.agent_defaults import agent_aliases

            agent = agent_aliases().get(agent, agent)
        if reviewed and is_ukrainian_review(typed) and not any(
            candidate["route"] == agent and candidate["model_id"] == identity
            and "ukrainian" in candidate["review_profiles"]
            for candidate in catalog["review_candidates"].values()
        ):
            raise ValueError("UKRAINIAN_REVIEW_SEAT_REFUSED: select an eligible Sources-enabled Ukrainian reviewer")
        if reviewed and not is_ukrainian_review(typed):
            # Use the recorder's account-aware lookup. Two routes for the same model
            # need not have the same profiles, even on the same harness.
            from lu_machinery.review.record_cf_verdict import _review_candidates

            profile = str(typed.get("review_profile") or "code").strip().casefold()
            candidates = _review_candidates({**typed, "agent": agent}, normalized_model)
            profile_candidates = [candidate for candidate in candidates if profile in candidate.review_profiles]
            if mode == "read-only" and not profile_candidates:
                raise RefusalError(
                    RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
                    f"review_profile_refused: review profile exclusion for {agent}/{identity} ({profile})",
                )
            effort_candidates = profile_candidates or candidates
            required_efforts = {candidate.required_effort for candidate in effort_candidates}
            if effort_candidates and None not in required_efforts:
                raw_effort = typed.get("effort")
                actual_effort = raw_effort.strip().casefold() if isinstance(raw_effort, str) and raw_effort.strip() else None
                if actual_effort not in required_efforts:
                    expected = ", ".join(sorted(effort for effort in required_efforts if effort is not None))
                    raise RefusalError(
                        RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
                        f"review_effort_refused: {agent}/{identity} formal review requires effort {expected}, "
                        f"got {actual_effort or 'unspecified'}",
                    )
        if identity == SAVANT_MODEL or options.get("provider") == SAVANT_PROVIDER:
            _check_savant_route(agent, model, identity, mode, options)
        elif any(options.get(field) is not None for field in ("data_class", "max_tokens")):
            raise ValueError("--data-class and --max-tokens apply only to the Savant test route")
        return
    context = {key: options.get(key) for key in ("review_mode", "review_profile", "requested_role")}
    context.update(author_model=options.get("review_author_model"),
                   transport="native_codex" if agent == "codex" and model == identity else agent)
    if refusal := retired_model_refusal(normalized_model, catalog, review_context=context):
        raise ValueError(refusal)
    if (mode != "read-only" or options.get("language_lane") or options.get("advisory_role")
            or options.get("advisory_task") or options.get("advisory_binding")
            or str(options.get("research_track") or "").startswith("l2-uk")
            or options.get("research_task_family") not in (None, "review", "code-review", "review-routing")
            or options.get("research_role") not in (None, "review")
            or not options.get("branch") or not options.get("pr")
            or not is_commit_id(options.get("pinned_head"))
            or options.get("require_review_verdict") not in (True, "True")
            or options.get("risk") not in {"low", "medium"}
            or not re.search(rb"\bred[-_ ]team\b", prompt, re.IGNORECASE)):
        raise ValueError("Temporary reviewer exception requires a fresh, branch-pinned red-team code review, with no other role (#10437)")


def _check_savant_route(agent: str, model: str, identity: str | None, mode: str, options: dict) -> None:
    """Savant is admitted only on its explicit, classified routes.

    Read-only: advisory or test. Workspace-write (#898): implementation only, with a public data class and owned
    paths; ``check_private_input`` refuses a private repository for a public class.
    """
    if identity != SAVANT_MODEL:
        raise ValueError(f"savant_model_refused: the SubQ endpoint requires {SAVANT_MODEL}")
    try:
        assert_model_routing_allowed(
            model, context="dispatch", transport=f"{agent}/{options.get('provider')}",
            data_class=options.get("data_class"),
        )
    except RoutingGuardError as exc:
        raise ValueError(str(exc)) from None
    if options.get("advisory_role"):
        raise ValueError("savant_role_refused: Savant records no advisory decision")
    if mode != "workspace-write":
        if options.get("research_role") not in {"advisory", "test"}:
            raise ValueError("savant_role_refused: use --research-role advisory or test, or --mode workspace-write "
                             "with --research-role implementation")
        return
    from lu_machinery.dispatcher.providers.opencode import savant_tools

    if options.get("research_role") != "implementation":
        raise ValueError("savant_role_refused: a write run needs --research-role implementation")
    if not savant_tools(options.get("data_class")):
        raise ValueError("savant_write_refused: a write run needs --data-class public-code or public-docs")
    if options.get("owned_path") in (None, [], "[]"):
        raise ValueError("savant_write_refused: a write run needs --owned-path")


def advisory_binding(args, prompt: bytes) -> tuple[dict, str, str]:
    """Bind every dispatch input except attribution, parser plumbing and envelope reference."""
    excluded = {"command", "initiator", "advisory_task", "print_advisory_binding"}
    bound = {key: value for key, value in vars(args).items() if key not in excluded}
    prompt_sha = store.digest(prompt)
    return bound, prompt_sha, advisory.binding_digest(advisory.canonical_sha256(bound), prompt_sha)


def check_bounded_advisory(args, model: str, repo: Path, prompt: bytes) -> dict:
    """Apply the legacy bounded-worker policy before creating a worktree or starting a provider."""
    try:
        canonical = canonical_model_id(_normalize_native_claude_alias(args.agent, model))
        requirement = advisory.bounded_requirement(
            canonical, mode=args.mode, task_family=args.research_task_family, review_profile=args.review_profile,
            owned_paths=[*args.owned_path, *args.research_owned_path], repo_root=repo,
        )
        task = args.advisory_task
        if task is not None and (not task.strip() or task.strip() == args.task_id or requirement is None):
            raise advisory.AdvisoryRefused(advisory.FLAG_CONFLICT, "--advisory-task must name another task for a bounded worker")
        if requirement is None:
            return {}
        bound, prompt_sha, binding = advisory_binding(args, prompt)
        if task is None:
            if canonical is not None and canonical in advisory.driver_brief_models() and args.research_task_family in {
                "bounded_implementation", "readonly_recon", "mechanical_classification",
            }:
                try:
                    brief_text = prompt.decode("utf-8")
                except UnicodeDecodeError:
                    raise advisory.AdvisoryRefused(
                        advisory.DRIVER_BRIEF_REFUSED, "the bound driver brief is not valid UTF-8",
                    ) from None
                owned = advisory.validate_driver_brief(
                    bound, repo_root=repo, brief_sha256=prompt_sha, model_id=canonical, brief_text=brief_text,
                )
                return {"driver_brief": dict(advisory_args=bound, prompt_sha256=prompt_sha,
                                             dispatch_args_sha256=binding, owned_paths=owned)}
            raise advisory.AdvisoryRefused(advisory.ENVELOPE_REQUIRED, f"{requirement}; use --advisory-task TASK_ID")
        if args.prompt == "-" or args.prompt_file == "-":
            raise advisory.AdvisoryRefused(advisory.FLAG_CONFLICT, "bounded dispatch requires --prompt or --prompt-file, not stdin")
        path = store.record_path(task.strip())
        path = store.locate_task_record(path.parent, task.strip()) or path
        envelope = advisory.load_envelope(task.strip(), state_path=path, binding_sha256=binding, repo_root=repo)
        advisory.require_owned_paths_match(envelope.owned_paths, args.owned_path)
        return {"advisory_envelope": envelope.state_record(
            requirement, args=bound, prompt_sha256=prompt_sha, repo_root=repo, execution=None,
        )}
    except advisory.AdvisoryRefused as exc:
        raise ValueError(str(exc)) from None


def check_helper_admission(args, model: str, repo: Path, worktree: Path, start: str, prompt: bytes) -> bool:
    """Whether ``model`` is a helper-only model, admitted for this typed task (#2643).

    A helper-only model has no default work, and neither a driver brief nor an advisor envelope widens what it
    may do. Owned content is read where the task will run: the reused worktree, or the planned start commit.
    """
    from lu_machinery.dispatcher.admission import review_typed

    catalog = load_model_catalog()
    identity = canonical_model_id(_normalize_native_claude_alias(args.agent, model), catalog)
    if identity is None or "mechanical_only" not in catalog["models"][identity]["roles"]:
        return False
    try:
        refuse_mechanical_task(
            (identity,), mode=args.mode, task_family=args.research_task_family, task_role=args.research_role,
            paths=[*args.owned_path, *args.research_owned_path], review=review_typed(vars(args)) or bool(args.risk),
            language_lane=bool(args.language_lane), research_track=args.research_track,
            task_prompt=prompt.decode("utf-8", "surrogateescape"),
            trees=lambda: worktree_trees(worktree) if worktree.is_dir() else [CommitTree(repo, start)],
        )
    except MechanicalAdmissionRefused as exc:
        raise ValueError(str(exc)) from None
    return True


def check_advisory_role(args, agent: str, model: str) -> dict:
    """Record a read-only advisory decision's catalog role and the digest it binds.

    The worker seals the result at finish (``worker.py``). The consumer of the
    decision, not dispatch, checks that the model is the non-author advisor.
    Only native harnesses run one: their requested model is the model that runs,
    so the seal names it (a runtime-reported model, as on Cursor, is not).
    """
    role, binding = args.advisory_role, args.advisory_binding
    if role is None and binding is None:
        return {}
    if role is None or binding is None:
        raise ValueError("--advisory-role and --advisory-binding are required together")
    if agent not in advisory.ADVISORY_AGENTS:
        raise ValueError(f"--advisory-role runs on a native harness: {sorted(advisory.ADVISORY_AGENTS)}")
    try:
        policy = advisory_role_policy(role)
    except KeyError:
        raise ValueError(f"--advisory-role {role!r} is not a catalog advisory_roles entry") from None
    if args.mode != "read-only":
        raise ValueError("--advisory-role runs read-only")
    if canonical_model_id(model) not in policy.advisor_models:
        raise ValueError(f"--advisory-role {role} runs on a designated advisor: {sorted(policy.advisor_models)}")
    if not re.fullmatch(r"[0-9a-f]{64}", binding):
        raise ValueError("--advisory-binding must be a lowercase sha256 hex digest")
    return {"advisory_role": role, "advisory_route": policy.route, "advisory_binding_sha256": binding}


def _handle_private_input(spec: TaskSpec, message: str) -> None:
    if spec.agent == "muse":
        spec.options["contributor_mode"] = "off"
    else:
        raise ValueError(message)


def _is_private_repo(entry: dict[str, Any]) -> bool:
    return (
        bool(entry.get("private"))
        or entry.get("visibility") == "private"
        or "private" in (entry.get("role") or "")
    )


def check_private_input(spec: TaskSpec, repo_key: str) -> None:
    if spec.agent not in {"muse", "opencode"}:
        return
    repos_path = profile.config_path("fleet_repos", default=machinery_path("config/fleet_repos.yaml"))
    repos = git_credentials.repository_registry(repos_path)
    for item in repos.values():
        private_flag = item.get("private")
        if private_flag is not None and type(private_flag) is not bool:
            raise ValueError("invalid fleet repository registry")
    private_payload = False
    if spec.agent == "opencode" and spec.provider == SAVANT_PROVIDER:
        private_payload = not savant_request_store(spec.options.get("data_class"))
        entry = repos.get(repo_key, {})
        role = entry.get("role") or ""
        visibility = entry.get("visibility")
        known_visibility = role.startswith(("public-", "private-")) or visibility in {"public", "private"}
        if not known_visibility:
            raise ValueError("savant_repository_refused: the target must be a registered repository with a known visibility")
        if not private_payload and _is_private_repo(entry):
            raise ValueError("savant_repository_refused: private repositories require a private data class")
    private = {key: item for key, item in repos.items() if _is_private_repo(item)}
    # A non-target sibling need not be checked out to protect its declared path.
    roots = [(git.repos_root() / item["local_name"]).resolve() if item.get("external")
             else git.resolve_repo(key)[0] for key, item in private.items()]
    if not private_payload:
        if git.resolve_repo(repo_key)[0] in roots:
            return _handle_private_input(spec, "private input is not permitted for this agent")
        origin = spec.options.get("prompt_file")
        if origin and origin != "-" and any(Path(origin).resolve().is_relative_to(root) for root in roots):
            return _handle_private_input(spec, "private prompt file is not permitted for this agent")
    # The content contract is lexical: decode once, then compare without changing provider input.
    text = unquote(spec.prompt_file.read_text()).casefold()
    identifiers = [str(root) for root in roots]
    if not private_payload:
        identifiers.extend(item.get(field) or "" for item in private.values() for field in ("local_name", "github"))
    if any(identifier.casefold() in text for identifier in identifiers if identifier):
        _handle_private_input(spec, "private path input is not permitted for this agent")


def _model_families() -> dict[str, str | None]:
    models = load_model_catalog()["models"]
    families = {}
    for name, item in models.items():
        for identifier in [
            name,
            *item.get("aliases", []),
            *item.get("routing_wire_ids", {}).values(),
            *item.get("runtime_model_ids", []),
        ]:
            families[identifier] = item.get("family")
    return families


def check_review_family(author_model: str | None, reviewer_model: str, *, review_mode: str | None = None) -> None:
    if author_model is None:
        return
    if review_mode == "red_team" and load_model_catalog()["models"].get(
        canonical_model_id(reviewer_model), {},
    ).get("red_team_only"):
        return  # The scoped admission and complete branch facts both still bind.
    families = _model_families()
    author, reviewer = families.get(author_model), families.get(reviewer_model)
    if not author or not reviewer:
        raise RefusalError(RefusalReason.REVIEW_INDEPENDENCE, "review independence requires two known, different model families")
    if review_mode == "red_team":
        return  # Complete branch facts and red-team seat rules bind in check_branch_author_families.
    if author == reviewer:
        raise RefusalError(RefusalReason.REVIEW_INDEPENDENCE, "review independence requires two known, different model families")


_LESSON_SLUG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")


def _is_lesson_slug(value: object) -> bool:
    """Whether ``value`` is a lowercase hyphen-separated ASCII slug (``[a-z0-9]+(?:-[a-z0-9]+)*``)."""
    if not isinstance(value, str) or not value:
        return False
    return all(part and _LESSON_SLUG_CHARS.issuperset(part) for part in value.split("-"))


def _is_canary_lesson_path(path: str, level: str, slug: str, lesson: int) -> bool:
    """Whether ``path`` matches the product's anonymized canary draft layout (``canary_state_dir``)."""
    prefix = f"curriculum/l2-uk-en/evidence/{level}/_state/{slug}/canary/"
    suffix = f"/site/{lesson}.mdx"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return False
    labels = path[len(prefix):-len(suffix)].split("/")
    return len(labels) == 2 and all(_is_lesson_slug(label) for label in labels)


def _bound_lesson_writer(
    args,
    repo: Path,
    head_sha: str,
    *,
    manifest_bytes: bytes | None = None,
    manifest_sha256: str | None = None,
) -> tuple[str, str | None] | None:
    """Resolve the writer family and optional task id of a canonical bound lesson review from ``head_sha``.

    Returns ``None`` for non-bound reviews, bound manifests whose ``kind`` is not ``lesson``, and
    anonymized writer-canary manifests (whose writer record stays outside the review checkout).
    Verifies ``manifest_bytes`` against ``manifest_sha256`` when supplied so the writer lookup uses
    the exact manifest snapshot bound to the attempt, and fails closed when a bound lesson manifest
    is malformed or its committed ``lesson-<n>.writer.yaml`` is missing, not a regular file,
    unreadable, or names no concrete model family.
    """
    manifest_arg = getattr(args, "review_attempt", None)
    if not manifest_arg or getattr(args, "branch", None) or getattr(args, "pr", None):
        return None
    try:
        raw_manifest = manifest_bytes if manifest_bytes is not None else Path(manifest_arg).read_bytes()
    except OSError as exc:
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, f"review independence: bound attempt manifest unreadable ({exc})") from None
    if manifest_sha256 is not None and store.digest(raw_manifest) != manifest_sha256:
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, "review independence: attempt_manifest_hash_mismatch: the manifest changed after admission")
    try:
        manifest = yaml.safe_load(raw_manifest)
    except yaml.YAMLError as exc:
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, f"review independence: bound attempt manifest unreadable ({exc})") from None
    if not isinstance(manifest, dict):
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, "review independence: bound attempt manifest is not a mapping")
    if manifest.get("kind") != "lesson":
        return None
    level, slug, lesson = manifest.get("level"), manifest.get("slug"), manifest.get("lesson")
    if (
        not isinstance(level, str) or not _is_lesson_slug(level)
        or not isinstance(slug, str) or not _is_lesson_slug(slug)
        or type(lesson) is not int or lesson < 1
    ):
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, "review independence: bound lesson manifest names no valid level, slug or lesson")
    inputs = manifest.get("inputs")
    lesson_entry = inputs.get("lesson") if isinstance(inputs, dict) else None
    lesson_path = lesson_entry.get("path") if isinstance(lesson_entry, dict) else None
    if not isinstance(lesson_path, str):
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, "review independence: bound lesson manifest names no inputs.lesson.path")
    if _is_canary_lesson_path(lesson_path, level, slug, lesson):
        return None
    canonical_lesson_path = f"site/src/content/docs/{level}/{slug}/{lesson}.mdx"
    if lesson_path != canonical_lesson_path:
        raise RefusalError(
            RefusalReason.REVIEW_MANIFEST,
            f"review independence: bound lesson manifest lesson path {lesson_path!r} is not canonical or canary"
        )
    rel = f"curriculum/l2-uk-en/evidence/{level}/_state/{slug}/lesson-{lesson}.writer.yaml"
    try:
        listing = git._git(
            repo, "--no-replace-objects", "ls-tree", "-z", "--full-tree", f"{head_sha}^{{tree}}", "--", rel,
            isolate=True, strip=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review independence: bound lesson writer record unavailable ({exc})") from None
    entries = [entry for entry in listing.split("\0") if entry]
    if len(entries) != 1 or "\t" not in entries[0]:
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review independence: bound lesson writer record {rel} is missing at {head_sha}")
    header, entry_path = entries[0].split("\t", 1)
    parts = header.split()
    if len(parts) != 3 or entry_path != rel or parts[1] != "blob" or parts[0] not in ("100644", "100755"):
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review independence: bound lesson writer record {rel} is not a regular file at {head_sha}")
    try:
        raw = git._git(repo, "--no-replace-objects", "cat-file", "blob", parts[2], isolate=True, strip=False)
        meta = yaml.safe_load(raw)
    except (OSError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review independence: bound lesson writer record {rel} is unreadable ({exc})") from None
    if not isinstance(meta, dict):
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review independence: bound lesson writer record {rel} is not a mapping")
    from lu_machinery.review import second_seat

    writer = None
    for key in ("model", "writer"):
        raw_id = meta.get(key)
        if not isinstance(raw_id, str):
            continue
        try:
            writer = second_seat.concrete_family(raw_id, what=f"lesson-{lesson}.writer.yaml {key}")
            break
        except second_seat.IdentityError:
            continue
    if writer is None:
        raise RefusalError(
            RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE,
            f"review independence: lesson-{lesson}.writer.yaml names no writer model or seat that resolves to a family"
        )
    task_id = meta.get("task_id")
    writer_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    return writer, writer_task_id


def _refuse_catalog_author_exclusion(args, facts, reviewer_model: str) -> None:
    """Refuse a reviewer the catalog bars from the branch's author families, in every mode and tier (C-10093, #4322).

    The verdict recorder qualifies every recorded verdict with the same rule, so admitting the dispatch would
    only spend a review round whose verdict cannot be recorded. Ukrainian reviews keep their seats (C-10094).
    """
    from lu_machinery.dispatcher.cli import ALIASES
    from lu_machinery.fleet.claude_account_lane import account_from_record
    from lu_machinery.review.language_lane import is_ukrainian_review
    from lu_machinery.review.record_cf_verdict import _review_candidates
    from lu_machinery.review.reviewer_resolver import catalog_author_exclusion

    task = {**vars(args), "agent": ALIASES.get(args.agent, args.agent)}
    profile = (args.review_profile or "code").strip().casefold()
    base_inputs = facts.resolver_inputs(
        risk=args.risk or "medium", review_profile="infra" if profile == "security" else profile,
        claude_account=account_from_record(task, agent=task["agent"]), language_lane=is_ukrainian_review(task),
    )
    extra_owned = tuple(getattr(args, "owned_path", None) or ())
    merged_inputs = (
        replace(base_inputs, owned_paths=tuple(dict.fromkeys((*base_inputs.owned_paths, *extra_owned))))
        if extra_owned else None
    )
    refusals = [
        catalog_author_exclusion(candidate, base_inputs, base_inputs.author_families)
        or (
            catalog_author_exclusion(candidate, merged_inputs, merged_inputs.author_families)
            if merged_inputs is not None else None
        )
        for candidate in _review_candidates(task, reviewer_model)
    ]
    if refusals and all(refusals):
        raise RefusalError(RefusalReason.REVIEW_REVIEWER_INELIGIBLE, f"review admission: reviewer not qualified for this branch: {refusals[0]}")


def check_branch_author_families(
    args,
    repo: Path,
    repository: dict,
    head_sha: str,
    reviewer_model: str,
    low_tier: bool = False,
    manifest_bytes: bytes | None = None,
    manifest_sha256: str | None = None,
) -> str | None:
    """Keep a branch review outside every author family committed on the branch (FR-23, C-2902).

    For a canonical bound lesson review (``--review-attempt`` naming a ``kind: lesson`` manifest
    whose ``inputs.lesson.path`` is the canonical lesson page), independence is judged against that
    lesson attempt's writer family from ``lesson-<n>.writer.yaml`` at ``head_sha`` (matching the
    recorder's ``same_family_review`` rule), rather than every commit author on
    ``origin/main..head_sha``. Anonymized writer-canary lesson manifests keep branch-author checks.

    Families are derived from the branch itself, read with the facts the
    verdict recorder accepts, whether or not ``--review-author-model`` is
    given. The range is always the fetched default branch to the head; the
    caller's ``--base`` only chooses where a worktree starts, never authorship
    (F6). An empty range, a range without attributed authors and a commit with
    an unresolvable author are refusals in every review mode (F9). The family
    comes from each commit's ``X-Agent`` trailer, which is author-controlled
    (the git author is not read): a readable catalog trailer is trusted as
    that family. A red-team review differs only in its seat rule, which the
    recorder applies: it may share an author family.

    Return the attributed task of the exact head, or the sole author task of a clean merge's reviewed range.
    """
    from lu_machinery.review.app_bot_authorship import VERIFIED_APP_BOT
    from lu_machinery.review.record_cf_verdict import (
        RecordError,
        admitted_unknown_history,
        collect_branch_review_facts,
        default_branch_review_base,
        refuse_excluded_only_range,
        require_resolved_branch_authors,
    )
    from lu_machinery.review.reviewer_resolver import review_task_id_comparison_keys
    from lu_machinery.review.security_paths import is_security_sensitive_change

    lesson_writer = _bound_lesson_writer(
        args, repo, head_sha, manifest_bytes=manifest_bytes, manifest_sha256=manifest_sha256,
    )
    if lesson_writer is not None:
        from lu_machinery.dispatcher.cli import ALIASES
        from lu_machinery.review import second_seat

        writer_family, writer_task_id = lesson_writer
        resolved_agent = ALIASES.get(args.agent, args.agent)
        try:
            reviewer = second_seat.concrete_family(
                _normalize_native_claude_alias(resolved_agent, reviewer_model), what="reviewer",
            )
        except (ValueError, second_seat.IdentityError):
            reviewer = None
        if writer_task_id:
            reviewer_ids = review_task_id_comparison_keys(args.task_id or "", agent=resolved_agent)
            if reviewer_ids & review_task_id_comparison_keys(writer_task_id):
                raise RefusalError(RefusalReason.REVIEW_SELF, "SELF_REVIEW_DETECTED: reviewer task equals the lesson writer task")
        if not reviewer or reviewer == writer_family:
            raise RefusalError(
                RefusalReason.REVIEW_INDEPENDENCE,
                f"review independence: reviewer family {reviewer or 'unknown'} is not outside the lesson writer's "
                f"family {[writer_family]}; choose a reviewer from another family"
            )
        return writer_task_id

    red_team = (args.review_mode or "").strip().casefold() == "red_team"
    reviewer = _model_families().get(reviewer_model)
    refused: frozenset[str] = frozenset()
    if (args.branch or args.pr) and not args.trial_role and (args.require_review_verdict or args.pr) and reviewer:
        from lu_machinery.review.review_lineage import (
            LineageRefused,
            ReviewRecordsUnreadable,
            pr_safety_refused_families,
        )

        # A commit trailer may name the damaged record that would otherwise fail authorship lookup first.
        try:
            refused = pr_safety_refused_families(
                store.tasks_dir(), repository=repository["github"], number=args.pr, branch=args.branch,
            )
        except ReviewRecordsUnreadable as exc:
            raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, exc.message) from None
        except LineageRefused as exc:
            raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review admission: {exc}") from None
    try:
        tip, base = default_branch_review_base(repo, head_sha)
        args.review_base = base  # store.new_record compares it with the target the brief declares
        # Untrailered history is admissible only to a red team, by an existing admission receipt.
        history = (
            admitted_unknown_history(repository=repository["github"], branch=args.branch, head_sha=head_sha,
                                     task_root=store.tasks_dir(), repo_root=repo)
            if red_team and args.branch else ()
        )
        facts = collect_branch_review_facts(
            repository=repository["github"], repo_root=repo, base_tip_sha=base, head_sha=head_sha,
            task_root=store.tasks_dir(), authorship_exclude_sha=tip, unknown_history=history,
            subject_seats=getattr(args, "subject_seat", None) or (),
            subject_families=getattr(args, "subject_family", None) or (),
        )
        refuse_excluded_only_range(facts, repo_root=repo, exclude_sha=tip)
        require_resolved_branch_authors(facts)
    except (RecordError, OSError, subprocess.SubprocessError) as exc:
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, f"review independence: branch author families unavailable ({exc})") from None
    if not facts.existing_families:
        raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, "review independence: the reviewed range has no attributed author commits")
    contributions = [commit for commit in facts.commits if commit.family is not None]
    head_contributions = [commit for commit in contributions if commit.sha == head_sha]
    author_ids = {commit.task_store_id for commit in (head_contributions or contributions)}
    author_task_id = author_ids.pop() if len(author_ids) == 1 else None
    protected = is_security_sensitive_change(facts.changed_paths)
    if low_tier:
        if protected:
            raise RefusalError(RefusalReason.REVIEW_REVIEWER_INELIGIBLE, "review admission: Low tier conflicts with security-sensitive changes")
        if any(c.family and c.source != VERIFIED_APP_BOT and not (c.task_id or c.record_task_id) for c in facts.commits):
            raise RefusalError(RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE, "AUTHOR_IDENTITY_UNRESOLVED: Low-tier review needs attributed author task identities")
        reviewer_ids = review_task_id_comparison_keys(args.task_id or "", agent=args.agent)
        if any(reviewer_ids & review_task_id_comparison_keys(task) for task in facts.author_task_ids):
            raise RefusalError(RefusalReason.REVIEW_SELF, "SELF_REVIEW_DETECTED: reviewer task equals a branch author task")
    if reviewer in refused:
        raise RefusalError(
            RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
            f"review admission: provider safety filter already refused this pull request for family {reviewer}; "
            "choose a reviewer from another family",
        )
    if red_team:
        from dataclasses import replace

        from lu_machinery.dispatcher.cli import ALIASES
        from lu_machinery.fleet import claude_account_lane
        from lu_machinery.review.language_lane import is_ukrainian_review
        from lu_machinery.review.record_cf_verdict import missing_same_model_author_task
        from lu_machinery.review.reviewer_resolver import (
            red_team_seat_refusal,
            same_model_lesson_red_team_allowed,
        )

        rt_task = {**vars(args), "agent": ALIASES.get(args.agent, args.agent)}
        if is_ukrainian_review(rt_task) or str(getattr(args, "research_track", "") or "").strip().casefold().startswith("l2-uk"):
            raise RefusalError(
                RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
                "RED_TEAM_REFUSED: Ukrainian-language reviews stay cross-family",
            )
        if (args.review_profile or "code").strip().casefold() != "code":
            raise RefusalError(
                RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
                "RED_TEAM_REFUSED: code review requires review_profile=code",
            )
        if getattr(args, "continuation", None):
            raise RefusalError(
                RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
                "RED_TEAM_REFUSED: red-team review requires a fresh session, not a continued session",
            )
        reviewer_ids = review_task_id_comparison_keys(args.task_id or "", agent=args.agent)
        if any(reviewer_ids & review_task_id_comparison_keys(task) for task in facts.author_task_ids):
            raise RefusalError(RefusalReason.REVIEW_SELF, "SELF_REVIEW_DETECTED: reviewer task equals a branch author task")
        rt_inputs = facts.resolver_inputs(
            risk=args.risk or "medium",
            review_profile=(args.review_profile or "code").strip().casefold(),
            author_model=args.review_author_model or "",
            claude_account=claude_account_lane.account_from_record(rt_task, agent=rt_task["agent"]),
            language_lane=is_ukrainian_review(rt_task),
        )
        if getattr(args, "owned_path", None):
            rt_inputs = replace(rt_inputs, owned_paths=(*rt_inputs.owned_paths, *args.owned_path))
        allow_same_model = same_model_lesson_red_team_allowed(rt_inputs, require_changed_paths=True)
        is_red_team_only = bool(
            load_model_catalog()["models"].get(canonical_model_id(reviewer_model), {}).get("red_team_only")
        )
        if allow_same_model and missing_same_model_author_task(facts, (reviewer_model,)):
            raise RefusalError(
                RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE,
                "AUTHOR_IDENTITY_UNRESOLVED: same-model red-team review needs attributed author task identities",
            )
        refusal = red_team_seat_refusal(
            (reviewer_model,),
            author_models=facts.author_models,
            author_model=args.review_author_model,
            author_task_models=facts.author_task_models,
            allow_same_model=allow_same_model,
        )
        if refusal:
            raise RefusalError(RefusalReason.REVIEW_REVIEWER_INELIGIBLE, f"review admission: {refusal}")
        if not allow_same_model and not is_red_team_only:
            if args.review_author_model is not None:
                check_review_family(args.review_author_model, reviewer_model)
            if reviewer in facts.excluded_families:
                from lu_machinery.fleet import credit_lane
                from lu_machinery.review.reviewer_resolver import resolve_reviewer

                try:
                    outside = resolve_reviewer(replace(rt_inputs, routing_snapshot=credit_lane.read_routing_budget()))
                except (OSError, ValueError) as exc:
                    raise RefusalError(
                        RefusalReason.REVIEW_INDEPENDENCE,
                        "RED_TEAM_REFUSED: routing state unavailable",
                    ) from exc
                if outside.selected is not None:
                    raise RefusalError(
                        RefusalReason.REVIEW_INDEPENDENCE,
                        "RED_TEAM_REFUSED: eligible outside-family reviewer takes precedence",
                    )
    required_capabilities = list(getattr(args, "required_capability", None) or ())
    task_extra = {"review_required_capabilities": required_capabilities} if required_capabilities else {}
    if (args.branch or args.pr) and not args.trial_role and (
        protected or low_tier or args.require_review_verdict or required_capabilities
    ):
        from lu_machinery.dispatcher.cli import ALIASES
        from lu_machinery.review.record_cf_verdict import _require_qualified_reviewer

        if not reviewer:
            raise RefusalError(RefusalReason.REVIEW_REVIEWER_INELIGIBLE, "review admission: reviewer family is unknown")
        task = {**vars(args), "agent": ALIASES.get(args.agent, args.agent), "review_risk": args.risk, **task_extra}
        mode = "red_team" if red_team else "cross_family"
        try:
            _require_qualified_reviewer(
                facts, task=task, model=reviewer_model, family=reviewer, review_mode=mode, low_tier=low_tier,
                safety_refused_families=refused,
            )
        except RecordError as exc:
            raise RefusalError(RefusalReason.REVIEW_REVIEWER_INELIGIBLE, f"review admission: {exc}") from None
    if (args.branch or args.pr) and not args.trial_role:
        _refuse_catalog_author_exclusion(args, facts, reviewer_model)
    if red_team:
        if is_red_team_only:
            from lu_machinery.fleet import credit_lane
            from lu_machinery.review.reviewer_resolver import resolve_reviewer

            inputs = replace(
                rt_inputs,
                routing_snapshot=credit_lane.read_routing_budget(),
                required_capabilities=frozenset(required_capabilities),
            )
            resolution = resolve_reviewer(inputs, review_mode="red_team")
            if resolution.selected is None or resolution.selected.concrete_model != canonical_model_id(reviewer_model):
                raise RefusalError(RefusalReason.REVIEW_REVIEWER_INELIGIBLE, "RED_TEAM_REFUSED: temporary reviewer is ineligible or an eligible outside-family reviewer takes precedence")
        _check_red_team_outside_blocks(args, repository, head_sha, repo=repo)
        return author_task_id
    if low_tier:
        return author_task_id
    scope = facts
    from lu_machinery.review.language_lane import is_ukrainian_review

    if facts.mixed_family and args.review_profile in {"code", "infra"} and not is_ukrainian_review(vars(args)) and reviewer:
        if reviewer in facts.excluded_families:
            from lu_machinery.dispatcher.cli import ALIASES
            from lu_machinery.review.record_cf_verdict import _qualification_inputs
            from lu_machinery.review.reviewer_resolver import mixed_family_review

            task = {**vars(args), "agent": ALIASES.get(args.agent, args.agent), "review_risk": args.risk, **task_extra}
            inputs = _qualification_inputs(facts, task=task, safety_refused_families=refused)
            try:
                if facts.shared_commit or mixed_family_review(inputs):
                    scope = facts.reviewer_scope(reviewer)
            except RecordError as exc:
                raise RefusalError(RefusalReason.REVIEW_INDEPENDENCE, f"review independence: {exc}") from None
        reviewer_ids = review_task_id_comparison_keys(args.task_id or "", agent=args.agent)
        if any(reviewer_ids & review_task_id_comparison_keys(task) for task in scope.author_task_ids):
            raise RefusalError(RefusalReason.REVIEW_SELF, "SELF_REVIEW_DETECTED: reviewer task equals a branch author task")
    if not reviewer or reviewer in scope.excluded_families:
        raise RefusalError(
            RefusalReason.REVIEW_INDEPENDENCE,
            f"review independence: reviewer family {reviewer or 'unknown'} is not outside the branch's author "
            f"families {sorted(facts.excluded_families)}; choose a reviewer from another family"
        )
    return author_task_id


# ``#N`` or ``owner/repo#N``: the card flag, an override, and the only dependency entry the gate reads.
_ISSUE_REF = re.compile(r"(?:([A-Za-z0-9][\w.-]*/[\w.-]+))?#([1-9][0-9]*)", re.ASCII)
_SLUG = re.compile(r"[A-Za-z0-9][\w.-]*/[\w.-]+", re.ASCII)
_DEPENDENCIES_HEADING = re.compile(r"^ {0,3}##[ \t]+Dependencies\b", re.MULTILINE)
# ``None`` as a finished statement. Words right after it, or after a comma, can limit it: "None except ...".
_NONE_DEPENDENCY = re.compile(r"^none(?:\s*$|[.;]|\s*[(\u2014\u2013]|\s+-)", re.I)
# Anything in ``None`` prose that could be a link or a numbered reference.
_DEPENDENCY_REFERENCE = re.compile(r"[\d\[\]<>]|://|\bwww\.", re.I)


def _is_none_dependency(line: str) -> bool:
    """True for ``None`` alone, or finished by punctuation and followed by prose without a digit, bracket, tag or URL."""
    return bool(_NONE_DEPENDENCY.match(line)) and not _DEPENDENCY_REFERENCE.search(line)


def _dependencies_section(text: str) -> tuple[int, int] | None:
    """Where the text under the card's first rendered ``## Dependencies`` heading starts and ends; None without one.

    A heading in a code fence, an HTML block or a quote is an example. The section ends at the next ``#`` heading:
    ``#12`` underlined with ``---`` is a heading to Markdown but stays an entry here.
    """
    if not _DEPENDENCIES_HEADING.search(text):
        return None
    from markdown_it import MarkdownIt

    from lu_machinery.review.verdict_parser import _commonmark_lines

    tokens = MarkdownIt("commonmark").parse("\n".join(_commonmark_lines(text)))
    headings = [(token.map, token.tag, tokens[index + 1].content) for index, token in enumerate(tokens)
                if token.type == "heading_open" and token.level == 0 and token.markup.startswith("#") and token.map]
    offsets = [0]
    for line in _commonmark_lines(text, keepends=True):
        offsets.append(offsets[-1] + len(line))
    for index, (lines, tag, title) in enumerate(headings):
        if tag == "h2" and title == "Dependencies":
            following = headings[index + 1:]
            return offsets[lines[1]], offsets[following[0][0][0]] if following else len(text)
    return None


def card_dependencies(text: str) -> list[str] | None:
    """The lines of a task card's ``## Dependencies`` section, without bullets, quotes or ``none`` prose; None without one."""
    section = _dependencies_section(text)
    if section is None:
        return None
    lines = (re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?", "", line).strip().strip("`\"'").strip()
             for line in text[slice(*section)].splitlines())
    return [line for line in lines if line and not _is_none_dependency(line)]


def with_dependencies(text: str) -> str:
    """``text`` as a card ``check_task_card`` can read: a missing or empty ``## Dependencies`` section says ``None.``."""
    section = _dependencies_section(text)
    if section is None:
        return f"{text.rstrip()}\n\n## Dependencies\n\nNone.\n".lstrip("\n")
    start, end = section
    if text[start:end].strip():
        return text
    return text[:start].rstrip("\r\n") + "\n\nNone.\n" + (f"\n{text[end:]}" if text[end:] else "")


def _dependency_key(entry: str, repo: str | None) -> str:
    """``owner/repo#N`` for a reference standing alone (``#N`` in ``repo``); any other entry stays as written."""
    match = _ISSUE_REF.fullmatch(entry.strip())
    if match and (match.group(1) or (repo and _SLUG.fullmatch(repo))):
        return f"{(match.group(1) or repo or '').casefold()}#{match.group(2)}"
    return entry.strip()


def _active_issue_slug(slug: str) -> str:
    """Bind transferred issue references to the active slug and preserve other explicit references."""
    from lu_machinery.orchestration.fleet_repos import repository_slugs, resolve_payload_fleet_repo

    return resolve_payload_fleet_repo(slug).active_github if len(repository_slugs(slug)) > 1 else slug


def check_worklist_job(agent: str, model: str, mode: str, kind: object, paths: object) -> None:
    """Check queue metadata on both sides of the CLI boundary without selecting a route."""
    from lu_machinery.dispatcher import brief_gate, job_routing

    if agent not in {"agy", "claude", "codex"} or mode not in {"read-only", "workspace-write"}:
        raise ValueError("invalid_worklist_route")
    if (not isinstance(paths, list) or bool(paths) != (mode == "workspace-write")
            or any(not isinstance(p, str) or not brief_gate._literal(p) or "[" in p or "]" in p for p in paths)
            or len(paths) != len(set(paths))):
        raise ValueError("invalid_owned_paths")
    try:
        jobs = job_routing.load_table()["jobs"]
        catalog = load_model_catalog()
    except (OSError, KeyError, ValueError) as exc:
        raise ValueError("catalog_unavailable") from exc
    if not isinstance(kind, str) or mode not in jobs.get(kind, {}).get("modes", ()):
        raise ValueError("invalid_job_kind_for_mode")
    # Job preferences are shadow-only. Check the requested transport without choosing a model.
    identity = canonical_model_id(model, catalog)
    transport = "agy" if agent == "agy" else f"native_{agent}"
    if not identity or transport not in catalog["models"][identity]["transports"]:
        raise ValueError("invalid_agent_model")


def check_task_card(card: str, allowed: list[str], repo: str | None, *, require_open_issue: bool = False) -> dict:
    """Refuse a dispatch whose task card names a dependency that is not closed, unless allowed (#583).

    ``card`` is ``#N`` or ``owner/repo#N`` (the issue body is the card) or a card file. Each entry of its
    ``## Dependencies`` section must be ``#N`` (in the card's repository) or ``owner/repo#N`` alone on its line,
    or ``none``, alone or as a finished statement ("None. ...") before prose without a digit, bracket, tag or URL.
    An entry that is open, unreadable or not such a reference refuses unless ``allowed``
    (``--allow-open-dependency``) names it. Returns the ``task_card`` record field.
    """
    match = _ISSUE_REF.fullmatch(card.strip())
    if require_open_issue and (not match or allowed):
        raise ValueError("worklist requires a GitHub issue without dependency overrides")
    try:
        if match:
            repo = match.group(1) or repo
            if not (repo and _SLUG.fullmatch(repo)):
                raise ValueError("no GitHub repository")
            endpoint = f"repos/{_active_issue_slug(repo)}/issues/{match.group(2)}"
            issue = json_depth.loads(git._gh("api", endpoint), max_depth=512)
            # GitHub's issues endpoint returns pull requests too.
            if require_open_issue and (issue["state"] != "open" or "pull_request" in issue):
                raise ValueError("worklist requires an open issue")
            text = issue["body"] or ""
            if not isinstance(text, str):
                raise ValueError("invalid issue body")
        else:
            text = Path(card).read_text(encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"task_card_unreadable: {card}: {exc}") from None
    lines = card_dependencies(text)
    if lines is None:
        raise ValueError(f"task_card_unreadable: {card} has no ## Dependencies section")
    allow = {_dependency_key(entry, repo) for entry in allowed}
    dependencies, refused = [], []
    for key in dict.fromkeys(_dependency_key(line, repo) for line in lines):
        if (reference := _ISSUE_REF.fullmatch(key)) is None:
            state = "unparseable"
        elif reference.group(1) is None:
            state = "unreadable (no GitHub repository)"
        else:
            try:
                endpoint = f"repos/{_active_issue_slug(reference.group(1))}/issues/{reference.group(2)}"
                issue = json_depth.loads(git._gh("api", endpoint), max_depth=512)
                state = str(issue["state"])
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                state = f"unreadable ({type(exc).__name__})"
        dependencies.append({"ref": key, "state": state})
        if state != "closed" and key not in allow:
            refused.append(f"{key} ({state})")
    if refused:
        raise ValueError(f"task_card_dependency_refused: {card} depends on {', '.join(refused)}; "
                         "dispatch once they close, or name each with --allow-open-dependency")
    return {"card": card, "dependencies": dependencies,
            "allowed_open_dependencies": [d["ref"] for d in dependencies if d["state"] != "closed"]}


_GLOB = frozenset("*?[")


def _literal_norm(path: str) -> str | None:
    """A literal owned path as the ownership predicate compares it (no ``./`` or trailing ``/``); None if it owns nothing."""
    from lu_machinery.guardrails.delegate_ownership import ClaimKind, normalize_claim

    claim = normalize_claim(path)
    return claim.norm if claim.kind is not ClaimKind.UNKNOWN else None


def _paths_overlap(a: str, b: str) -> bool:
    """Equal, or one is a directory prefix of the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def owned_path_overlap(owned_paths, task_id: str, repo_key: str) -> tuple[list[str], list[str]]:
    """Live write tasks of repository ``repo_key`` sharing a literal owned path with ``owned_paths`` (#583).

    Two owned paths overlap when they are equal or one is a directory prefix of the other. A path holding a glob
    character (``*``, ``?``, ``[``), on either side, is not compared: it is returned as ``task_id: path`` in the
    second list and never counts as an overlap (the ownership hook refuses such write claims).
    """
    from lu_machinery.dispatcher import ownership

    not_checked: list[str] = []

    def literal_paths(task: str, paths) -> list[str]:
        literal = []
        for path in paths:
            if not isinstance(path, str):
                continue
            if _GLOB.intersection(path):
                not_checked.append(f"{task}: {path}")
            elif (norm := _literal_norm(path)) is not None:
                literal.append(norm)
        return literal

    mine = literal_paths(task_id, owned_paths)
    found = []
    for record in store.list_tasks(active_only=True):
        if (record.get("status") not in store.ACTIVE or record.get("mode") == "read-only"
                or record.get("task_id") == task_id or record.get("repo") != repo_key):
            continue
        try:
            theirs = ownership.effective_scope(record)
        except ValueError:
            theirs = record.get("owned_paths") or []
        theirs = literal_paths(record["task_id"], theirs)
        if any(_paths_overlap(a, b) for a in mine for b in theirs):
            found.append(record["task_id"])
    return sorted(found), not_checked


def _infrastructure_failure_proofs(repository, number, head_sha, failing_rows, get_json) -> list[dict]:
    """The rerun gate's recorded evidence that every failing check row is CI infrastructure (#2408).

    Raises PublishBlocked when any failing row, run, job or record is unproven or unreadable.
    """
    from lu_machinery.opsec.prepublish import PublishBlocked
    from lu_machinery.publish.github import Request
    from lu_machinery.publish.recovery import require_infrastructure_failures
    from lu_machinery.review.record_cf_verdict import RecordError, _run_json

    def evidence_context() -> tuple[list, str]:
        try:
            pages = _run_json(Request("read-comments", repo=repository, number=number, paginate=True, slurp=True))
            identity = _run_json(Request("read-identity"))
        except (RecordError, OSError, subprocess.SubprocessError):
            raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: live evidence unavailable") from None
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: PR comments pagination incomplete")
        comments = [comment for page in pages for comment in page]
        login = identity.get("login") if isinstance(identity, dict) else None
        if not isinstance(login, str) or not login.strip():
            raise PublishBlocked("RECOVERY_LOOKUP_UNKNOWN: authenticated identity unavailable")
        return comments, login

    return require_infrastructure_failures(
        repository, number, head_sha, failing_rows, get_json=get_json, evidence_context=evidence_context,
    )


def check_review_required_checks(repository: str, number: int, head_sha: str, *, private: bool = False) -> list[dict]:
    """Refuse a PR review dispatch when the target head already has a failed required check (#1943).

    Pending checks and a head whose checks have not yet reported are allowed so review can
    start in parallel with CI. Unreadable, malformed, or head-mismatched check state fails closed.
    An incoherent success can admit review only when the rest of the rollup passes (#2251).
    A failed check admits review only when the rerun gate's recorded evidence proves it CI
    infrastructure at this exact head (#2408); the rerun itself still needs the exact-head APPROVE.
    Return the original head-bound rows, including review statuses excluded from the gate.
    """
    from lu_machinery.fleet_comms.review_publication import DEFAULT_STATUS_CONTEXT
    from lu_machinery.opsec.prepublish import PublishBlocked
    from lu_machinery.publish.merge_guard import bound_rollup_judgment
    from lu_machinery.review.record_cf_verdict import RecordError, _run_json

    try:
        bound = _run_json([
            "gh", "pr", "view", str(number), "--repo", repository,
            "--json", "headRefOid,statusCheckRollup",
        ])
    except (RecordError, OSError, subprocess.SubprocessError) as exc:
        raise RefusalError(
            RefusalReason.REVIEW_CI_UNAVAILABLE,
            f"REVIEW_REQUIRED_CHECK_UNVERIFIABLE: could not read checks for {repository}#{number}"
            + ("" if private else f": {exc}")
        ) from None

    snapshot: list[dict] = []
    if isinstance(bound, dict) and isinstance(bound.get("statusCheckRollup"), list):
        snapshot = bound["statusCheckRollup"]
        rows = [
            row for row in snapshot
            if not (
                isinstance(row, dict)
                and row.get("__typename") != "CheckRun"
                and isinstance(row.get("context"), str)
                and row["context"].strip() == DEFAULT_STATUS_CONTEXT
            )
        ]
        bound = {**bound, "statusCheckRollup": rows}

    def get_json(endpoint: str) -> object:
        try:
            return _run_json(["gh", "api", "--method", "GET", endpoint])
        except (RecordError, OSError, subprocess.SubprocessError):
            return None

    incoherent: set[str] = set()
    failing_rows: list[dict] = []
    judged = bound_rollup_judgment(
        bound, head_sha, repository, get_json, on_review_incoherence=incoherent.add,
        on_failing_row=failing_rows.append,
    )
    if judged is None:
        raise RefusalError(
            RefusalReason.REVIEW_CI_UNVERIFIABLE,
            f"REVIEW_REQUIRED_CHECK_UNVERIFIABLE: check state for {repository}#{number} "
            f"at {head_sha[:12]} is missing, malformed, or head moved"
        )
    failing, pending, _count = judged
    if failing:
        names = "private checks" if private else ", ".join(sorted(set(failing)))
        try:
            proofs = _infrastructure_failure_proofs(repository, number, head_sha, failing_rows, get_json)
        except PublishBlocked as exc:
            raise RefusalError(
                RefusalReason.REVIEW_CI_FAILED,
                f"REVIEW_REQUIRED_CHECK_FAILED: {repository}#{number} head {head_sha[:12]} "
                f"has failed required checks: {names}; not proven CI infrastructure ({'unverified' if private else exc}); "
                "fix the failure and push a new head before review"
            ) from None
        runs = ", ".join(str(proof["run_id"]) for proof in proofs)
        print(
            f"dispatcher: REVIEW_CHECK_INFRASTRUCTURE: {repository}#{number} head {head_sha[:12]} failed checks "
            f"{names} are recorded CI infrastructure (runs {runs}); admitting review only",
            file=sys.stderr,
        )
    if incoherent:
        names = "private checks" if private else ", ".join(repr(name) for name in sorted(incoherent))
        detail = (
            f"{repository}#{number} head {head_sha[:12]} has incoherent check rows "
            f"(IN_PROGRESS with SUCCESS and completedAt): {names}"
        )
        if pending:
            raise RefusalError(RefusalReason.REVIEW_CI_INCOHERENT, f"REVIEW_REQUIRED_CHECK_UNVERIFIABLE: {detail}; other checks still running")
        print(f"dispatcher: REVIEW_CHECK_INCOHERENT: {detail}; admitting review only", file=sys.stderr)
    return snapshot


_SPENT_BUDGET_ADVICE = ("continue the work in a fresh PR that supersedes this one, on the CTO's order, or ask the CTO "
                        "for one more round (record_cf_verdict extend-budget)")


def check_write_review_budget(args, repository: dict, head_sha: str) -> None:
    """Refuse a write task on a PR whose next head could get no review, before the task runs (#3171).

    Evidence it cannot read does not refuse: the review dispatched after the push still decides on it.
    """
    from lu_machinery.orchestration.integration_sweep import SweepError
    from lu_machinery.review.record_cf_verdict import (
        RecordError,
        ReviewBudgetExhausted,
        _open_pr_number,
        _review_github,
        budget_check,
    )

    try:
        github, number = repository["github"], args.pr
        if number is None:
            number = _open_pr_number(_review_github(github).active, args.branch)
        if number is not None:  # a new PR starts with its full budget
            # Local task records are pruned, so this always reads the PR's published verdicts too. The higher cap of
            # this profile applies only to a PR whose files prove learner content.
            budget_check(github, number, task_root=store.tasks_dir(), head=head_sha if args.branch else None,
                         review_profile="ukrainian", next_round=True)
    except ReviewBudgetExhausted as exc:
        raise RefusalError(RefusalReason.REVIEW_BUDGET_EXHAUSTED, f"write dispatch refused: {exc}; {_SPENT_BUDGET_ADVICE}") from None
    except (RecordError, SweepError, OSError, subprocess.SubprocessError) as exc:
        print(f"dispatcher: review budget of the publish branch not checked ({str(exc)[:200]})", file=sys.stderr)


def _check_red_team_outside_blocks(args, repository: dict, head_sha: str, repo: Path | None = None) -> None:
    """Block red-team launch on an active/settling outside review or recorded outside rejection.

    Checks the task ledger before reading PR comments so a normal settlement handoff
    (pending -> recorded after posting a rejection comment) cannot slip between the two reads.
    """
    from lu_machinery.orchestration.integration_sweep import SweepError
    from lu_machinery.review.record_cf_verdict import (
        GitHubAdapter,
        RecordError,
        _open_pr_number,
        _pr,
        require_no_outside_rejection,
        require_no_outside_review_in_flight,
    )

    try:
        require_no_outside_review_in_flight(store.tasks_dir(), repository["github"], head_sha)
        active, _ = git_credentials.active_slug(repository)
        pr_number = getattr(args, "pr", None)
        branch = getattr(args, "branch", None)
        if pr_number is None and branch:
            pr_number = _open_pr_number(active, branch)
            if pr_number is not None:
                pr_view = _pr(active, branch, pr_number)
                if pr_view.get("headRefName") != branch or pr_view.get("headRefOid") != head_sha:
                    raise RecordError("RED_TEAM_REFUSED: open PR head does not match reviewed head")
        if pr_number is not None:
            adapter = GitHubAdapter(repo if repo is not None else Path.cwd())
            require_no_outside_rejection(
                adapter.comments(active, pr_number), head_sha, login=adapter.identity(),
            )
    except (RecordError, SweepError) as exc:
        raise RefusalError(RefusalReason.REVIEW_OUTSIDE_REVIEW, str(exc)) from None


def check_review_budget(args, repository: dict, head_sha: str) -> None:
    """Refuse a review dispatch past its PR's review round budget, recorded verdicts or not (#12098)."""
    from lu_machinery.orchestration.integration_sweep import SweepError
    from lu_machinery.review.record_cf_verdict import (
        RecordError,
        ReviewBudgetExhausted,
        dispatch_budget_check,
    )

    try:
        dispatch_budget_check(
            repository["github"], number=args.pr, branch=args.branch, head=head_sha, task_root=store.tasks_dir(),
            review_profile=getattr(args, "review_profile", None), review_mode=getattr(args, "review_mode", None),
        )
    except ReviewBudgetExhausted as exc:
        raise RefusalError(RefusalReason.REVIEW_BUDGET_EXHAUSTED, f"review dispatch refused: {exc}; {_SPENT_BUDGET_ADVICE}") from None
    except (RecordError, SweepError, OSError, subprocess.SubprocessError) as exc:
        raise RefusalError(RefusalReason.REVIEW_BUDGET_UNAVAILABLE, f"review dispatch refused: {exc}") from None
    if (getattr(args, "review_mode", None) or "").strip().casefold() == "red_team":
        _check_red_team_outside_blocks(args, repository, head_sha)


def check_review_subjects(agent, model, seats, families, owned_paths, *, review=False, repository=None):
    from types import SimpleNamespace

    from lu_machinery.review.subject_seat import (
        classify_owned_path,
        prepare_subject_exclusion,
        subject_exclusion_reason,
    )

    if review:
        for path in owned_paths:
            if classify_owned_path(path, repository=repository).kind == "ambiguous":
                raise RefusalError(RefusalReason.REVIEW_SUBJECT_INVALID, f"ambiguous review subject path: {path}")
    exclusion = prepare_subject_exclusion(subject_seats=frozenset(seats), subject_families=frozenset(families),
                                          owned_paths=tuple(owned_paths), repository=repository)
    if exclusion.fail_closed_reason:
        raise RefusalError(RefusalReason.REVIEW_SUBJECT_INVALID, exclusion.fail_closed_reason)
    if not exclusion.seats and not exclusion.families:
        return exclusion
    models = {model}
    if agent == "cursor":
        from lu_machinery.review.model_catalog import (
            CURSOR_APPROVED_WIRE_PINS,
            cursor_pinned_models,
            substitution_default_model,
        )

        if model not in {*cursor_pinned_models(), *CURSOR_APPROVED_WIRE_PINS}:
            models.add(substitution_default_model("cursor"))
    model_families = _model_families()
    for effective_model in models:
        family = model_families.get(effective_model)
        if not family:
            raise RefusalError(RefusalReason.REVIEW_SUBJECT_INVALID, "subject exclusion requires a known effective reviewer model family")
        candidate = SimpleNamespace(name=agent, family=family, concrete_model=effective_model,
                                    route=agent, transport=agent)
        reason = subject_exclusion_reason(candidate, seats=exclusion.seats, families=exclusion.families,
                                          evidence=exclusion.evidence)
        if reason:
            raise RefusalError(RefusalReason.REVIEW_SUBJECT_EXCLUDED, reason)
    return exclusion


def check_review_required_capabilities(agent: str, model: str, capabilities: Iterable[str], *, options: dict[str, Any]) -> list[str]:
    """Validate required review capabilities and refuse any seat that does not advertise all of them."""
    cleaned = [item.strip() if isinstance(item, str) else "" for item in capabilities]
    if not all(cleaned):
        raise ValueError("--required-capability requires a non-empty capability name")
    normalized = sorted(set(cleaned))
    if not normalized:
        return []
    from lu_machinery.review.record_cf_verdict import _review_candidates

    required = frozenset(normalized)
    candidates = _review_candidates({**options, "agent": agent}, _normalize_native_claude_alias(agent, model))
    if not candidates or not any(required <= candidate.capabilities for candidate in candidates):
        missing = (
            min((sorted(required - candidate.capabilities) for candidate in candidates), key=len)
            if candidates else sorted(required)
        )
        raise RefusalError(
            RefusalReason.REVIEW_REVIEWER_INELIGIBLE,
            f"review admission: missing required capabilities: {missing}",
        )
    return normalized


def check_resources(paths) -> None:
    available = next(
        int(line.split()[1]) * 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemAvailable:")
    )
    if available < 8.5 * 1024**3:
        raise ValueError("insufficient memory: MemAvailable must be at least 8.5 GiB")
    for path in paths:
        path = Path(path)
        while not path.exists():
            path = path.parent
        usage = shutil.disk_usage(path)
        if usage.used / usage.total >= 0.9:
            raise ValueError("insufficient disk: usage must be below 90%")
