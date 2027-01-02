"""Behaviour of ``resolve_and_admit``: every resolution step runs before the Kimi gate.

A slot holder, compat name, registry successor or quota substitute that
resolves to a Kimi seat is refused with zero effects; non-Kimi resolutions
reach their sinks unchanged.
"""

from __future__ import annotations

import dataclasses

import pytest

from lu_machinery.agent_identity import STATIC_VALID_AGENTS
from lu_machinery.agent_runtime import retired_seat_admission as kimi_admission
from lu_machinery.agent_runtime import target_admission
from lu_machinery.agent_runtime.retired_seat_admission import ACP_MODE, BRIDGE_MODE, REVIEW_MODE, KimiAdmissionRefused
from lu_machinery.agent_runtime.target_admission import (
    AdmittedTarget,
    ReviewAdmissionRefused,
    SubstituteUnavailable,
    require_admitted,
    resolve_and_admit,
)
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration import slot_routing
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

CURRENT_SOL = current_sol()






_TOKEN = "Kimi models and seats are retired"
_KIMI_HOLDERS = ("kimi", "kimicc", "kimi-infra", "acpx-kimi-shadow")


def _fail(*_args, **_kwargs):
    raise AssertionError("an effect ran before the Kimi gate")


def _holder(agent: str | None):
    def resolve(slot: str, **_kwargs: object) -> slot_routing.SlotHolderResult:
        if agent is None:
            return slot_routing.SlotHolderResult(
                has_holder=False, slot=slot, queue_location=f"queue for '{slot}'", reason="no-live-holder"
            )
        return slot_routing.SlotHolderResult(has_holder=True, slot=slot, holder_agent=agent)

    return resolve


def test_an_explicit_kimi_slot_is_refused_before_the_slot_is_looked_up(monkeypatch):
    monkeypatch.setattr(slot_routing, "resolve_slot_holder", _fail)
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("kimi-infra",), mode=BRIDGE_MODE, slots=STATIC_VALID_AGENTS)


# --- every resolution step is inside the gate ----------------------------------------


def test_slots_resolve_to_the_live_holder_or_keep_the_identity_with_a_warning(monkeypatch):
    monkeypatch.setattr(slot_routing, "resolve_slot_holder", _holder("claude-infra"))
    (held,) = resolve_and_admit(("claude-folk",), mode=BRIDGE_MODE, slots=STATIC_VALID_AGENTS)
    assert (held.recipient, held.reason) == ("claude-infra", "slot:claude-folk")

    monkeypatch.setattr(slot_routing, "resolve_slot_holder", _holder(None))
    warnings: list[str] = []
    (unheld,) = resolve_and_admit(
        ("claude-folk",), mode=BRIDGE_MODE, slots=STATIC_VALID_AGENTS, warnings=warnings
    )
    assert (unheld.recipient, unheld.reason) == ("claude-folk", "explicit")
    assert warnings and "recipient claude slot has no live holder (no-live-holder)" in warnings[0]
    # #9739: the caller's slot string never reaches the log text.
    assert "claude-folk" not in warnings[0]

    (static,) = resolve_and_admit(("claude-infra",), mode=BRIDGE_MODE, slots=STATIC_VALID_AGENTS)
    assert static.recipient == "claude-infra"


def test_slot_log_label_comes_from_the_seat_list_and_taxonomy_area():
    # #9739: log text names a slot by its static seat prefix and taxonomy area.
    seats = STATIC_VALID_AGENTS
    assert target_admission._slot_label("grok-infra", seats, "infra") == "grok slot in area 'infra'"
    assert target_admission._slot_label("claude-infra-x", seats) == "claude-infra slot"  # longest prefix
    assert target_admission._slot_label("nobody-infra", seats) == "slot with an unregistered seat prefix"


def test_slot_resolver_failure_warning_omits_the_caller_slot_string(monkeypatch, capsys):
    def boom(_slot: str, **_kwargs: object) -> None:
        raise RuntimeError("resolver down")

    monkeypatch.setattr(slot_routing, "resolve_slot_holder", boom)
    warnings: list[str] = []
    (target,) = resolve_and_admit(
        ("claude-folk",), mode=BRIDGE_MODE, slots=STATIC_VALID_AGENTS, warnings=warnings
    )
    assert target.recipient == "claude-folk"
    expected = "slot resolver failed for the claude slot (RuntimeError: resolver down) — queued at its identity"
    assert warnings and expected in warnings[0]
    err = capsys.readouterr().err
    assert expected in err
    assert "claude-folk" not in err


def test_compat_names_resolve_to_their_participant_and_unknown_names_fail():
    (target,) = resolve_and_admit(("gemini",), mode=ACP_MODE, compat=True)
    assert (target.recipient, target.reason) == ("agy", "compat:gemini")
    with pytest.raises(ValueError, match="no enabled ACP route"):
        resolve_and_admit(("nobody",), mode=ACP_MODE, compat=True)
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("kimi",), mode=ACP_MODE, compat=True)


def test_a_quota_substitute_is_admitted_like_any_target(tmp_path):
    config = tmp_path / "fallbacks.yaml"
    config.write_text("dispatch_fallbacks:\n  codex: cursor\n  claude: kimi\n  grok: nobody\n", encoding="utf-8")

    (target,) = resolve_and_admit(
        ("codex",), mode=ACP_MODE, model=CURRENT_SOL, compat=True, substitute="rate_limited", fallbacks_path=config
    )
    assert (target.recipient, target.model, target.reason) == ("cursor", None, "substitute:codex:rate_limited")
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("claude",), mode=ACP_MODE, compat=True, substitute="rate_limited", fallbacks_path=config)
    with pytest.raises(SubstituteUnavailable, match="not an enabled ACP ask seat"):
        resolve_and_admit(("grok",), mode=ACP_MODE, compat=True, substitute="rate_limited", fallbacks_path=config)
    with pytest.raises(SubstituteUnavailable, match="has no substitute"):
        resolve_and_admit(("agy",), mode=ACP_MODE, compat=True, substitute="rate_limited", fallbacks_path=config)


def test_a_registry_lookup_runs_inside_the_gate():
    (target,) = resolve_and_admit(("old-seat",), mode=ACP_MODE, resolver=lambda name: "claude")
    assert (target.recipient, target.reason) == ("claude", "registry:old-seat")
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("old-seat",), mode=ACP_MODE, resolver=lambda name: "kimicc")


def _recording_route(seat: str, model: str | None):
    calls: list[target_admission.RouteRequest] = []

    def route(request: target_admission.RouteRequest) -> tuple[str, str | None, str]:
        calls.append(request)
        return seat, model, "route:budget-guard"

    return route, calls


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("codex", "kimi-code/k3"),  # the reviewer's case: a substitute would replace the Kimi model
        ("codex", "k3"),  # a catalog alias of a Kimi model
        ("kimi", None),
        ("gemini", "kimi-code/k3"),  # a retired CLI name with a Kimi model
    ],
)
def test_the_original_request_is_gated_before_the_launch_route_runs(tmp_path, agent, model):
    """An explicitly Kimi request is refused before the route can probe or substitute it away."""
    route, calls = _recording_route("cursor", "grok-4.7")
    config = tmp_path / "fallbacks.yaml"
    config.write_text("dispatch_fallbacks:\n  codex: cursor\n", encoding="utf-8")
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit((agent,), model=model, mode="read-only", route=route, fallbacks_path=config)
    assert calls == []


def test_a_launch_route_onto_kimi_is_refused_after_it_resolves():
    route, calls = _recording_route("kimi", "kimi-code/k3")
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("codex",), model=CURRENT_SOL, mode="read-only", route=route)
    assert len(calls) == 1


def test_a_launch_route_gets_the_retired_successor_and_the_fallback_table(tmp_path):
    config = tmp_path / "fallbacks.yaml"
    config.write_text("dispatch_fallbacks:\n  codex: cursor\n", encoding="utf-8")
    route, calls = _recording_route("cursor", "grok-4.7")

    (target,) = resolve_and_admit(("gemini",), model="m", mode="read-only", route=route, fallbacks_path=config)
    assert (target.recipient, target.model, target.reason) == ("cursor", "grok-4.7", "route:budget-guard")
    assert calls == [target_admission.RouteRequest("gemini", "m", "agy", {"codex": "cursor"})]
    (target,) = resolve_and_admit(("claude",), mode="read-only", route=lambda request: (request.seat, None, "explicit"))
    assert (target.recipient, target.model, target.reason) == ("claude", None, "explicit")


def test_the_gate_runs_once_when_resolution_adds_no_name(monkeypatch, tmp_path):
    """An unchanged route must not repeat the mechanical model's owned-tree gate."""
    owned = tmp_path / "lu_machinery/lint/__init__.py"
    owned.parent.mkdir(parents=True)
    owned.write_text("# mechanical fixture\n", encoding="utf-8")
    reads: list[str] = []

    def trees():
        reads.append("read")
        return [kimi_admission.DirectoryTree(tmp_path)]

    (target,) = resolve_and_admit(
        ("claude",),
        model="claude-haiku-5-5",
        mode="workspace-write",
        task_family="routine_mechanical",
        task_role="implementation",
        paths=["lu_machinery/lint/__init__.py"],
        route=lambda request: (request.seat, request.model, "explicit"),
        trees=trees,
    )
    assert (target.recipient, target.model) == ("claude", "claude-haiku-5-5")
    assert reads == ["read"]


def test_attached_models_and_recipients_are_gated_and_an_explicit_model_wins():
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("claude",), mode=BRIDGE_MODE, attachments=('{"to_model": "kimi-code/k3"}',))
    with pytest.raises(KimiAdmissionRefused, match=_TOKEN):
        resolve_and_admit(("claude",), mode=BRIDGE_MODE, attachments=({"recipients": ["codex", "kimi"]},))
    (target,) = resolve_and_admit(
        ("claude",), mode=BRIDGE_MODE, model="claude-opus-5-6", attachments=('{"to_model": "kimi-code/k3"}',)
    )
    assert (target.recipient, target.model) == ("claude", "claude-opus-5-6")


def test_a_non_kimi_request_resolves_unchanged():
    targets = resolve_and_admit(("claude", "codex"), mode=BRIDGE_MODE, model="m")
    assert [(t.recipient, t.model, t.reason) for t in targets] == [
        ("claude", "m", "explicit"),
        ("codex", "m", "explicit"),
    ]
    assert resolve_and_admit((), mode=BRIDGE_MODE) == ()


@pytest.mark.parametrize("seat", ["agy", "gemini"])
@pytest.mark.parametrize("model", [None, "gemini-4-neon-high"])
@pytest.mark.parametrize("author", [None, CURRENT_SOL])
def test_explicit_review_risk_dispatch_refuses_before_target_reads(seat, model, author):
    """D1: omission refuses before target reads, alias resolution and route probes."""

    def unexpected(*_args, **_kwargs):
        pytest.fail("omitted risk reached target reads or route resolution")

    with pytest.raises(ReviewAdmissionRefused, match="explicit --review-risk") as refused:
        resolve_and_admit(
            (seat,),
            model=model,
            mode="read-only",
            review_dispatch=True,
            review_author_model=author,
            review_changed_paths=unexpected,
            review_facts=unexpected,
            review_alias_model_resolver=unexpected,
            route=unexpected,
            claude_account=HOST_ACCOUNT,
        )
    assert all(value in str(refused.value) for value in ("low", "medium", "high", "critical"))


@pytest.mark.parametrize("model", [None, "gemini-4-neon-high"])
@pytest.mark.parametrize("risk", [None, "", "invalid"])
@pytest.mark.parametrize("branch_facts", [False, True])
def test_explicit_review_risk_direct_agy_requires_valid_declaration(tmp_path, monkeypatch, model, risk, branch_facts):
    """D1: neither legacy inputs nor complete facts may infer AGY's risk."""
    from lu_machinery.review.record_cf_verdict import collect_branch_review_facts
    from tests.agent_runtime.test_authoring_review_feasibility import REPOSITORY, SOL, mini_repo

    facts = None
    if branch_facts:
        repo = mini_repo(tmp_path, monkeypatch)
        repo.commit(SOL, message="review author")
        facts = collect_branch_review_facts(
            repository=REPOSITORY,
            repo_root=repo.root,
            base_tip_sha=repo.sha("origin/main"),
            head_sha=repo.sha("feature"),
            task_root=tmp_path / "tasks",
        )
        assert facts.author_families == frozenset({"openai"})
    with pytest.raises(ReviewAdmissionRefused, match="explicit --review-risk") as refused:
        target_admission._resolve_review_target(
            "agy",
            model,
            author_model=None,
            risk=risk,
            profile="code",
            attempt=False,
            snapshot=None,
            budget_seat="agy",
            facts=facts,
            claude_account=HOST_ACCOUNT,
        )
    assert all(value in str(refused.value) for value in ("low", "medium", "high", "critical"))


@pytest.mark.parametrize("stage", ["selection", "budget", "route", "registry"])
def test_explicit_review_risk_selected_agy_cannot_bypass_declaration(monkeypatch, stage):
    """D2: check risk even if an upstream selection unexpectedly returns AGY."""
    selected = ("agy", "gemini-4-neon-high")
    calls = []
    if stage in {"selection", "budget"}:

        def select(seat, model, **kwargs):
            calls.append(kwargs["snapshot"])
            # Exercise review_select's safety boundary for both initial and
            # capacity/retained-candidate results, without depending on rankings.
            return selected if stage == "selection" or kwargs["snapshot"] is not None else (seat, model)

        monkeypatch.setattr(target_admission, "_resolve_review_target", select)

    def route(request):
        if stage == "budget":
            return (*request.review_select({"agents": {}}, request.seat), "budget")
        return (*selected, "route")

    with pytest.raises(ReviewAdmissionRefused, match="explicit --review-risk"):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            route=None if stage == "registry" else route,
            resolver=(lambda _seat: "agy") if stage == "registry" else None,
            claude_account=HOST_ACCOUNT,
        )
    if stage == "budget":
        assert calls == [None, {"agents": {}}]


@pytest.mark.usefixtures("neon_code_review_on")
@pytest.mark.parametrize("risk", ["low", "medium"])
@pytest.mark.parametrize("path_kind", ["changed", "owned"])
def test_explicit_review_risk_security_floor_excludes_agy(risk, path_kind):
    """D5/D6: declared low risk raises security paths to critical; Neon is admitted while retired Sonnet is refused."""
    request = {
        "model": "gemini-4-neon-high",
        "mode": "read-only",
        "review_dispatch": True,
        "review_author_model": CURRENT_SOL,
        "review_risk": risk,
        "review_attempt": True,
        "claude_account": HOST_ACCOUNT,
    }
    scope_argument = f"review_{path_kind}_paths"
    (ordinary_target,) = resolve_and_admit(
        ("agy",), **request, **{scope_argument: ("ordinary.py",)},
    )
    assert (ordinary_target.recipient, ordinary_target.model) == ("agy", "gemini-4-neon-high")

    (security_target,) = resolve_and_admit(
        ("agy",), **request, **{scope_argument: ("scripts/delegate.py",)},
    )
    assert (security_target.recipient, security_target.model) == ("agy", "gemini-4-neon-high")

    with pytest.raises(ReviewAdmissionRefused, match="is retired in the model catalog"):
        resolve_and_admit(
            ("claude",),
            **{**request, "model": "claude-sonnet-5-5"},
            **{scope_argument: ("scripts/delegate.py",)},
        )


@pytest.mark.parametrize(
    "seat,model,entry,profile",
    [
        ("agy", "gemini-4-neon-high", "dispatch", "ukrainian"),
        ("agy", "gemini-4-neon-high", "mode", "ukrainian"),
        ("agy", "gemini-4-neon-high", "flag", "ukrainian"),
        ("codex", CURRENT_SOL, "dispatch", "code"),
        ("codex", CURRENT_SOL, "mode", "code"),
        ("codex", CURRENT_SOL, "flag", "code"),
        ("claude", "claude-opus-5-6", "dispatch", "code"),
        ("claude", "claude-opus-5-6", "mode", "code"),
        ("claude", "claude-opus-5-6", "flag", "code"),
        ("agy", "gemini-4-hydrogen-medium", "none", "code"),
    ],
)
def test_explicit_review_risk_other_work_remains_unaffected(seat, model, entry, profile):
    """D7: omission stays valid for Ukrainian, non-AGY and ordinary work."""
    (target,) = resolve_and_admit(
        (seat,),
        model=model,
        mode=REVIEW_MODE if entry == "mode" else "read-only",
        review=entry == "flag",
        review_dispatch=entry == "dispatch",
        review_profile=profile,
        claude_account=HOST_ACCOUNT,
    )
    assert (target.recipient, target.model) == (seat, model)


# --- only resolve_and_admit produces a target ----------------------------------------


def test_an_admitted_target_cannot_be_forged_or_rewritten():
    (target,) = resolve_and_admit(("claude",), mode=BRIDGE_MODE)
    with pytest.raises(TypeError, match="only by resolve_and_admit"):
        AdmittedTarget("kimi", None, "forged")
    with pytest.raises(TypeError, match="only by resolve_and_admit"):
        dataclasses.replace(target, recipient="kimi")
    with pytest.raises(dataclasses.FrozenInstanceError):
        target.recipient = "kimi"  # type: ignore[misc]


def test_sinks_refuse_raw_names():
    assert require_admitted(resolve_and_admit(("claude",), mode=BRIDGE_MODE)[0]).recipient == "claude"
    for raw in ("claude", "kimi", None):
        with pytest.raises(TypeError, match="AdmittedTarget"):
            require_admitted(raw)


def test_a_target_from_either_import_path_is_accepted_by_either_sink_check():
    import lu_machinery.agent_runtime.target_admission as bridge_path

    assert bridge_path is target_admission  # one installed package, one contract
    (target,) = bridge_path.resolve_and_admit(("claude",), mode=BRIDGE_MODE)
    assert target_admission.require_admitted(target) is target


def test_no_dispatch_fallback_row_maps_onto_a_kimi_seat_or_model():
    """Makes the documented probe-before-final-gate limitation unreachable by data.

    A launch route's budget probe runs before the final gate (see
    ``RouteRequest``), so a fallback onto Kimi would probe once before its
    refusal. No ``dispatch_fallbacks`` destination may therefore be a Kimi
    seat, reach one through its retired successor or ACP route pin, or be
    launched with a Kimi model (a mapped substitution model or its lane
    default).
    """

    from lu_machinery.common.fallback_substitutions import load_dispatch_fallbacks
    from lu_machinery.review.model_catalog import budget_substitution_table, substitution_default_model

    fallbacks = load_dispatch_fallbacks(machinery_path("config/agent_fallback_substitutions.yaml"))
    assert fallbacks, "dispatch_fallbacks did not load; this guard would pass vacuously"
    models = budget_substitution_table()
    onto_kimi = []
    for source, destination in fallbacks.items():
        launch_models = [*models.get(destination, {}).values(), substitution_default_model(destination)]
        if target_admission.stored_kimi_row(destination) or any(
            target_admission.stored_kimi_row(destination, model) for model in launch_models if model
        ):
            onto_kimi.append(f"{source} -> {destination}")
    assert onto_kimi == []


def test_the_fallback_guard_detects_a_kimi_destination():
    """The guard's predicate refuses a Kimi seat, a Kimi model on another seat, and a route pinned to Kimi."""
    assert target_admission.stored_kimi_row("kimi")
    assert target_admission.stored_kimi_row("kimicc")
    assert target_admission.stored_kimi_row("cursor", "kimi-code/k3")
    assert target_admission.stored_kimi_row("cursor", "k3")
    assert not target_admission.stored_kimi_row("cursor", "composer-2.5")


# --- #9739: runtime review admission excludes every branch author ---------------------------------


@pytest.mark.usefixtures("neon_code_review_on")
def test_review_admission_uses_complete_branch_authorship_like_the_recorder(tmp_path, monkeypatch):
    from dataclasses import replace

    from lu_machinery.agent_runtime.target_admission import ReviewAdmissionRefused
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.agent_runtime.test_authoring_review_feasibility import OPUS, REPOSITORY, SOL, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    repo.commit(OPUS, message="first author")
    repo.commit(SOL, message="latest author")
    facts = recorder.collect_branch_review_facts(
        repository=REPOSITORY,
        repo_root=repo.root,
        base_tip_sha=repo.sha("origin/main"),
        head_sha=repo.sha("feature"),
        task_root=tmp_path / "tasks",
    )
    trusted = {
        "mode": "read-only",
        "review_dispatch": True,
        "review_author_model": CURRENT_SOL,
        "review_risk": "medium",
    }

    # Complete mixed-family facts admit the eligible Google outsider for the whole head and refuse author families.
    (legacy,) = resolve_and_admit(("claude",), model="claude-opus-5-6", **trusted, claude_account=HOST_ACCOUNT)
    assert legacy.recipient == "claude"
    (outsider,) = resolve_and_admit(
        ("agy",), model="gemini-4-neon-high", review_facts=lambda: facts, **trusted, claude_account=HOST_ACCOUNT
    )
    assert outsider.recipient == "agy"
    with pytest.raises(ReviewAdmissionRefused):
        resolve_and_admit(
            ("claude",), model="claude-opus-5-6", review_facts=facts, **trusted, claude_account=HOST_ACCOUNT
        )

    # The recorder reaches the same verdicts on the same facts.
    recorder._require_qualified_reviewer(
        facts, task={"agent": "agy", "review_risk": "medium"}, model="gemini-4-neon-high", family="google"
    )
    with pytest.raises(recorder.RecordError, match="same family as author"):
        recorder._require_qualified_reviewer(
            facts, task={"agent": "claude", "review_risk": "medium"}, model="claude-opus-5-6", family="anthropic"
        )

    # When no eligible outsider exists (Google excluded), admission and recorder fall back to the pair.
    no_google = replace(facts, subject_families=frozenset({"google"}))
    (scoped,) = resolve_and_admit(
        ("claude",), model="claude-opus-5-6", review_facts=no_google, **trusted, claude_account=HOST_ACCOUNT
    )
    assert scoped.recipient == "claude"
    recorder._require_qualified_reviewer(
        no_google, task={"agent": "claude", "review_risk": "medium"}, model="claude-opus-5-6", family="anthropic"
    )

    repo.commit(f"{OPUS}\nX-Agent: {SOL}", message="shared commit")
    shared = recorder.collect_branch_review_facts(
        repository=REPOSITORY,
        repo_root=repo.root,
        base_tip_sha=repo.sha("origin/main"),
        head_sha=repo.sha("feature"),
        task_root=tmp_path / "tasks",
    )
    (outside,) = resolve_and_admit(
        ("agy",), model="gemini-4-neon-high", review_facts=shared, **trusted, claude_account=HOST_ACCOUNT
    )
    assert outside.recipient == "agy"
    with pytest.raises(ReviewAdmissionRefused, match="cannot partition"):
        resolve_and_admit(
            ("claude",), model="claude-opus-5-6", review_facts=shared, **trusted, claude_account=HOST_ACCOUNT
        )


@pytest.mark.parametrize(
    "repository,seats",
    [
        ("learn-ukrainian/learn-ukrainian.github.io", {"codex"}),
        ("learn-ukrainian/machinery", {"codex"}),
        ("someone/unknown-repo", {"codex"}),
        ("kube-dojo/kube-dojo.github.io", set()),
    ],
)
def test_branch_facts_judge_scripts_paths_as_the_reviewed_repository_files(tmp_path, monkeypatch, repository, seats):
    """Defect class: branch facts relocated a consumer's own scripts/ paths onto machinery seat boundaries.

    The facts, and the resolver inputs the recorder and admission build from them, carry the reviewed
    repository, so a consumer's forked adapter is its own file while the legacy layouts stay protected.
    """
    from lu_machinery.review import record_cf_verdict as recorder
    from lu_machinery.review.reviewer_resolver import resolve_reviewer
    from tests.agent_runtime.test_authoring_review_feasibility import OPUS, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    repo.commit(OPUS, path="scripts/agent_runtime/adapters/codex.py", message="forked adapter")
    facts = recorder.collect_branch_review_facts(
        repository=repository,
        repo_root=repo.root,
        base_tip_sha=repo.sha("origin/main"),
        head_sha=repo.sha("feature"),
        task_root=tmp_path / "tasks",
    )
    assert facts.subject_seats == seats
    inputs = facts.resolver_inputs(risk="medium", claude_account=HOST_ACCOUNT)
    assert inputs.repository == repository
    resolution = resolve_reviewer(inputs)
    excluded = {entry.name for entry in resolution.trace if "subject seat codex" in (entry.reason or "")}
    assert ("openai_frontier" in excluded) is bool(seats)


@pytest.mark.parametrize("mode", ["invalid", "red_team"])
def test_review_mode_requires_known_mode_and_complete_task_facts(mode):
    with pytest.raises(ReviewAdmissionRefused, match=r"unsupported review mode|requires branch author facts"):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_author_model=CURRENT_SOL,
            review_risk="critical",
            review_mode=mode,
            claude_account=HOST_ACCOUNT,
        )


def test_red_team_mode_alone_cannot_type_a_non_review_dispatch():
    with pytest.raises(ReviewAdmissionRefused, match="requires a review dispatch"):
        resolve_and_admit(("codex",), model=CURRENT_SOL, mode="read-only", review_mode="red_team")


@pytest.mark.parametrize(
    "reviewer_id", ["author-one", "AUTHOR-ONE", " author-one ", "codex/author-one", "CODEX-AUTHOR-ONE", "author one"]
)
@pytest.mark.parametrize("author_id", ["author-one", " AUTHOR-ONE ", "codex/author-one"])
def test_red_team_author_identity_refused_before_qualification(monkeypatch, reviewer_id, author_id):
    from lu_machinery.review import capacity
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.review.record_support import facts_for

    facts = dataclasses.replace(
        facts_for({"openai"}), commits=(recorder.CommitAttribution(None, "openai", "task-record", author_id),)
    )
    monkeypatch.setattr(capacity, "review_capacity_action", _fail)
    with pytest.raises(ReviewAdmissionRefused, match="SELF_REVIEW_DETECTED"):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_author_model=CURRENT_SOL,
            review_risk="critical",
            review_mode="red_team",
            review_task_id=reviewer_id,
            review_facts=facts,
            claude_account=HOST_ACCOUNT,
        )


def test_red_team_different_same_family_model_keeps_qualification_floor(monkeypatch):
    from lu_machinery.review import capacity
    from tests.review.record_support import facts_for

    reached = []

    def qualified_capacity(*args):
        reached.append(args)
        raise ReviewAdmissionRefused("qualification reached")

    monkeypatch.setattr(capacity, "review_capacity_action", qualified_capacity)
    with pytest.raises(ReviewAdmissionRefused, match="holds no review, critique or approval role"):
        resolve_and_admit(
            ("codex",),
            model="gpt-6-luna",
            mode="read-only",
            review_dispatch=True,
            review_author_model=CURRENT_SOL,
            review_risk="critical",
            review_mode="red_team",
            review_task_id="other-task",
            review_facts=facts_for({"openai"}),
            claude_account=HOST_ACCOUNT,
        )
    assert reached == []


@pytest.mark.parametrize(
    "seat,reviewer_id,author_id",
    [
        ("cursor", "claude-impl-x", "impl-x"),
        ("claude", "codex/author-one", "codex/author-one"),
        ("cursor", " CLAUDE-IMPL-X ", "impl-x"),
    ],
)
def test_red_team_cross_seat_author_identity_refused(monkeypatch, seat, reviewer_id, author_id):
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.review.record_support import facts_for

    facts = dataclasses.replace(
        facts_for({"openai"}), commits=(recorder.CommitAttribution(None, "openai", "task-record", author_id),)
    )
    with pytest.raises(ReviewAdmissionRefused, match="SELF_REVIEW_DETECTED"):
        resolve_and_admit(
            (seat,),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_mode="red_team",
            review_task_id=reviewer_id,
            review_facts=facts,
            claude_account=HOST_ACCOUNT,
        )


@pytest.mark.parametrize("scope", [{"language_lane": True}, {"research_track": "l2-uk-en"}])
def test_red_team_language_lane_refused(scope):
    from tests.review.record_support import facts_for

    with pytest.raises(ReviewAdmissionRefused, match="RED_TEAM_REFUSED: Ukrainian-language reviews stay cross-family"):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_profile="code",
            review_mode="red_team",
            review_task_id="other-task",
            review_facts=facts_for({"openai"}),
            review_author_model=CURRENT_SOL,
            review_risk="critical",
            **scope,
            claude_account=HOST_ACCOUNT,
        )


@pytest.mark.parametrize("archived", [False, True])
def test_red_team_author_record_own_id_refused(tmp_path, monkeypatch, archived):
    import json

    from lu_machinery.review import record_cf_verdict as recorder
    from tests.agent_runtime.test_authoring_review_feasibility import REPOSITORY, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    records = tasks / "archive" if archived else tasks
    records.mkdir(parents=True)
    (records / "author-one.json").write_text(
        json.dumps(
            {
                "repository": REPOSITORY,
                "agent": "codex",
                "model": CURRENT_SOL,
                "task_id": " CODEX/Original Author! ",
            }
        )
    )
    repo.commit("codex/author-one")
    repo.publish()
    facts = recorder.collect_branch_review_facts(
        repository=REPOSITORY,
        repo_root=repo.root,
        base_tip_sha=repo.sha("origin/main"),
        head_sha=repo.sha("feature"),
        task_root=tasks,
    )
    with pytest.raises(ReviewAdmissionRefused, match="SELF_REVIEW_DETECTED"):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_author_model=CURRENT_SOL,
            review_risk="critical",
            review_mode="red_team",
            review_task_id="original-author",
            review_facts=facts,
            claude_account=HOST_ACCOUNT,
        )


@pytest.mark.parametrize(
    "seat,model", [("codex", CURRENT_SOL), ("cursor", CURRENT_SOL), ("claude", f"{CURRENT_SOL}[1m]")]
)
def test_red_team_same_model_any_harness_refused(seat, model):
    from tests.review.record_support import facts_for

    with pytest.raises(ReviewAdmissionRefused, match="RED_TEAM_REFUSED: reviewer model equals a branch author model"):
        resolve_and_admit(
            (seat,),
            model=model,
            mode="read-only",
            review_dispatch=True,
            review_mode="red_team",
            review_task_id="other-task",
            review_author_model=f"codex:{CURRENT_SOL}-high",
            review_facts=facts_for({"openai"}),
            claude_account=HOST_ACCOUNT,
        )


def test_red_team_no_validated_author_refused_without_comparison_model():
    from lu_machinery.review.record_cf_verdict import CommitAttribution
    from tests.review.record_support import facts_for

    facts = dataclasses.replace(facts_for({"openai"}), commits=(CommitAttribution(None, "openai", "task-record"),))
    with pytest.raises(
        ReviewAdmissionRefused, match="RED_TEAM_REFUSED: no validated author model; supply --review-author-model"
    ):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_mode="red_team",
            review_task_id="other-task",
            review_facts=facts,
            claude_account=HOST_ACCOUNT,
        )


@pytest.mark.parametrize("explicit", [None, "gpt-6-luna", "claude-opus-5-6", "unlisted-model"])
def test_red_team_admission_known_author_with_unknown_history(monkeypatch, explicit):
    from lu_machinery.review.record_cf_verdict import CommitAttribution
    from tests.review.record_support import SHA, facts_for

    facts = dataclasses.replace(
        facts_for({"unknown", "openai"}),
        commits=(
            CommitAttribution(None, "unknown", "unresolved-author"),
            CommitAttribution(SHA, "openai", "task-record", task_id="current-author", author_models=("gpt-6-luna",)),
        ),
    )
    options = dict(
        model=CURRENT_SOL,
        mode="read-only",
        review_dispatch=True,
        review_mode="red_team",
        review_task_id="other-task",
        review_facts=facts,
        review_author_model=explicit,
        review_initial_snapshot=lambda: {
            "claude": "unhealthy",
            "grok": "unhealthy",
            "cursor": "unhealthy",
            "agy": "unhealthy",
            "agy:gemini:b": "unhealthy",
            "muse": "unhealthy",
        },
    )
    if explicit in {"claude-opus-5-6", "unlisted-model"}:
        reason = "conflicting author identity" if explicit == "claude-opus-5-6" else "is not a catalog model"
        with pytest.raises(ReviewAdmissionRefused, match=reason):
            resolve_and_admit(("codex",), **options, claude_account=HOST_ACCOUNT)
    else:
        (target,) = resolve_and_admit(("codex",), **options, claude_account=HOST_ACCOUNT)
        assert target.recipient == "codex" and target.model == CURRENT_SOL


def test_red_team_malformed_routing_diagnostics_is_typed_refusal():
    from tests.review.record_support import facts_for

    with pytest.raises(ReviewAdmissionRefused, match="RED_TEAM_REFUSED: routing state unavailable"):
        resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_profile="code",
            review_mode="red_team",
            review_task_id="other-review",
            review_facts=facts_for({"openai"}),
            review_initial_snapshot={"diagnostics": {}},
            claude_account=HOST_ACCOUNT,
        )


_KUBEDOJO_LESSON_PATHS = (
    "src/content/docs/prerequisites/git-deep-dive/module-2-advanced-merging.md",
    "docs/citation-seeds/prerequisites-git-deep-dive-module-2-advanced-merging.json",
    "docs/content-upgrade/page-reviews.json",
    "scripts/labs/proofs/gdd-2-advanced-merging.json",
)


_KUBEDOJO_EXAM_BASELINE = "scripts/quality/exam-version-literal-baseline.yaml"


def _kubedojo_facts(*, repository="kube-dojo/kube-dojo.github.io", changed_paths=_KUBEDOJO_LESSON_PATHS,
                    task_id="kd-writer-1", model="gemini-4-neon-high", family="google",
                    exam_version_baseline_deletion_only=False):
    from lu_machinery.review.record_cf_verdict import CommitAttribution
    from tests.review.record_support import SHA, facts_for

    return dataclasses.replace(
        facts_for({family}, changed_paths=changed_paths),
        repository=repository,
        exam_version_baseline_deletion_only=exam_version_baseline_deletion_only,
        commits=(
            CommitAttribution(
                SHA,
                family,
                "task-record" if task_id else "trailer-model",
                task_id=task_id,
                author_models=(model,),
            ),
        ),
    )


def test_red_team_same_model_kubedojo_lesson_admitted_for_different_worker():
    """Defect class (#4300, AC-01): target admission refusing another worker of the same model on a
    complete KubeDojo lesson page, or refusing it because outside-family reviewers are healthy."""
    (target,) = resolve_and_admit(
        ("agy",),
        model="gemini-4-neon-high",
        mode="read-only",
        review_dispatch=True,
        review_profile="code",
        review_risk="medium",
        review_mode="red_team",
        review_task_id="kd-reviewer-2",
        review_author_model="gemini-4-neon-high",
        review_facts=_kubedojo_facts(),
        review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
        claude_account=HOST_ACCOUNT,
    )
    assert (target.recipient, target.model) == ("agy", "gemini-4-neon-high")


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"review_task_id": "kd-writer-1"}, "SELF_REVIEW_DETECTED"),
        ({"review_facts": _kubedojo_facts(task_id=None)}, "AUTHOR_IDENTITY_UNRESOLVED"),
        (
            {"review_facts": _kubedojo_facts(changed_paths=()), "review_owned_paths": _KUBEDOJO_LESSON_PATHS},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"review_facts": _kubedojo_facts(changed_paths=(*_KUBEDOJO_LESSON_PATHS, "scripts/labs/run.py"))},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"review_facts": _kubedojo_facts(changed_paths=("src/content/docs/uk/k8s/pods.md",))},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        ({"language_lane": True}, "RED_TEAM_REFUSED: Ukrainian-language reviews stay cross-family"),
        ({"research_track": "l2-uk-en"}, "RED_TEAM_REFUSED: Ukrainian-language reviews stay cross-family"),
        (
            {"review_facts": _kubedojo_facts(repository="agentic-machinery/machinery")},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
    ],
)
def test_red_team_same_model_kubedojo_lesson_admission_refusals(overrides, expected):
    """Defect class (#4300, AC-02/AC-03): target admission failing to block the writer task, missing
    author task identity, missing changed paths, code paths, Ukrainian content, or another repository."""
    kwargs = dict(
        model="gemini-4-neon-high",
        mode="read-only",
        review_dispatch=True,
        review_profile="code",
        review_risk="medium",
        review_mode="red_team",
        review_task_id="kd-reviewer-2",
        review_author_model="gemini-4-neon-high",
        review_facts=_kubedojo_facts(),
        review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
        claude_account=HOST_ACCOUNT,
    )
    kwargs.update(overrides)
    with pytest.raises(ReviewAdmissionRefused, match=expected):
        resolve_and_admit(("agy",), **kwargs)


def test_red_team_same_model_kubedojo_exam_version_baseline_admitted_only_with_proof_and_lesson_page():
    """Defect class (#4300 follow-up): target admission refusing same-model red-team on a KubeDojo
    lesson PR with verified deletion-only exam-version-literal-baseline.yaml and a changed actual
    lesson page, or blocking normal cross-company review when baseline proof is absent."""
    facts_ok = _kubedojo_facts(
        changed_paths=(*_KUBEDOJO_LESSON_PATHS, _KUBEDOJO_EXAM_BASELINE),
        exam_version_baseline_deletion_only=True,
    )
    (target,) = resolve_and_admit(
        ("agy",),
        model="gemini-4-neon-high",
        mode="read-only",
        review_dispatch=True,
        review_profile="code",
        review_risk="medium",
        review_mode="red_team",
        review_task_id="kd-reviewer-2",
        review_author_model="gemini-4-neon-high",
        review_facts=facts_ok,
        review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
        claude_account=HOST_ACCOUNT,
    )
    assert (target.recipient, target.model) == ("agy", "gemini-4-neon-high")

    # Normal cross-company reviewer remains admitted when deletion-only proof is missing.
    facts_no_proof = _kubedojo_facts(
        changed_paths=("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE),
        exam_version_baseline_deletion_only=False,
    )
    (cf_target,) = resolve_and_admit(
        ("claude",),
        model="claude-opus-5-6",
        mode="read-only",
        review_dispatch=True,
        review_profile="code",
        review_risk="medium",
        review_mode="cross_family",
        review_task_id="kd-reviewer-cf",
        review_author_model="gemini-4-neon-high",
        review_facts=facts_no_proof,
        review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
        claude_account=HOST_ACCOUNT,
    )
    assert (cf_target.recipient, cf_target.model) == ("claude", "claude-opus-5-6")


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        # Missing deletion-only proof fails closed.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE),
                    exam_version_baseline_deletion_only=False,
                )
            },
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        # Standalone baseline fails closed even with deletion-only proof.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=(_KUBEDOJO_EXAM_BASELINE,),
                    exam_version_baseline_deletion_only=True,
                )
            },
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        # Self-reported lesson page in review_owned_paths never qualifies a baseline-only PR.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=(_KUBEDOJO_EXAM_BASELINE,),
                    exam_version_baseline_deletion_only=True,
                ),
                "review_owned_paths": ("src/content/docs/k8s/pods.md",),
            },
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        # Baseline with only non-lesson companion record (no actual lesson page) fails closed.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=("docs/content-upgrade/page-reviews.json", _KUBEDOJO_EXAM_BASELINE),
                    exam_version_baseline_deletion_only=True,
                )
            },
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        # Adjacent scripts/quality/ path fails closed.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=("src/content/docs/k8s/pods.md", "scripts/quality/other.yaml"),
                    exam_version_baseline_deletion_only=True,
                )
            },
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        # Non-lesson companion in review_owned_paths fails closed.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE),
                    exam_version_baseline_deletion_only=True,
                ),
                "review_owned_paths": ("scripts/labs/run.py",),
            },
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        # Baseline in review_owned_paths only with a different same-family model keeps outside-family precedence.
        (
            {
                "review_facts": _kubedojo_facts(
                    changed_paths=("src/content/docs/k8s/pods.md",),
                    model="gemini-4-hydrogen-medium",
                    exam_version_baseline_deletion_only=True,
                ),
                "review_author_model": "gemini-4-hydrogen-medium",
                "review_owned_paths": (_KUBEDOJO_EXAM_BASELINE,),
            },
            "RED_TEAM_REFUSED: eligible outside-family reviewer takes precedence",
        ),
    ],
)
def test_red_team_same_model_kubedojo_exam_version_baseline_admission_refusals(overrides, expected):
    """Defect class (#4300 follow-up): target admission leaking same-model or non-precedence red-team
    review on missing diff proof, baseline alone, self-reported owned_paths, adjacent paths, or
    non-lesson companions."""
    kwargs = dict(
        model="gemini-4-neon-high",
        mode="read-only",
        review_dispatch=True,
        review_profile="code",
        review_risk="medium",
        review_mode="red_team",
        review_task_id="kd-reviewer-2",
        review_author_model="gemini-4-neon-high",
        review_facts=_kubedojo_facts(),
        review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
        claude_account=HOST_ACCOUNT,
    )
    kwargs.update(overrides)
    with pytest.raises(ReviewAdmissionRefused, match=expected):
        resolve_and_admit(("agy",), **kwargs)


def test_cross_family_target_admission_merges_review_owned_paths_for_c10093_on_baseline():
    """Defect class (#4300 follow-up, F1, #4322): target admission letting Sol bypass C-10093 on a
    Google-authored KubeDojo lesson or code PR, or letting a caller-declared Ukrainian owned_path
    switch off C-10093 on a Google-authored code diff."""
    for changed, owned in (
        (("src/content/docs/k8s/pods.md",), (_KUBEDOJO_EXAM_BASELINE,)),
        (("scripts/tool.py",), ("curriculum/x.md",)),
    ):
        # Attempting to pin Sol directly for a Google-authored PR is refused; without attempt pinning,
        # healthy Codex substitutes Sol to GPT-6.3 Astra (#4322).
        with pytest.raises(ReviewAdmissionRefused, match="REVIEW_ATTEMPT_IDENTITY_REFUSED"):
            resolve_and_admit(
                ("codex",),
                model=CURRENT_SOL,
                mode="read-only",
                review_dispatch=True,
                review_attempt=True,
                review_profile="code",
                review_risk="medium",
                review_mode="cross_family",
                review_task_id="kd-reviewer-sol",
                review_author_model="gemini-4-neon-high",
                review_facts=_kubedojo_facts(changed_paths=changed),
                review_owned_paths=owned,
                review_initial_snapshot={"agy": "healthy", "claude": "unhealthy", "codex": "healthy"},
                claude_account=HOST_ACCOUNT,
            )
        (substituted,) = resolve_and_admit(
            ("codex",),
            model=CURRENT_SOL,
            mode="read-only",
            review_dispatch=True,
            review_profile="code",
            review_risk="medium",
            review_mode="cross_family",
            review_task_id="kd-reviewer-sol",
            review_author_model="gemini-4-neon-high",
            review_facts=_kubedojo_facts(changed_paths=changed),
            review_owned_paths=owned,
            review_initial_snapshot={"agy": "healthy", "claude": "unhealthy", "codex": "healthy"},
            route=lambda req: (*req.review_select({"agy": "healthy", "claude": "unhealthy", "codex": "healthy"}, req.seat), "route"),
            claude_account=HOST_ACCOUNT,
        )
        assert (substituted.recipient, substituted.model) == ("codex", "gpt-6.3-astra")


def test_astra_medium_target_admission_enforces_effort_and_google_author():
    """Defect class (#4322 AC-01/AC-03): target admission allowing Astra at non-medium effort or for
    OpenAI/Anthropic authors, or refusing Astra @ medium for Google-authored code/lesson reviews."""
    (admitted,) = resolve_and_admit(
        ("codex",),
        model="gpt-6.3-astra",
        mode="read-only",
        review_dispatch=True,
        review_profile="code",
        review_risk="high",
        review_effort="medium",
        review_author_model="gemini-4-neon-high",
        review_facts=_kubedojo_facts(),
        review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
        claude_account=HOST_ACCOUNT,
    )
    assert (admitted.recipient, admitted.model) == ("codex", "gpt-6.3-astra")

    for bad_effort in ("low", "high", "xhigh", "max"):
        with pytest.raises(ReviewAdmissionRefused, match="requires effort 'medium'"):
            resolve_and_admit(
                ("codex",),
                model="gpt-6.3-astra",
                mode="read-only",
                review_dispatch=True,
                review_profile="code",
                review_risk="high",
                review_effort=bad_effort,
                review_author_model="gemini-4-neon-high",
                review_facts=_kubedojo_facts(),
                review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
                claude_account=HOST_ACCOUNT,
            )

    for author_family, author_model in (("openai", CURRENT_SOL), ("openai", "gpt-6.3-astra"), ("anthropic", "claude-opus-5-6")):
        with pytest.raises(ReviewAdmissionRefused, match="REVIEW_ATTEMPT_IDENTITY_REFUSED"):
            resolve_and_admit(
                ("codex",),
                model="gpt-6.3-astra",
                mode="read-only",
                review_dispatch=True,
                review_attempt=True,
                review_profile="code",
                review_risk="medium",
                review_effort="medium",
                review_author_model=author_model,
                review_facts=_kubedojo_facts(family=author_family, model=author_model),
                review_initial_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
                claude_account=HOST_ACCOUNT,
            )

    with pytest.raises(ReviewAdmissionRefused, match="ineligible for Ukrainian review"):
        resolve_and_admit(
            ("codex",),
            model="gpt-6.3-astra",
            mode="read-only",
            review_dispatch=True,
            review_profile="ukrainian",
            review_effort="medium",
            claude_account=HOST_ACCOUNT,
        )


pytestmark = pytest.mark.usefixtures("configured_roots")
