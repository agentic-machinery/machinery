"""Contracts for fleet routing and the Codex subagent default.

The fleet catalog's bounded workers are GPT-6 Luna at high. Codex's native
subagent default is Sol; explicit Luna profiles retain that scouting seat. Neither selection makes Luna a
formal reviewer. Large structural assertions stay in ``test_model_catalog.py``.
"""

from __future__ import annotations
from lu_machinery.common.repo_root import machinery_path

from lu_machinery.review.model_catalog import load_model_catalog
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import pytest
import yaml
from lu_machinery.fleet import credit_lane
from lu_machinery.review.reviewer_resolver import AMBIGUOUS_AUTHOR_FAMILY
from lu_machinery.review.reviewer_resolver import CONFLICTING_AUTHOR_FAMILY
from lu_machinery.review.reviewer_resolver import CURSOR_AUTO_UNION_FAMILY
from lu_machinery.review.reviewer_resolver import OPENAI_FRONTIER
from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES
from lu_machinery.review.reviewer_resolver import REVIEW_LADDERS
from lu_machinery.review.reviewer_resolver import UNKNOWN_AUTHOR_FAMILY
from lu_machinery.review.reviewer_resolver import ResolverInputs
from lu_machinery.review.reviewer_resolver import evaluate_candidate
from lu_machinery.review.reviewer_resolver import resolve_author_family
from lu_machinery.review.reviewer_resolver import resolve_family
from lu_machinery.review.reviewer_resolver import resolve_reviewer
from lu_machinery.review.subject_seat import candidate_matches_subject_seat
from lu_machinery.review.subject_seat import normalize_subject_family
from lu_machinery.review.subject_seat import normalize_subject_seat
from lu_machinery.review.subject_seat import prepare_subject_exclusion
from tests.claude_route_accounts import HOST_ACCOUNT as HOST_ACCOUNT
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.helpers import current_opus, current_sol

CURRENT_OPUS = current_opus()
CURRENT_SOL = current_sol()

def test_catalog_routes_bounded_codex_workers_to_luna_high() -> None:
    route = load_model_catalog()["execution_routing"]["sol_advised_bounded"]

    preferred = route["preferred_worker"]
    assert preferred["model_id"] == "gpt-6-luna"
    assert preferred["effort"] == "high"

    # Operator decision 2026-09-30 (#9275): Luna is never dispatched directly;
    # every bounded worker needs the advisor's complete envelope.
    assert "direct_worker" not in route
    assert "bounded_fallback_worker" not in route
    assert preferred["requires"] == ["complete_advisory_envelope", "objective_scope_ceiling"]

    fallback = route["autonomous_fallback"]
    assert fallback["model_id"] == CURRENT_SOL
    assert fallback["effort"] == "high"
    assert "missing_objective_scope_ceiling" in fallback["when"]


def test_luna_is_absent_from_formal_review_candidates_and_ladders() -> None:
    catalog = load_model_catalog()

    assert "gpt-5.6-luna" not in catalog["review_candidates"]
    assert "gpt-6-luna" not in catalog["review_candidates"]
    for ladder in catalog["review_ladders"].values():
        rung_candidates = {candidate for rung in ladder for candidate in rung}
        assert "gpt-5.6-luna" not in rung_candidates


def test_review_boundary_rejects_same_family_advisory_output() -> None:
    boundary = load_model_catalog()["execution_routing"]["sol_advised_bounded"]["review_boundary"]

    assert boundary["advisory_family"] == "openai"
    assert boundary["advisory_satisfies_cross_family_review"] is False
    assert boundary["independent_cross_family_review_required"] is True


PRACTICAL_ASTRA = replace(
    OPENAI_FRONTIER,
    name="synthetic-practical-astra",
    quality_tier="frontier_practical",
    model_roles=frozenset({"implementation", "investigation", "standard_review"}),
)
PRACTICAL_CLAUDE = replace(
    REVIEW_CANDIDATES[CURRENT_OPUS],
    name="synthetic-practical-claude",
    quality_tier="frontier_practical",
    model_roles=frozenset({"implementation", "agentic_coding", "standard_review"}),
)


GLM = replace(PRACTICAL_CLAUDE, name="glm-5.3", concrete_model="glm-5.3", family="zhipu", route="glm", transport="opencode")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("candidate,author", [(OPENAI_FRONTIER, "gpt-6-luna"), (PRACTICAL_CLAUDE, "claude-sonnet-5-5")])
def test_explicit_red_team_allows_same_family_without_changing_default(candidate, author):
    inputs = ResolverInputs(author_model=author, risk="medium", claude_account=HOST_ACCOUNT)
    assert candidate.family == resolve_author_family(author)
    assert candidate.concrete_model != author
    assert evaluate_candidate(candidate, inputs).status != "eligible"
    assert evaluate_candidate(candidate, inputs, review_mode="red_team").status == "eligible"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "candidate,author,reason",
    [
        (OPENAI_FRONTIER, CURRENT_SOL, "RED_TEAM_REFUSED: reviewer model equals a branch author model"),
        (
            PRACTICAL_CLAUDE,
            "cursor:auto",
            "RED_TEAM_REFUSED: --review-author-model is not a catalog model; the flag only adds a comparison model",
        ),
    ],
)
def test_red_team_refuses_same_model_or_unresolved_author(candidate, author, reason):
    result = evaluate_candidate(candidate, ResolverInputs(author_model=author, risk="medium", claude_account=HOST_ACCOUNT), review_mode="red_team")
    assert result.status == "excluded"
    assert result.reason == reason


@pytest.mark.usefixtures('configured_roots')
def test_red_team_does_not_bypass_subject_or_risk():
    inputs = ResolverInputs(author_model=CURRENT_SOL, subject_seats=frozenset({"codex"}), claude_account=HOST_ACCOUNT)
    assert evaluate_candidate(OPENAI_FRONTIER, inputs, review_mode="red_team").status == "excluded"
    inputs = ResolverInputs(author_model="claude-sonnet-5-5", risk="critical", claude_account=HOST_ACCOUNT)
    assert evaluate_candidate(PRACTICAL_CLAUDE, inputs, review_mode="red_team").status == "excluded"


@pytest.mark.usefixtures('configured_roots')
def test_unknown_candidate_cannot_self_certify_even_as_red_team():
    candidate = replace(OPENAI_FRONTIER, family="unknown", advisory_only_for_author_families=frozenset())
    inputs = ResolverInputs(author_model="", author_families=frozenset({"unknown"}), claude_account=HOST_ACCOUNT)
    assert evaluate_candidate(candidate, inputs, review_mode="red_team").status == "excluded"


DEEPSEEK_V4_PRO = replace(
    PRACTICAL_CLAUDE, name="deepseek-v4-pro", concrete_model="deepseek-v4-pro", family="deepseek", route="deepseek"
)


DEEPSEEK_V4_1_FLASH = replace(DEEPSEEK_V4_PRO, name="deepseek-v4.1-flash", concrete_model="deepseek-v4.1-flash")


@pytest.fixture
def practical_astra(monkeypatch):
    monkeypatch.setitem(REVIEW_CANDIDATES, PRACTICAL_ASTRA.name, PRACTICAL_ASTRA)
    monkeypatch.setitem(REVIEW_CANDIDATES, PRACTICAL_CLAUDE.name, PRACTICAL_CLAUDE)
    return PRACTICAL_ASTRA


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("entrypoint", ["evaluate", "pin", "custom_ladder"])
def test_missing_critical_review_role_is_excluded(monkeypatch, profile, entrypoint):
    candidate = replace(REVIEW_CANDIDATES["openai_frontier"], model_roles=frozenset({"strong_review"}))
    inputs = ResolverInputs(author_model=CURRENT_OPUS, review_profile=profile, risk="critical", claude_account=HOST_ACCOUNT)
    reason = f"missing required review role suitability: {profile}/critical catalog suitability"

    if entrypoint == "evaluate":
        result = evaluate_candidate(candidate, inputs)
    else:
        if entrypoint == "pin":
            monkeypatch.setitem(REVIEW_CANDIDATES, candidate.name, candidate)
            monkeypatch.setitem(
                REVIEW_LADDERS,
                "critical",
                tuple(
                    tuple(candidate if seat.name == candidate.name else seat for seat in rung)
                    for rung in REVIEW_LADDERS["critical"]
                ),
            )
            resolution = resolve_reviewer(
                replace(inputs, pinned_candidate=candidate.name, pressure_override_reason="critical role gate probe")
            )
        else:
            resolution = resolve_reviewer(inputs, ladder=((candidate,),))
        assert resolution.selected is None
        result = next(item for item in resolution.trace if item.name == candidate.name)

    assert result.status == "excluded"
    assert result.reason == reason


@pytest.mark.usefixtures('configured_roots')
def test_family_resolution_across_model_and_harness_aliases():
    cases = {
        "claude": "anthropic",
        "claude-tools": "anthropic",
        "claude-sonnet-5-5": "anthropic",
        "claude-opus-4-8": "anthropic",
        "claude-fable-5-1": "anthropic",
        "codex": "openai",
        "codex-tools": "openai",
        CURRENT_SOL: "openai",
        "gpt-5.6-sol": "openai",
        "gpt-5.6-terra": "openai",
        "gpt-5.6-luna": "openai",
        "gemini": "google",
        "gemini-tools": "google",
        "agy": "google",
        "gemma-4-31b-it": "google",
        "grok": "xai",
        "grok-build": "xai",
        "grok-4.6": "xai",
        "deepseek-v4.1-flash": "deepseek",
        "deepseek-v4-pro": "deepseek",
        "pool": "poolside",
        "glm-5.3": "zhipu",
        "qwen/qwen3.6-plus": "qwen",
        "kimi": "moonshot",
        "kimi-code/k3": "moonshot",
        "composer-2.5": "moonshot",
    }
    for seat, expected_family in cases.items():
        assert resolve_family(seat) == expected_family, seat


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "author,alias,family,independent",
    [
        (CURRENT_OPUS, f"{CURRENT_OPUS}-agy", "anthropic", CURRENT_SOL),
        (CURRENT_OPUS, f"agy:{CURRENT_OPUS}", "anthropic", CURRENT_SOL),
        (CURRENT_OPUS, f"antigravity:{CURRENT_OPUS}", "anthropic", CURRENT_SOL),
        (CURRENT_OPUS, f"AGY/{CURRENT_OPUS.upper()}[1m]", "anthropic", CURRENT_SOL),
        (CURRENT_SOL, f"agy:{CURRENT_SOL}", "openai", CURRENT_OPUS),
        (CURRENT_SOL, f"{CURRENT_SOL}-antigravity", "openai", CURRENT_OPUS),
        (CURRENT_SOL, "ANTIGRAVITY:GPT-6.1-SOL[1m]", "openai", CURRENT_OPUS),
        (CURRENT_SOL, f"{CURRENT_SOL}[agy]", "openai", CURRENT_OPUS),
    ],
)
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_agy_author_alias_keeps_every_same_family_seat_out_of_formal_review(
    author, alias, family, independent, risk, profile, monkeypatch
):
    import subprocess
    import urllib.request

    from lu_machinery.agent_runtime import model_pause

    provider_calls = []

    def refuse_provider(*args, **kwargs):
        provider_calls.append((args, kwargs))
        raise AssertionError("resolver attempted provider or network execution")

    # Freeze the external policy and usage seams; the real family, risk,
    # subject, endpoint and capacity gates still run for every catalog seat.
    monkeypatch.setattr(model_pause, "load_policy", lambda: {})
    monkeypatch.setattr(model_pause, "routing_budget_used_pct", lambda *_args, **_kwargs: 10.0)
    monkeypatch.setattr(urllib.request, "urlopen", refuse_provider)
    monkeypatch.setattr(subprocess, "run", refuse_provider)
    monkeypatch.setattr(subprocess, "Popen", refuse_provider)
    snapshot = {
        "diagnostics": {"stale": False},
        "agents": {
            candidate.route: {
                "status": "cool",
                "health": {"healthy": True},
                "codexbar": {
                    "weekly_used_pct": 10.0,
                    "weekly_remaining_pct": 90.0,
                    "weekly_pace_delta_pct": -20.0,
                    "freshness": "fresh",
                    "age_s": 30.0,
                    "stale": False,
                },
            }
            for candidate in REVIEW_CANDIDATES.values()
        },
    }
    inputs = ResolverInputs(
        author_model=author,
        risk=risk,
        review_profile=profile,
        routing_snapshot=snapshot,
        exact_head="a" * 40,
        claude_account=HOST_ACCOUNT,
    )
    decorated = replace(inputs, author_model=alias)
    baseline = resolve_reviewer(inputs)
    actual = resolve_reviewer(decorated)
    assert actual.fail_closed_reason is None
    assert actual.selected is not None
    assert actual.selected.family != family
    assert actual.selected == baseline.selected
    assert actual.trace == baseline.trace
    same_family_rows = [row for row in actual.trace if row.family == family]
    assert same_family_rows
    assert all(row.status in {"excluded", "advisory_only"} for row in same_family_rows)

    # The installed ladder may omit a seat at this risk. Evaluate ALL seats
    # as well, and compare their existing dispositions with the plain author.
    for candidate in REVIEW_CANDIDATES.values():
        expected = evaluate_candidate(candidate, inputs)
        observed = evaluate_candidate(candidate, decorated)
        assert observed == expected, candidate.name
        if candidate.family == family:
            assert observed.status in {"excluded", "advisory_only"}, candidate.name
    positive = next(candidate for candidate in REVIEW_CANDIDATES.values() if candidate.concrete_model == independent)
    positive_result = evaluate_candidate(positive, decorated)
    assert positive_result.status == "eligible"
    assert positive_result.capacity.remaining_pct == 90.0
    assert positive_result.capacity.freshness == "fresh"
    assert provider_calls == []


@pytest.mark.usefixtures('configured_roots')
def test_fleet_endpoint_eligibility_is_a_projection_of_model_catalog() -> None:
    catalog = yaml.safe_load((machinery_path("config/model_catalog.yaml")).read_text(encoding="utf-8"))
    fleet = yaml.safe_load((machinery_path("config/fleet_communications.yaml")).read_text(encoding="utf-8"))
    assert fleet["formal_review_eligibility_source"].endswith("#review_scheduler.endpoints")
    policy = catalog["review_scheduler"]["endpoints"]
    aliases = {"glm-local": "glm", "kimi": "kimicc"}
    for endpoint in fleet["endpoints"]:
        policy_name = aliases.get(endpoint["name"], endpoint["name"])
        if policy_name in policy:
            # Native worktree review does not authorize the source-blind ACP endpoint.
            expected = (
                policy[policy_name]["formal_review_eligible"] and policy[policy_name]["adapter_transport"] == "acp"
            )
            if policy_name == "cursor":
                # C-5307 restores Cursor formal review only for the dispatcher's exact grok-4.7-high pin;
                # machinery#390 left the Fleet ACP endpoint non-formal, so the projection stays false.
                expected = False
            assert endpoint["formal_review_eligible"] is expected
        else:
            assert endpoint["formal_review_eligible"] is False


@pytest.mark.usefixtures('configured_roots')
def test_family_resolution_unknown_and_bare_cursor_are_not_fabricated():
    assert resolve_family("") == "unknown"
    assert resolve_family("some-made-up-seat") == "unknown"
    assert resolve_family("cursor") == "cursor"
    assert resolve_family("cursor-tools") == "cursor"
    assert resolve_family("composer") == "unknown"


@pytest.mark.usefixtures('configured_roots')
def test_cursor_requires_concrete_model_identity():
    assert resolve_author_family("cursor") == AMBIGUOUS_AUTHOR_FAMILY
    assert resolve_author_family("cursor-tools") == AMBIGUOUS_AUTHOR_FAMILY
    assert resolve_author_family("cursor:gpt-5.6-sol") == "openai"
    assert resolve_author_family("cursor:claude-opus-4-8") == "anthropic"
    assert resolve_author_family("cursor:composer-2.5") == "moonshot"
    assert resolve_author_family("cursor:grok-4.6") == "xai"
    assert resolve_author_family("cursor", author_family="anthropic") == "anthropic"


@pytest.mark.usefixtures('configured_roots')
def test_cursor_auto_is_its_own_family():
    # Cursor Auto has its own family; unknown concrete identities remain unknown.
    assert resolve_author_family("cursor:auto") == CURSOR_AUTO_UNION_FAMILY
    assert resolve_author_family("cursor:unknown") == "unknown"
    assert resolve_author_family("cursor-auto") == CURSOR_AUTO_UNION_FAMILY
    assert resolve_author_family("cursor-tools:auto") == CURSOR_AUTO_UNION_FAMILY
    assert resolve_author_family("cursor-tools:unknown") == "unknown"
    assert resolve_author_family("Cursor:AUTO") == CURSOR_AUTO_UNION_FAMILY
    assert resolve_author_family("Cursor:UNKNOWN") == "unknown"


@pytest.mark.usefixtures('configured_roots')
def test_author_family_override_against_auto_attestation_is_a_conflict():
    # The harness attests the model was Auto; a caller-asserted single family
    # cannot be corroborated against Auto and is a fail-closed conflict.
    assert resolve_author_family("cursor:auto", author_family="openai") == CONFLICTING_AUTHOR_FAMILY
    assert resolve_author_family("cursor-auto", author_family="anthropic") == CONFLICTING_AUTHOR_FAMILY
    assert resolve_author_family("cursor:auto", author_family="xai") == CONFLICTING_AUTHOR_FAMILY
    resolution = resolve_reviewer(ResolverInputs(author_model="cursor:auto", author_family="openai", claude_account=HOST_ACCOUNT))
    assert resolution.selected is None
    assert resolution.quorum == ()
    assert resolution.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_auto_author_resolves_single_reviewer_outside_cursor():
    for token in ("cursor:auto", "cursor/default", "cursor-auto"):
        for risk in ("low", "medium", "high", "critical"):
            resolution = resolve_reviewer(ResolverInputs(author_model=token, risk=risk, claude_account=HOST_ACCOUNT))
            assert resolution.fail_closed_reason is None, (token, risk)
            assert resolution.selected is not None, (token, risk)
            assert resolution.selected.family != "cursor", (token, risk)
            assert resolution.quorum == (), (token, risk)


@pytest.mark.usefixtures('configured_roots')
def test_auto_author_excludes_cursor_transport_candidates():
    inputs = ResolverInputs(author_model="cursor:auto", risk="medium", claude_account=HOST_ACCOUNT)
    resolution = resolve_reviewer(inputs)
    for entry in resolution.trace:
        if entry.family == "cursor" or entry.transport == "cursor":
            assert entry.status == "excluded", (entry.name, entry.family, entry.status)


@pytest.mark.usefixtures('configured_roots')
def test_no_reviewer_runs_through_cursor_and_native_grok_never_reviews_xai_authors():
    """Defect class (#2133): a reviewer still runs through Cursor, or native Grok reviews Grok-written work."""
    assert not {name for name, cand in REVIEW_CANDIDATES.items() if "cursor" in {cand.transport, cand.route}}
    grok = REVIEW_CANDIDATES["grok-4.7-native"]
    for author in ("grok-4.6", "grok-4.7", "cursor:grok-4.7-high"):
        res = evaluate_candidate(grok, ResolverInputs(author_model=author, claude_account=HOST_ACCOUNT))
        assert res.status == "excluded" and "same family as author (xai)" in res.reason, author
    # A Moonshot author is another family: only the shared Cursor harness excluded Grok before.
    kimi = evaluate_candidate(grok, ResolverInputs(author_model="kimi-code/k3", claude_account=HOST_ACCOUNT))
    assert kimi.status == "eligible"


@pytest.mark.usefixtures('configured_roots')
def test_attested_cursor_author_resolves_to_model_family():
    assert resolve_author_family("cursor:grok-4.6") == "xai"
    assert resolve_author_family("cursor:composer-2.5") == "moonshot"
    res_grok = resolve_reviewer(ResolverInputs(author_model="cursor:grok-4.6", risk="medium", claude_account=HOST_ACCOUNT))
    assert res_grok.selected is not None
    assert res_grok.selected.family != "xai"
    res_comp = resolve_reviewer(ResolverInputs(author_model="cursor:composer-2.5", risk="medium", claude_account=HOST_ACCOUNT))
    assert res_comp.selected is not None
    assert res_comp.selected.family != "moonshot"


@pytest.mark.usefixtures('configured_roots')
def test_invalid_or_conflicting_author_identity_fails_closed():
    assert resolve_author_family("") == UNKNOWN_AUTHOR_FAMILY
    assert resolve_author_family("unknown-seat") == UNKNOWN_AUTHOR_FAMILY
    assert resolve_author_family("cursor:gpt-5.6-sol", author_family="anthropic") == CONFLICTING_AUTHOR_FAMILY
    for inputs in (
        ResolverInputs(author_model="cursor", claude_account=HOST_ACCOUNT),
        ResolverInputs(author_model="unknown-seat", claude_account=HOST_ACCOUNT),
        ResolverInputs(author_model="cursor:gpt-5.6-sol", author_family="anthropic", claude_account=HOST_ACCOUNT),
    ):
        resolution = resolve_reviewer(inputs)
        assert resolution.selected is None
        assert resolution.trace == ()
        assert resolution.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_critical_uses_authority_while_routine_uses_practical_defaults():
    # REVIEW-ROTATION-GROK-1127: Sol, Opus, Neon and pinned Cursor Grok form one
    # equal peer group at every risk; with tied zero counts, an OpenAI author picks
    # Opus first by catalog order at every risk.
    for risk in ("critical", "high", "medium", "low"):
        resolution = resolve_reviewer(ResolverInputs(author_model="codex", risk=risk, claude_account=HOST_ACCOUNT))
        assert resolution.selected.name == CURRENT_OPUS, risk


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "cursor:CLAUDE-SONNET-5-5-high", "claude-sonnet-5[1m]"])
def test_retired_sonnet_is_never_a_reviewer_by_ladder_pin_or_custom_seat(model, risk):
    """Defect class (#2643): a retired Claude model still reviews as a fallback, pin or caller-built seat."""
    inputs = ResolverInputs(author_model=CURRENT_SOL, risk=risk, claude_account=HOST_ACCOUNT)
    automatic = resolve_reviewer(inputs)
    assert automatic.selected is not None
    assert not [entry.name for entry in automatic.trace if "sonnet" in entry.concrete_model.casefold()]
    pinned = resolve_reviewer(replace(inputs, pinned_candidate=model, pressure_override_reason="test explicit pin"))
    assert pinned.selected is None and pinned.fail_closed_reason
    seat = replace(PRACTICAL_CLAUDE, concrete_model=model, model_roles=frozenset({"critical_review"}))
    custom = resolve_reviewer(inputs, ladder=((seat,),))
    assert custom.selected is None
    assert "is retired in the model catalog" in custom.trace[0].reason


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "model",
    ["claude-fable-5", "cursor:CLAUDE-FABLE-5-thinking-high", "grok-4.6", "grok-4.6-high", "grok-4.6[context=500k]"],
)
def test_retired_model_is_excluded_before_quality_even_on_custom_ladder(model):
    candidate = replace(OPENAI_FRONTIER, name="retired-test", concrete_model=model, family="anthropic")
    resolution = resolve_reviewer(
        ResolverInputs(author_model=CURRENT_SOL, risk="critical", formal_review=False, claude_account=HOST_ACCOUNT), ladder=((candidate,),)
    )
    assert resolution.selected is None
    assert resolution.trace[0].status == "excluded"
    assert "retired" in resolution.trace[0].reason
    assert resolution.trace[0].selection_score is None


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("author", [CURRENT_SOL, CURRENT_OPUS])
def test_critical_review_never_falls_back_to_fable(author):
    """#9583: Fable is no reviewer at any risk, even when every primary seat is unhealthy."""
    assert not any(candidate.concrete_model.startswith("claude-fable") for candidate in REVIEW_CANDIDATES.values())
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model=author,
            risk="critical",
            routing_snapshot={"claude": "unhealthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy", "codex": "unhealthy", "grok": "healthy"}, claude_account=HOST_ACCOUNT,
        )
    )
    assert resolution.selected is not None and resolution.selected.name == "grok-4.7-native"
    assert not any(entry.name.startswith("claude-fable") for entry in resolution.trace)
    all_down = resolve_reviewer(
        ResolverInputs(
            author_model=author,
            risk="critical",
            routing_snapshot={"claude": "unhealthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy", "codex": "unhealthy", "grok": "unhealthy"},
            claude_account=HOST_ACCOUNT,
        )
    )
    assert all_down.selected is None
    assert not any(entry.name.startswith("claude-fable") for entry in all_down.trace)
    pinned = resolve_reviewer(
        ResolverInputs(
            author_model=author,
            risk="critical",
            pinned_candidate="claude-fable-5-1",
            pressure_override_reason="test explicit Fable pin", claude_account=HOST_ACCOUNT,
        )
    )
    assert pinned.selected is None
    assert pinned.fail_closed_reason == "unknown explicit reviewer pin 'claude-fable-5-1'"


@pytest.mark.usefixtures('configured_roots')
def test_opus_keeps_native_claude_when_native_health_is_degraded():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="gpt-5.6-terra",
            risk="critical",
            routing_snapshot={"claude": "degraded", "cursor": "healthy"}, claude_account=HOST_ACCOUNT,
        )
    )

    assert resolution.selected.name == CURRENT_OPUS
    assert resolution.selected.transport == "native_claude"
    assert resolution.selected.health == "degraded"


@pytest.mark.usefixtures('configured_roots')
def test_medium_risk_omits_retired_pool():
    resolution = resolve_reviewer(ResolverInputs(author_model="codex", risk="medium", claude_account=HOST_ACCOUNT))
    assert resolution.selected.name == CURRENT_OPUS
    assert "pool" not in {entry.name for entry in resolution.trace}


@pytest.mark.usefixtures('configured_roots')
def test_policy_receipt_exposes_catalog_version_date_and_risk():
    resolution = resolve_reviewer(ResolverInputs(author_model="codex", risk="high", claude_account=HOST_ACCOUNT))
    assert resolution.policy_version == "deterministic-formal-routing.v2"
    assert resolution.catalog_reviewed_on == load_model_catalog()["reviewed_on"]
    assert resolution.resolved_risk == "high"


@pytest.mark.usefixtures('configured_roots')
def test_codexbar_unavailable_status_fail_open_does_not_ban_lane():
    """Probe failure (status=unavailable) is missing evidence, not a dead seat."""
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="gpt-5.6-luna",
            author_family="openai",
            risk="medium",
            routing_snapshot={
                "agents": {
                    "claude": {"status": "unavailable"},
                    "codex": {"status": "unavailable"},
                    "muse": {"status": "unhealthy"},
                }
            }, claude_account=HOST_ACCOUNT,
        )
    )
    assert resolution.selected is not None
    assert resolution.selected.name == CURRENT_OPUS
    assert resolution.selected.health in {None, "healthy"}


@pytest.mark.usefixtures('configured_roots')
def test_unhealthy_route_is_unavailable_and_falls_to_the_next_quality_tier():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="grok-4.7",
            risk="medium",
            routing_snapshot={"codex": "unhealthy", "cursor": "healthy", "muse": "unhealthy"}, claude_account=HOST_ACCOUNT,
        )
    )
    # REVIEW-ROTATION-GROK-1127: Codex unhealthy falls to Opus in the equal peer row.
    assert resolution.selected.name == CURRENT_OPUS
    terra = next(entry for entry in resolution.trace if entry.name == "openai_frontier")
    assert terra.status == "excluded"
    assert "unhealthy" in terra.reason


@pytest.mark.usefixtures('configured_roots')
def test_real_routing_budget_payload_is_normalized_without_crashing():
    snapshot = {
        "generated_at": "2026-07-17T00:00:00Z",
        "agents": {
            "gemini": {"status": "hot", "health": {"healthy": True}},
            "grok": {"status": "cool", "health": {"healthy": True}},
            "claude": {"status": "warm", "remaining_pct": 45, "health": {"healthy": True}},
            "muse": {"status": "unhealthy", "health": {"healthy": False}},
        },
    }
    resolution = resolve_reviewer(ResolverInputs(author_model="codex", risk="medium", routing_snapshot=snapshot, claude_account=HOST_ACCOUNT))
    assert resolution.selected.name == CURRENT_OPUS
    assert resolution.selected.health == "healthy"
    assert resolution.selected.capacity.freshness == credit_lane.UNKNOWN


@pytest.mark.usefixtures('configured_roots')
def test_gemini_code_review_refuses_forged_endpoint_in_ladder_and_pin(monkeypatch):
    injected = replace(
        PRACTICAL_CLAUDE,
        name="injected-gemini",
        concrete_model="gemini-4-neon",
        family="google",
        route="agy",
        transport="agy",
    )
    inputs = ResolverInputs(author_model="codex", risk="medium", claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(injected, inputs)
    assert result.status == "excluded"
    assert "endpoint identity" in result.reason
    resolution = resolve_reviewer(inputs, ladder=((injected,),))
    assert resolution.selected is None
    assert resolution.trace[0].status == "excluded"
    assert "endpoint identity" in resolution.trace[0].reason
    monkeypatch.setitem(REVIEW_CANDIDATES, injected.name, injected)
    pinned = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            pinned_candidate=injected.name,
            pressure_override_reason="explicit regression pin", claude_account=HOST_ACCOUNT,
        ),
        ladder=((injected,),),
    )
    assert pinned.selected is None
    assert "hard eligibility gate" in pinned.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_health_statuses_are_case_normalized_and_unsupported_values_fail_closed():
    unhealthy = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            routing_snapshot={"agy": "UNHEALTHY", "grok": "healthy", "muse": "unhealthy"}, claude_account=HOST_ACCOUNT,
        )
    )
    assert unhealthy.selected.name == CURRENT_OPUS

    invalid = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            routing_snapshot={"agy": "cooldown"}, claude_account=HOST_ACCOUNT,
        )
    )
    assert invalid.selected is None
    assert invalid.trace == ()
    assert "invalid routing snapshot" in invalid.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_pre_launch_is_healthy_and_unknown_is_fail_open():
    pre_launch = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            routing_snapshot={"agy": "pre_launch", "grok": "near_cap", "muse": "unhealthy"}, claude_account=HOST_ACCOUNT,
        )
    )
    assert pre_launch.selected.name == CURRENT_OPUS
    assert pre_launch.selected.health is None

    unknown = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            routing_snapshot={"agy": "unknown", "grok": "unknown"}, claude_account=HOST_ACCOUNT,
        )
    )
    missing = resolve_reviewer(ResolverInputs(author_model="codex", risk="medium", claude_account=HOST_ACCOUNT))
    assert unknown.selected.name == missing.selected.name == CURRENT_OPUS
    assert unknown.substitution_note is None


@pytest.mark.usefixtures('configured_roots')
def test_near_cap_receives_no_new_automatic_assignment_and_uses_eligible_fallback():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="grok-4.7",
            risk="medium",
            routing_snapshot={
                "agents": {"codex": {"status": "near_cap", "remaining_pct": 5}, "cursor": {"status": "healthy"}, "muse": {"status": "unhealthy"}},
                "diagnostics": {"stale": False},
            }, claude_account=HOST_ACCOUNT,
        )
    )
    assert resolution.selected is not None
    assert resolution.selected.name == "openai_frontier"
    terra = next(item for item in resolution.trace if item.name == "openai_frontier")
    assert terra.status == "selected"
    assert terra.capacity.near_cap


@pytest.mark.usefixtures('configured_roots')
def test_deepseek_is_absent_from_automatic_ladders_even_when_other_lanes_are_dark():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="low",
            routing_snapshot={
                "cursor": "unhealthy",
                "claude": "unhealthy",
                "grok": "unhealthy",
                "agy": "unhealthy",
                "agy:gemini:b": "unhealthy",
                "gemini": "unhealthy",
                "kimi": "unhealthy",
                "glm": "unhealthy",
                # Dark Pro by candidate name; leave route "deepseek" open for Flash.
                "deepseek-v4-pro": "unhealthy",
                "pool": "unhealthy",
                "muse": "unhealthy",
            },
            data_egress_policy="local_interactive", claude_account=HOST_ACCOUNT,
        )
    )
    assert resolution.selected is None
    assert all(item.family != "deepseek" for item in resolution.trace)


@pytest.mark.usefixtures('configured_roots')
def test_folk_content_excludes_both_deepseek_models():
    for candidate in (DEEPSEEK_V4_PRO, DEEPSEEK_V4_1_FLASH):
        result = evaluate_candidate(
            candidate,
            ResolverInputs(author_model="claude", domain="folk_content", formal_review=False, claude_account=HOST_ACCOUNT),
            author_family="anthropic",
        )
        assert result.status == "excluded"
        assert "DeepSeek is excluded" in result.reason
        assert "review-of-record needs measured evidence" in result.reason
        assert "dispatch" not in result.reason


@pytest.mark.usefixtures('configured_roots')
def test_glm_retirement_cannot_be_bypassed_by_egress_policy_or_pin():
    # Retirement applies to explicit pins and local-interactive egress alike.
    for policy in (None, "ci_automated"):
        result = evaluate_candidate(
            GLM,
            ResolverInputs(
                author_model="claude",
                data_egress_policy=policy,
                pinned_candidate=GLM.name,
                pressure_override_reason="fixture pin for egress gate",
                claude_account=HOST_ACCOUNT,
            ),
            author_family="anthropic",
        )
        assert result.status == "excluded"
    eligible = evaluate_candidate(
        GLM,
        ResolverInputs(
            author_model="claude",
            data_egress_policy="local_interactive",
            requested_role="security_review",
            pinned_candidate=GLM.name,
            pressure_override_reason="fixture pin for egress gate",
            claude_account=HOST_ACCOUNT,
        ),
        author_family="anthropic",
    )
    assert eligible.status == "excluded"
    assert "retired" in eligible.reason


@pytest.mark.usefixtures('configured_roots')
def test_required_capabilities_and_isolation_fail_closed():
    missing = evaluate_candidate(
        OPENAI_FRONTIER,
        ResolverInputs(
            author_model="claude",
            required_capabilities=frozenset({"vesum_mcp"}),
            formal_review=False,
            claude_account=HOST_ACCOUNT,
        ),
        author_family="anthropic",
    )
    assert missing.status == "excluded"
    assert "capabilities" in missing.reason

    isolation = evaluate_candidate(
        REVIEW_CANDIDATES["gemini-4-neon-high"],
        ResolverInputs(author_model="codex", isolation_required=True, formal_review=False, claude_account=HOST_ACCOUNT),
        author_family="openai",
    )
    assert isolation.status == "excluded"
    assert "isolation" in isolation.reason


@pytest.mark.usefixtures('configured_roots')
def test_review_profile_is_a_hard_eligibility_filter():
    result = evaluate_candidate(
        OPENAI_FRONTIER,
        ResolverInputs(author_model="claude", review_profile="content", formal_review=False, claude_account=HOST_ACCOUNT),
        author_family="anthropic",
    )
    assert result.status == "excluded"
    assert "profile exclusion" in result.reason


@pytest.mark.usefixtures('configured_roots')
def test_learner_content_profile_fails_before_reviewer_ladder_resolution():
    resolution = resolve_reviewer(ResolverInputs(author_model="claude", review_profile="content", claude_account=HOST_ACCOUNT))

    assert resolution.selected is None
    assert resolution.trace == ()
    assert resolution.advisory == ()
    assert "unsupported local-code-review profile" in resolution.fail_closed_reason
    assert "post-build-review" in resolution.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_same_tier_balancing_is_stable_and_yaml_order_independent(practical_astra):
    # REVIEW-ROTATION-GROK-1127: ties among equal recent review counts break by catalog order,
    # while fewest recent reviews takes precedence over catalog order.
    claude = PRACTICAL_CLAUDE
    inputs = ResolverInputs(
        author_model="grok-4.7", exact_head="a" * 40, requested_role="implementation", claude_account=HOST_ACCOUNT
    )
    forward = resolve_reviewer(inputs, ladder=((PRACTICAL_ASTRA, claude),))
    reverse = resolve_reviewer(inputs, ladder=((claude, PRACTICAL_ASTRA),))
    rotated = resolve_reviewer(
        inputs,
        ladder=((PRACTICAL_ASTRA, claude),),
        recent_review_counts={PRACTICAL_ASTRA.concrete_model: 1},
    )

    assert forward.selected is not None and forward.selected.name == PRACTICAL_ASTRA.name
    assert reverse.selected is not None and reverse.selected.name == claude.name
    assert rotated.selected is not None and rotated.selected.name == claude.name
    assert forward.selected.selection_score is not None


@pytest.mark.usefixtures('configured_roots')
def test_load_capacity_headroom_and_freshness_balance_only_within_best_tier(practical_astra):
    claude = PRACTICAL_CLAUDE
    ladder = ((PRACTICAL_ASTRA, claude),)
    inputs = ResolverInputs(author_model="grok-4.7", exact_head="b" * 40, requested_role="implementation", claude_account=HOST_ACCOUNT)
    capacity_weighted = {
        "agents": {
            "codex": {"scheduler": {"completed_input_bytes": 500, "active_reserved_input_bytes": 0}},
            "claude": {"scheduler": {"completed_input_bytes": 600, "active_reserved_input_bytes": 0}},
        }
    }
    weighted_terra = replace(PRACTICAL_ASTRA, capacity_weight=2.0)
    weighted = resolve_reviewer(inputs, ladder=((weighted_terra, claude),), runtime_state=capacity_weighted)
    assert weighted.selected.name == "synthetic-practical-astra"

    baseline = resolve_reviewer(inputs, ladder=ladder)
    headroom = {
        "agents": {
            "codex": {"scheduler": {"completed_input_bytes": 10, "quota_remaining_pct": 5}},
            "claude": {"scheduler": {"completed_input_bytes": 10, "quota_remaining_pct": 90}},
        }
    }
    selected = resolve_reviewer(inputs, ladder=ladder, runtime_state=headroom)
    assert selected.selected.name == baseline.selected.name

    stale_codex = {
        "agents": {
            "codex": {"scheduler": {"completed_input_bytes": 10, "quota_stale": True}},
            "claude": {"scheduler": {"completed_input_bytes": 10, "quota_stale": False}},
        }
    }
    assert resolve_reviewer(inputs, ladder=ladder, runtime_state=stale_codex).selected.name == baseline.selected.name

    # Quota freshness does not override the observed work counters.
    stale_low_load = {
        "agents": {
            "codex": {
                "scheduler": {
                    "completed_input_bytes": 0,
                    "quota_remaining_pct": 90,
                    "quota_stale": True,
                }
            },
            "claude": {
                "scheduler": {
                    "completed_input_bytes": 100,
                    "quota_remaining_pct": 90,
                    "quota_stale": False,
                }
            },
        }
    }
    assert resolve_reviewer(inputs, ladder=ladder, runtime_state=stale_low_load).selected.name == "synthetic-practical-astra"


@pytest.mark.usefixtures('configured_roots')
def test_kimi_never_receives_automatic_review_load():
    """Kimi seats admit web, UI and backend coding only: no Kimi candidate is ever evaluated or selected."""
    counts = {"openai_frontier": 0}
    assigned_bytes = {"codex:a": 0, "kimi": 0}

    for index in range(20):
        runtime_state = {
            "agents": {
                route: {
                    "status": "healthy",
                    "scheduler": {
                        "completed_input_bytes": assigned,
                        "active_reserved_input_bytes": 0,
                        "quota_remaining_pct": 80,
                    },
                }
                for route, assigned in assigned_bytes.items()
            }
        }
        resolution = resolve_reviewer(
            ResolverInputs(
                author_model="claude", risk="high", requested_role="standard_review", exact_head=f"{index:040x}", claude_account=HOST_ACCOUNT
            ),
            runtime_state=runtime_state,
        )
        selected = resolution.selected
        assert selected is not None
        assert selected.name == "openai_frontier"
        counts[selected.name] += 1
        assigned_bytes[selected.quota_bucket] += 1_000
        assert not [item for item in resolution.trace if item.quota_bucket == "kimi"]

    assert counts == {"openai_frontier": 20}
    assert assigned_bytes == {"codex:a": 20_000, "kimi": 0}


@pytest.mark.usefixtures('configured_roots')
def test_weaker_idle_or_cheaper_route_never_beats_the_best_suitable_quality_tier(practical_astra, monkeypatch):
    weaker = replace(PRACTICAL_CLAUDE, quality_tier="economical", model_roles=PRACTICAL_ASTRA.model_roles)
    monkeypatch.setitem(REVIEW_CANDIDATES, weaker.name, weaker)
    resolution = resolve_reviewer(
        ResolverInputs(author_model="grok-4.7", formal_review=False, exact_head="e" * 40, claude_account=HOST_ACCOUNT),
        ladder=((PRACTICAL_ASTRA,), (weaker,)),
        runtime_state={
            "agents": {
                "codex": {
                    "scheduler": {
                        "completed_input_bytes": 9_000_000,
                        "active_reserved_input_bytes": 1_000_000,
                        "quota_remaining_pct": 1,
                    }
                },
                "claude": {
                    "scheduler": {
                        "completed_input_bytes": 0,
                        "active_reserved_input_bytes": 0,
                        "quota_remaining_pct": 100,
                    }
                },
            }
        },
    )
    assert resolution.selected.name == "synthetic-practical-astra"
    assert resolution.selected.quality_tier == "frontier_practical"
    weaker_trace = next(item for item in resolution.trace if item.name == weaker.name)
    assert weaker_trace.status == "eligible"
    assert weaker_trace.suitability_rank == resolution.selected.suitability_rank
    assert weaker_trace.quality_tier == "economical"


@pytest.mark.usefixtures('configured_roots')
def test_circuit_and_shared_bucket_are_hard_exclusions_before_balancing(practical_astra):
    claude = PRACTICAL_CLAUDE
    ladder = ((PRACTICAL_ASTRA, claude),)
    inputs = ResolverInputs(author_model="grok-4.7", exact_head="c" * 40, claude_account=HOST_ACCOUNT)
    circuit = resolve_reviewer(
        inputs,
        ladder=ladder,
        runtime_state={"agents": {"codex": {"scheduler": {"circuit_open": True}}}},
    )
    assert circuit.selected.name == PRACTICAL_CLAUDE.name
    assert "circuit is open" in next(item.reason for item in circuit.trace if item.name == "synthetic-practical-astra")

    bucket = resolve_reviewer(inputs, ladder=ladder, excluded_quota_buckets=frozenset({"codex:a"}))
    assert bucket.selected.name == PRACTICAL_CLAUDE.name
    assert "already reserved" in next(item.reason for item in bucket.trace if item.name == "synthetic-practical-astra")

    full_credential = resolve_reviewer(
        inputs,
        ladder=ladder,
        runtime_state={"agents": {"codex": {"scheduler": {"capacity_exhausted": True}}}},
    )
    assert full_credential.selected.name == PRACTICAL_CLAUDE.name
    assert "no unreserved concurrency slot" in next(
        item.reason for item in full_credential.trace if item.name == "synthetic-practical-astra"
    )


@pytest.mark.usefixtures('configured_roots')
def test_dispatch_capacity_exclusions_do_not_change_normal_resolver_selection():
    snapshot = {
        "agents": {"claude": {"status": "near_cap", "remaining_pct": 5}, "codex": {"status": "cool"}, "agy": {"status": "unhealthy"}},
        "diagnostics": {"stale": False},
        "review_capacity_exclusions": {OPENAI_FRONTIER.name: "weekly deficit"},
    }
    inputs = ResolverInputs(author_model="grok-4.7", risk="critical", routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    assert resolve_reviewer(inputs).selected.name == OPENAI_FRONTIER.name
    exhausted = resolve_reviewer(inputs, excluded_quota_buckets=frozenset({"claude"}))
    assert exhausted.selected.name == OPENAI_FRONTIER.name
    assert exhausted.fail_closed_reason is None


@pytest.mark.usefixtures('configured_roots')
def test_explicit_pin_requires_reason_and_cannot_bypass_formal_transport_gate(practical_astra):
    claude = PRACTICAL_CLAUDE
    missing_reason = resolve_reviewer(
        ResolverInputs(author_model="gemini", pinned_candidate=claude.name, claude_account=HOST_ACCOUNT),
        ladder=((PRACTICAL_ASTRA, claude),),
    )
    assert missing_reason.selected is None
    assert "pressure_override_reason" in missing_reason.fail_closed_reason

    # An unsubscribed model is absent even when explicitly requested.
    unsafe = resolve_reviewer(
        ResolverInputs(
            author_model="gemini",
            pinned_candidate="composer-2.5",
            pressure_override_reason="native capacity incident",
            claude_account=HOST_ACCOUNT,
        ),
        ladder=((REVIEW_CANDIDATES["gemini-4-neon-high"],),),
    )
    assert unsafe.selected is None
    assert "unknown explicit reviewer pin" in unsafe.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_explicit_pin_may_override_ladder_preference_but_not_hard_gates():
    # At medium the ladder prefers Opus for an OpenAI author; the pin overrides that.
    pin = REVIEW_CANDIDATES[CURRENT_OPUS]
    selected = resolve_reviewer(
        ResolverInputs(
            author_model="gpt-5.6-terra",
            author_family="openai",
            risk="medium",
            pinned_candidate=pin.name,
            pressure_override_reason="operator requested Opus dissent", claude_account=HOST_ACCOUNT,
        )
    )
    assert selected.selected is not None
    assert selected.selected.name == CURRENT_OPUS
    assert "explicit pressure override" in selected.substitution_note

    same_family = resolve_reviewer(
        ResolverInputs(
            author_model="claude-sonnet-5-5",
            author_family="anthropic",
            risk="medium",
            pinned_candidate=pin.name,
            pressure_override_reason="operator requested Opus dissent", claude_account=HOST_ACCOUNT,
        )
    )
    assert same_family.selected is None
    assert "hard eligibility" in same_family.fail_closed_reason
    assert next(item for item in same_family.trace if item.name == pin.name).status == "excluded"


@pytest.mark.usefixtures('configured_roots')
def test_unknown_explicit_pin_fails_closed_before_candidate_walk():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="gpt-5.6-terra",
            pinned_candidate="not-a-catalog-candidate",
            pressure_override_reason="test", claude_account=HOST_ACCOUNT,
        )
    )
    assert resolution.selected is None
    assert resolution.trace == ()
    assert "unknown explicit reviewer pin" in resolution.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_kimi_k3_is_not_a_review_candidate_and_its_pin_fails_closed():
    """Formerly the explicit kimicc ACPX review participant; Kimi seats now admit web, UI and backend coding only."""
    assert "kimi-k3" not in REVIEW_CANDIDATES
    assert not [c for c in REVIEW_CANDIDATES.values() if c.family == "moonshot" and c.route in {"kimi", "kimicc"}]
    resolution = resolve_reviewer(
        ResolverInputs(author_model="codex", pinned_candidate="kimi-k3", pressure_override_reason="test pin", claude_account=HOST_ACCOUNT)
    )
    assert resolution.selected is None
    assert "unknown explicit reviewer pin" in resolution.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_glm_on_ladder_is_skipped_unless_explicitly_pinned():
    """Even if a caller still lists glm on a ladder, automatic resolve skips it."""
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="gpt-5.6-sol",
            author_family="openai",
            review_profile="infra",
            risk="medium",
            data_egress_policy="local_interactive",
            exact_head="f" * 40,
            claude_account=HOST_ACCOUNT,
        ),
        ladder=((GLM,), (REVIEW_CANDIDATES[CURRENT_OPUS],)),
    )

    assert resolution.selected is not None
    assert resolution.selected.name == CURRENT_OPUS
    glm_entry = next(entry for entry in resolution.trace if entry.name == "glm-5.3")
    assert glm_entry.status == "excluded"
    assert "retired" in glm_entry.reason


@pytest.mark.usefixtures('configured_roots')
def test_explicit_glm_pin_is_refused_after_subscription_retirement():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="gpt-5.6-sol",
            author_family="openai",
            review_profile="infra",
            risk="medium",
            data_egress_policy="local_interactive",
            exact_head="f" * 40,
            pinned_candidate="glm-5.3",
            pressure_override_reason="operator-requested glm-5.3 pin",
            claude_account=HOST_ACCOUNT,
        ),
    )
    assert resolution.selected is None
    assert "unknown explicit reviewer pin" in resolution.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_sealed_acpx_receipt_exposes_participant_and_credential_bucket_sharing():
    resolution = resolve_reviewer(ResolverInputs(author_model="claude", risk="high", exact_head="d" * 40, claude_account=HOST_ACCOUNT))
    selected = resolution.selected
    assert selected is not None
    assert selected.participant == "codex"
    assert selected.adapter_transport == "acp"
    assert selected.sealed_executable == "agent_runtime.runner:invoke_inter_agent"
    assert selected.quota_bucket == "codex:a"
    assert selected.credential_bucket == "codex:a"
    assert selected.quota_limit == selected.credential_limit == 1
    inputs = ResolverInputs(author_model="claude", risk="high", claude_account=HOST_ACCOUNT,
                            routing_snapshot={"diagnostics": {"stale": False},
                                "agents": {"codex": {"status": "healthy", "remaining_pct": 84, **_FRESH_PROBE}},
                                "codex_accounts": {"codex:b": {"status": "healthy", "remaining_pct": 83, **_FRESH_PROBE}}})
    b = resolve_reviewer(inputs).selected
    assert b is not None and b.name == "openai_frontier_b"
    assert b.quota_bucket == b.credential_bucket == "codex:b"
    assert "--codex-account b-sub" in b.invocation
    a = resolve_reviewer(inputs, excluded_quota_buckets=frozenset({"codex:b"})).selected
    assert a is not None and a.name == "openai_frontier"
    assert a.quota_bucket == a.credential_bucket == "codex:a"

    # Kimi seats admit web, UI and backend coding only: no review candidate binds a Kimi participant.
    assert not [c for c in REVIEW_CANDIDATES.values() if c.participant in {"kimi", "kimicc"}]


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    ("b_reading", "snapshot_stale", "excluded"),
    [
        pytest.param(
            {
                "remaining_pct": 0.0,
                "status_source": "weekly_pace",
                "codexbar": {"weekly_remaining_pct": 0.0, "secondary_remaining_pct": 0.0},
                "credit": {"state": credit_lane.CREDITS_EXHAUSTED},
            },
            False, True, id="monitor-exhausted",
        ),
        pytest.param({"remaining_pct": 0.0}, False, True, id="plan-exhausted"),
        *(
            pytest.param({"remaining_pct": 5.0, "codexbar": {window: 0.0}}, False, True, id=window)
            for window in ("weekly_remaining_pct", "primary_remaining_pct", "secondary_remaining_pct")
        ),
        pytest.param({"credit": {"state": credit_lane.CREDITS_EXHAUSTED}}, False, False, id="credits-only"),
        pytest.param(
            {"remaining_pct": 50.0, "credit_balance": 62500.0,
             "credit": {"state": credit_lane.CREDITS_EXHAUSTED}},
            False, False, id="credit-state-contradicts-observation",
        ),
        pytest.param(
            {"scheduler": {"quota_remaining_pct": 0.0, "quota_stale": False}},
            False, True, id="scheduler-exhausted",
        ),
        pytest.param(
            {"scheduler": {"quota_remaining_pct": 0.0, "quota_stale": True}},
            False, False, id="scheduler-stale",
        ),
        pytest.param({"remaining_pct": 5.0}, False, False, id="near-cap"),
        pytest.param({"remaining_pct": 0.0}, True, False, id="snapshot-stale"),
        pytest.param({"remaining_pct": 0.0}, None, False, id="snapshot-unknown"),
        pytest.param({"remaining_pct": 0.0, "freshness": "stale_last_good"}, False, False, id="probe-stale"),
        pytest.param({"remaining_pct": 0.0, "freshness": "unavailable"}, False, False, id="probe-unknown"),
        pytest.param({"remaining_pct": 0.0, "status_source": "ledger_burn"}, False, False, id="dollar-ledger"),
        pytest.param({"remaining_pct": False}, False, False, id="invalid-allowance"),
    ],
)
def test_codex_b_without_allowance_never_outranks_same_model_on_funded_account_a(
    b_reading, snapshot_stale, excluded,
):
    """Fresh exhausted allowance must exclude the account before any ranking or pin."""
    inputs = ResolverInputs(
        author_model=CURRENT_OPUS, risk="critical", claude_account=HOST_ACCOUNT,
        routing_snapshot={
            "diagnostics": {"stale": snapshot_stale},
            "agents": {"codex": {"status": "healthy", "remaining_pct": 84.0, **_FRESH_PROBE}},
            "codex_accounts": {"codex:b": {"status": "near_cap", **_FRESH_PROBE, **b_reading}},
        },
    )
    resolution = resolve_reviewer(inputs)
    b_row = next(item for item in resolution.trace if item.name == "openai_frontier_b")
    if excluded:
        assert b_row.status == "excluded"
        assert "exhausted" in b_row.reason
        assert resolution.selected is not None and resolution.selected.name == "openai_frontier"
        assert resolution.selected.concrete_model == b_row.concrete_model
        pinned = resolve_reviewer(replace(
            inputs, pinned_candidate="openai_frontier_b", pressure_override_reason="test pin",
        ))
        assert pinned.selected is None
    else:
        assert b_row.status in {"eligible", "selected"}
        if b_reading.get("remaining_pct") == 5.0:
            assert resolution.selected is not None and resolution.selected.name == "openai_frontier"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(("case", "pinned", "runs_on_b"), [
    ("b_more_room", True, True), ("b_less_room", False, False), ("b_stale", False, False),
    ("b_pool_closed", False, False), ("a_unknown", True, True), ("one_account", False, False),
    ("b_exhausted_a_unknown", True, False), ("b_unusable_here", True, False),
    ("b_rate_limited", True, False),
])
def test_agy_review_seat_runs_on_account_b_only_when_b_has_more_room(
    monkeypatch, request, tmp_path, case, pinned, runs_on_b,
):
    """Defect classes: an AGY review seat stays on account a while account b's fresh reading has more room (b's
    quota never carries reviews); it moves to b on a stale, closed, absent or smaller b reading; a b-bound seat is
    judged on account a's meter (cross-account attribution, #2451); or the resolver returns a b pin that b's own
    capacity gate, this host's dispatch admission or b's recent rate limits then refuse at dispatch, instead of
    judging the seat on account a."""
    import os
    from types import SimpleNamespace

    from lu_machinery.agent_runtime import agy_accounts, usage
    from lu_machinery.agent_runtime.errors import RateLimitedError
    from lu_machinery.dispatcher import headroom
    from lu_machinery.review import reviewer_resolver
    from lu_machinery.review.reviewer_scheduler import _route_record, bind_agy_review_account

    def host_env(label, environ):
        if case == "b_unusable_here" and label == "b":
            raise agy_accounts.AgyAccountRefused("agy_account_unbound")
        return dict(environ)

    monkeypatch.setattr(agy_accounts, "agy_account_env", host_env)
    now = 1_900_000_000.0
    usage._reset_rate_limit_cache_for_tests()
    request.addfinalizer(usage._reset_rate_limit_cache_for_tests)
    monkeypatch.delenv("LU_BYPASS_RATE_LIMIT", raising=False)
    monkeypatch.setattr(usage, "_usage_dir", lambda: tmp_path)
    monkeypatch.setattr(usage, "time", SimpleNamespace(time=lambda: now))
    a_row = {"status": "cool", "remaining_pct": 10.0, **_FRESH_PROBE}
    b_row = {"status": "cool", "remaining_pct": 90.0, "agy_account": "b", **_FRESH_PROBE}
    pools: dict = {}
    name = "gemini-4-neon-high"
    if case == "b_less_room":
        a_row["remaining_pct"], b_row["remaining_pct"] = 90.0, 10.0
    elif case == "b_stale":
        b_row["freshness"] = "stale"
    elif case == "b_pool_closed":
        pools = {"agy:gemini:b": {"conserve": True}}
    elif case in {"a_unknown", "b_exhausted_a_unknown"}:
        a_row = {"status": "cool"}
        if case == "b_exhausted_a_unknown":
            b_row["remaining_pct"] = 0.0
    elif case == "b_rate_limited":  # two recent b-tagged limits from earlier bound reviews; b's Monitor row stays fresh
        model = reviewer_resolver.candidate_dispatch_model(REVIEW_CANDIDATES[name])
        records = tmp_path / "usage_agy-dispatch_b.jsonl"
        records.write_text("".join(json.dumps({
            "ts": datetime.fromtimestamp(now - age, tz=UTC).isoformat(), "agent": "agy", "agy_account": "b",
            "model": model, "outcome": "rate_limited"}) + "\n" for age in (30, 20)))
        os.utime(records, (now, now))
        with pytest.raises(RateLimitedError):  # dispatch's own pre-launch gate refuses b ...
            headroom.check_runtime("agy", model, agy_account="b")
        headroom.check_runtime("agy", model, agy_account="a")  # ... and admits a
    snapshot = {"diagnostics": {"stale": False}, "agents": {"gemini": a_row}, "pools": pools,
                "agy_accounts": {} if case == "one_account" else {"agy:gemini:b": b_row, "agy:claude_gpt:b": b_row}}
    candidate = REVIEW_CANDIDATES[name]
    chosen = bind_agy_review_account(candidate, snapshot)
    assert ("--agy-account b" in chosen.invocation) is pinned
    assert chosen.invocation.count("--agy-account") == int(pinned)
    assert bind_agy_review_account(chosen, snapshot) == chosen  # a named account is never re-chosen
    if pinned:
        assert _route_record(chosen, snapshot, prefer_route=True) == b_row
    else:
        assert chosen == candidate
    inputs = ResolverInputs(
        author_model="codex", review_profile="ukrainian", claude_account=HOST_ACCOUNT, routing_snapshot=snapshot)
    result = evaluate_candidate(candidate, inputs)
    on_a = evaluate_candidate(candidate, replace(inputs, routing_snapshot={**snapshot, "agy_accounts": {}}))
    if runs_on_b:
        assert result.invocation == chosen.invocation and result.status != "excluded"
        assert result.capacity is not None and result.capacity.remaining_pct == 90.0
    else:  # judged on account a exactly as a single-account fleet judges it
        assert result == on_a and "--agy-account" not in result.invocation


@pytest.mark.usefixtures('configured_roots')
def test_bind_agy_review_prefers_expiring_account_b_over_larger_room_a():
    """AC-01 defect class: bind_agy_review_account sorted by remaining room instead of positive pace
    deficit then earliest reset, routing reviews to account a (29.1% left, 56h reset) while account b
    (3.6% left, 1h reset) expired unspent."""
    from lu_machinery.review.reviewer_scheduler import bind_agy_review_account

    now = datetime.now(UTC)
    soon = (now + timedelta(hours=1)).isoformat()
    later = (now + timedelta(hours=56)).isoformat()
    a_row = {"status": "cool", "remaining_pct": 29.1, "resets_at": later, **_FRESH_PROBE}
    b_row = {"status": "cool", "remaining_pct": 3.6, "resets_at": soon, "agy_account": "b", **_FRESH_PROBE}
    candidate = REVIEW_CANDIDATES["gemini-4-neon-high"]

    # 1. Positive pace deficit on b beats negative deficit on a even though a has far more room.
    snap_deficit = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": a_row},
        "agy_accounts": {"agy:gemini:b": b_row},
        "pools": {
            "agy:gemini": {"status": "cool", "pace_deficit_pct_per_hour": -0.115, "weekly_resets_at": later},
            "agy:gemini:b": {"status": "cool", "pace_deficit_pct_per_hour": 3.0, "weekly_resets_at": soon},
        },
    }
    chosen = bind_agy_review_account(candidate, snap_deficit)
    assert "--agy-account b" in chosen.invocation

    # 2. Without pace deficits (tie at 0), earliest reset on b still beats larger room on a.
    snap_reset = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": a_row},
        "agy_accounts": {"agy:gemini:b": b_row},
        "pools": {
            "agy:gemini": {"status": "cool", "weekly_resets_at": later},
            "agy:gemini:b": {"status": "cool", "weekly_resets_at": soon},
        },
    }
    assert "--agy-account b" in bind_agy_review_account(candidate, snap_reset).invocation

    # 3. Account a with higher positive pace deficit stays on a even when b resets sooner.
    snap_a_higher = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": a_row},
        "agy_accounts": {"agy:gemini:b": b_row},
        "pools": {
            "agy:gemini": {"status": "cool", "pace_deficit_pct_per_hour": 5.0, "weekly_resets_at": later},
            "agy:gemini:b": {"status": "cool", "pace_deficit_pct_per_hour": 1.0, "weekly_resets_at": soon},
        },
    }
    assert "--agy-account b" not in bind_agy_review_account(candidate, snap_a_higher).invocation

    # 4. Near-cap account b is never chosen even if it resets sooner.
    snap_b_near_cap = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": a_row},
        "agy_accounts": {"agy:gemini:b": b_row},
        "pools": {
            "agy:gemini": {"status": "cool", "weekly_resets_at": later},
            "agy:gemini:b": {"status": "near_cap", "pace_deficit_pct_per_hour": 3.0, "weekly_resets_at": soon},
        },
    }
    assert "--agy-account b" not in bind_agy_review_account(candidate, snap_b_near_cap).invocation

    # 5. F4: closed or near-cap account a never beats open account b even when a resets sooner.
    snap_a_closed = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": {"status": "cool", "remaining_pct": 30.0, "resets_at": soon, **_FRESH_PROBE}},
        "agy_accounts": {"agy:gemini:b": {"status": "cool", "remaining_pct": 80.0, "resets_at": later, "agy_account": "b", **_FRESH_PROBE}},
        "pools": {
            "agy:gemini": {"status": "near_cap", "conserve": True, "weekly_resets_at": soon},
            "agy:gemini:b": {"status": "cool", "weekly_resets_at": later},
        },
    }
    assert "--agy-account b" in bind_agy_review_account(candidate, snap_a_closed).invocation


@pytest.mark.usefixtures('configured_roots')
def test_every_risk_ladder_has_unique_candidates_and_a_cross_family_outcome():
    for risk, ladder in REVIEW_LADDERS.items():
        names = [candidate.name for rung in ladder for candidate in rung]
        assert len(names) == len(set(names))
        resolution = resolve_reviewer(ResolverInputs(author_model="codex", risk=risk, claude_account=HOST_ACCOUNT))
        assert resolution.selected is not None
        assert resolution.selected.family != "openai"


@pytest.mark.usefixtures('configured_roots')
def test_old_sonnet_record_still_resolves_anthropic_family():
    assert resolve_author_family("claude-sonnet-5") == "anthropic"
    assert "claude-sonnet-5" not in REVIEW_CANDIDATES


@pytest.mark.usefixtures('configured_roots')
def test_contradictory_snapshot_surfaces_degraded_telemetry_reason():
    """Self-contradictory telemetry (healthy=true + status=unavailable) surfaces degraded_telemetry reason."""
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="claude-sonnet-5",
            author_family="anthropic",
            risk="medium",
            routing_snapshot={
                "agents": {
                    "codex": {"health": {"healthy": True}, "status": "unavailable"},
                }
            }, claude_account=HOST_ACCOUNT,
        )
    )
    codex_entry = next(entry for entry in resolution.trace if entry.name == "openai_frontier")
    assert codex_entry.status == "excluded"
    assert "degraded_telemetry" in codex_entry.reason
    assert "healthy=true, status=unavailable" in codex_entry.reason


@pytest.mark.usefixtures('configured_roots')
def test_astra_authors_never_receive_openai_cross_family_review():
    for risk in ("low", "medium", "high", "critical"):
        resolution = resolve_reviewer(ResolverInputs(author_model=CURRENT_SOL, risk=risk, claude_account=HOST_ACCOUNT))
        assert resolution.selected is not None
        assert resolution.selected.family != "openai"
        for entry in resolution.trace:
            if REVIEW_CANDIDATES[entry.name].family == "openai":
                assert entry.status == ("advisory_only" if entry.name in {"openai_frontier", "openai_frontier_b"} else "excluded")


@pytest.mark.usefixtures('configured_roots')
def test_sealed_executable_catalog_and_resolver_parity():
    import dataclasses

    from lu_machinery.review.reviewer_resolver import _SEALED_REVIEW_EXECUTABLE
    from lu_machinery.review.reviewer_resolver import _hard_exclusion_reason

    assert _SEALED_REVIEW_EXECUTABLE == "agent_runtime.runner:invoke_inter_agent"
    for name, candidate in REVIEW_CANDIDATES.items():
        if candidate.formal_review_eligible:
            executable = (
                {"native_agy": "lu_machinery/dispatch.py", "native_muse": "lu_machinery/dispatch.py",
                 "native_opencode": "lu_machinery/dispatch.py"}.get(
                    candidate.adapter_transport, _SEALED_REVIEW_EXECUTABLE
                )
            )
            assert candidate.sealed_executable == executable, (
                f"{name} sealed_executable {candidate.sealed_executable!r} != {_SEALED_REVIEW_EXECUTABLE!r}"
            )
            # Normal inputs pass sealed_executable hard exclusion
            inputs = ResolverInputs(
                author_model="gemini",
                risk="medium",
                formal_review=True,
                review_profile="code", claude_account=HOST_ACCOUNT,
            )
            reason = _hard_exclusion_reason(candidate, inputs)
            assert reason != "candidate is not bound to the sealed ACP executable"

            # Tampered executable is rejected
            mismatched = dataclasses.replace(candidate, sealed_executable="other.module:func")
            expected = (
                {
                    "native_agy": "native AGY review endpoint identity is invalid",
                    "native_muse": "native Muse review endpoint identity is invalid",
                    "native_opencode": "Gemini API review endpoint identity is invalid",
                }.get(candidate.adapter_transport, "candidate is not bound to the sealed ACP executable")
            )
            assert _hard_exclusion_reason(mismatched, inputs) == expected


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_subject_seat_blocks_codex_for_its_adapter():
    """The #8912 shape (an adapter change, infra domain) at medium risk."""
    without = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_OPUS,
            domain="infra",
            risk="medium",
            claude_account=HOST_ACCOUNT,
        ),
    )
    assert without.selected.concrete_model == CURRENT_SOL

    resolution = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_OPUS,
            domain="infra",
            risk="medium",
            owned_paths=("lu_machinery/agent_runtime/adapters/codex.py",), claude_account=HOST_ACCOUNT,
        ),
    )
    assert resolution.selected is None or resolution.selected.family != "openai"
    for name in ("openai_frontier", "openai_frontier_b"):
        entry = next(entry for entry in resolution.trace if entry.name == name)
        assert entry.status == "excluded"
        assert "subject exclusion" in entry.reason
        assert "subject seat codex" in entry.reason


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "path,seat",
    [
        ("dispatcher/claude_review_shell", "claude"),
        ("agent_runtime/claude_acp_exec.sh", "claude"),
        ("agent_runtime/deepseek_admission.py", "deepseek"),
        ("agent_runtime/grok_reviewer_permissions.py", "grok"),
        ("agy_hooks/pending_orders_inject.sh", "agy"),
    ],
)
@pytest.mark.usefixtures("neon_code_review_on")
def test_extracted_seat_boundary_paths_preserve_subject_exclusion(path, seat):
    """A legacy path or a missing package file must still identify the governed seat."""
    canonical = f"lu_machinery/{path}"
    for prefix in ("lu_machinery", "scripts"):
        owned_paths = (f"{prefix}/{path}",)
        subject = prepare_subject_exclusion(owned_paths=owned_paths)
        assert subject.seats == {seat}
        assert subject.evidence == (canonical,)
        if seat == "claude":
            result = resolve_reviewer(
                ResolverInputs(
                    author_model=CURRENT_SOL,
                    domain="infra",
                    risk="critical",
                    owned_paths=owned_paths,
                    claude_account=HOST_ACCOUNT,
                )
            )
            assert result.selected is not None and result.selected.name == "gemini-4-neon-high"
            assert any(
                entry.status == "excluded" and "subject seat claude" in (entry.reason or "")
                for entry in result.trace
                if entry.concrete_model == CURRENT_OPUS
            )


# Every reviewer seat's adapter, as a consumer repository's own dead fork lists them (kube-dojo PR 3904).
_FORKED_ADAPTERS = tuple(f"scripts/agent_runtime/adapters/{name}.py" for name in ("agy", "claude", "codex", "deepseek", "gemini"))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "repository,relocated",
    [
        # The machinery repository (both baked slugs) and learn-ukrainian keep the pre-extraction layout.
        ("learn-ukrainian/machinery", True),
        ("agentic-machinery/machinery", True),
        ("Learn-Ukrainian/Machinery", True),
        ("learn-ukrainian/learn-ukrainian.github.io", True),
        ("machinery", True),
        # A missing or unresolvable identity fails closed to the relocation.
        (None, True),
        ("", True),
        ("someone/unknown-repo", True),
        ("kube-dojo/kube-dojo.github.io/extra", True),
        # A consumer repository's scripts/ tree is its own.
        ("kube-dojo/kube-dojo.github.io", False),
        (" KUBE-DOJO/kube-dojo.github.io ", False),
        ("kube-dojo", False),
    ],
)
def test_scripts_relocation_follows_the_reviewed_repository(repository, relocated):
    """Defect class: a consumer repository's own scripts/ paths were read as machinery seat boundaries.

    Deleting a consumer's forked adapters excluded every reviewer; the legacy relocation must stay
    for the machinery and learn-ukrainian repositories and for any repository the catalog cannot resolve.
    """
    subject = prepare_subject_exclusion(owned_paths=_FORKED_ADAPTERS, repository=repository)
    expected_seats = {"agy", "claude", "codex", "deepseek", "gemini"} if relocated else set()
    assert subject.seats == expected_seats
    assert subject.fail_closed_reason is None
    result = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_OPUS,
            domain="infra",
            review_profile="infra",
            risk="critical",
            owned_paths=_FORKED_ADAPTERS,
            repository=repository,
            claude_account=HOST_ACCOUNT,
        )
    )
    governed = [entry.name for entry in result.trace if "subject exclusion" in (entry.reason or "")]
    if relocated:
        assert result.selected is not None and result.selected.name == "grok-4.7-native"
        assert "openai_frontier" in governed and "gemini-4-neon-high" in governed
    else:
        assert result.selected is not None and result.selected.family != "anthropic"
        assert governed == []
    # The current package paths govern their seats whatever repository lists them.
    current = prepare_subject_exclusion(
        owned_paths=tuple(path.replace("scripts/", "lu_machinery/", 1) for path in _FORKED_ADAPTERS),
        repository=repository,
    )
    assert current.seats == {"agy", "claude", "codex", "deepseek", "gemini"}


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "origin,flag,relocated",
    [
        # Owned-path-only preview: the explicit repository decides; none keeps the legacy relocation.
        (None, "kube-dojo/kube-dojo.github.io", False),
        (None, "learn-ukrainian/machinery", True),
        (None, None, True),
        # Local-target preview: the checkout's origin decides when no repository is passed.
        ("https://github.com/kube-dojo/kube-dojo.github.io.git", None, False),
        ("https://GITHUB.COM/kube-dojo/kube-dojo.github.io.git", None, False),
        ("git@github.com:kube-dojo/kube-dojo.github.io.git", None, False),
        ("https://github.com/learn-ukrainian/learn-ukrainian.github.io.git", None, True),
        ("https://example.invalid/not-github.git", None, True),
        # A lookalike host is not GitHub, so the origin stays unknown.
        ("https://example.invalid/github.com/kube-dojo/kube-dojo.github.io.git", None, True),
    ],
)
def test_reviewer_preview_without_branch_facts_judges_scripts_paths_by_repository(
    tmp_path, capsys, monkeypatch, origin, flag, relocated
):
    """Defect class: a resolve-reviewer preview without branch facts dropped the reviewed repository."""
    import os
    import subprocess

    from lu_machinery.review import closeout_cli

    state = tmp_path / "state.json"
    if origin is not None:
        for key in list(os.environ):
            if key.startswith("GIT_"):
                monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        for argv in (
            ["init", "-q", "-b", "main"],
            ["config", "user.email", "test@example.invalid"],
            ["config", "user.name", "test"],
            ["remote", "add", "origin", origin],
            ["commit", "-q", "--allow-empty", "-m", "base"],
        ):
            subprocess.run(["git", "-C", str(checkout), *argv], check=True, timeout=60)
        (checkout / "note.md").write_text("local change\n", encoding="utf-8")
        assert closeout_cli.main(["--state-file", str(state), "target", "--mode", "local", "--repo-root", str(checkout)]) == 0
        capsys.readouterr()
    snapshot = tmp_path / "routing.json"
    snapshot.write_text("{}", encoding="utf-8")
    argv = ["--state-file", str(state), "resolve-reviewer", "--author-model", CURRENT_OPUS,
            "--review-profile", "infra", "--domain", "infra", "--risk", "critical",
            "--routing-snapshot-file", str(snapshot)]
    for path in _FORKED_ADAPTERS:
        argv += ["--owned-path", path]
    if flag is not None:
        argv += ["--repository", flag]
    code = closeout_cli.main(argv)
    payload = json.loads(capsys.readouterr().out)
    governed = [entry["name"] for entry in payload["trace"] if "subject exclusion" in (entry.get("reason") or "")]
    if relocated:
        assert code == 0 and payload["selected"]["name"] == "grok-4.7-native"
        assert "openai_frontier" in governed
    else:
        assert code == 0 and payload["selected"]["family"] != "anthropic"
        assert governed == []


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_without_subject_information_matches_empty_subject_fields():
    """AC-02: explicit empty subject inputs do not change the trace."""
    authors = (
        dict(author_model="claude", risk="medium"),
        dict(author_model="claude", risk="high"),
        dict(author_model="codex", risk="high"),
        dict(author_model=f"codex:{CURRENT_SOL}", risk="high", domain="infra"),
        dict(author_model="cursor:auto", risk="medium"),
        dict(author_model="kimi-code/k3", risk="critical"),
        dict(author_model="pool", risk="low"),
        dict(author_model="gpt-5.6-terra", risk="high"),
    )
    for kwargs in authors:
        plain = resolve_reviewer(ResolverInputs(**kwargs, claude_account=HOST_ACCOUNT))
        empty = resolve_reviewer(
            ResolverInputs(
                **kwargs,
                subject_seats=frozenset(),
                subject_families=frozenset(),
                owned_paths=(),
                subject_evidence=(), claude_account=HOST_ACCOUNT,
            )
        )
        assert plain == empty, kwargs


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_ambiguous_adapter_defaults_without_guessing_subject():
    shared = "lu_machinery/agent_runtime/adapters/acpx.py"
    unknown = prepare_subject_exclusion(owned_paths=(shared,))
    assert unknown.seats == unknown.families == frozenset()
    assert unknown.evidence == ()
    assert unknown.fail_closed_reason is None
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="high",
            owned_paths=("lu_machinery/agent_runtime/adapters/acpx.py",), claude_account=HOST_ACCOUNT,
        )
    )
    assert resolution.fail_closed_reason is None
    assert resolution.selected is not None
    assert resolution.selected.family != "openai"
    assert resolution.resolved_risk == "critical"
    assert resolution == resolve_reviewer(ResolverInputs(author_model="codex", risk="critical", claude_account=HOST_ACCOUNT))

    known = prepare_subject_exclusion(
        owned_paths=(shared, "lu_machinery/agent_runtime/adapters/grok_build.py"),
    )
    assert known.seats == {"grok"}
    assert known.families == frozenset()
    assert known.evidence == ("lu_machinery/agent_runtime/adapters/grok_build.py",)
    assert known.fail_closed_reason is None

    explicit = resolve_reviewer(
        ResolverInputs(
            author_model="claude",
            risk="high",
            subject_seats=frozenset({"grok"}),
            owned_paths=("lu_machinery/agent_runtime/adapters/acpx.py",), claude_account=HOST_ACCOUNT,
        )
    )
    assert explicit.fail_closed_reason is None
    assert explicit.selected is not None
    assert explicit.selected.family != "xai"


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_subject_seat_kimi_does_not_exclude_composer():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            owned_paths=("site/src/app.ts",),
            subject_seats=frozenset({"kimi"}),
            claude_account=HOST_ACCOUNT,
        )
    )
    assert not [entry for entry in resolution.trace if entry.quota_bucket == "kimi"]
    assert "composer-2.5" not in {entry.name for entry in resolution.trace}


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_subject_seat_cursor_excludes_cursor_transport_only():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="codex",
            risk="medium",
            subject_seats=frozenset({"cursor"}),
            claude_account=HOST_ACCOUNT,
        )
    )
    # The Cursor seat governs Grok's model on both CLIs (subject_seat: cursor adds the xai family), so native
    # Grok is subject-excluded; other native seats are not.
    native = next(entry for entry in resolution.trace if entry.name == CURRENT_OPUS)
    assert "subject exclusion" not in (native.reason or "")
    assert not [entry for entry in resolution.trace if entry.transport == "cursor"]
    grok = next(entry for entry in resolution.trace if entry.name == "grok-4.7-native")
    assert grok.status == "excluded" and "subject exclusion" in grok.reason
    assert "composer-2.5" not in {entry.name for entry in resolution.trace}


@pytest.mark.usefixtures('configured_roots')
def test_muse_not_selected_when_health_is_unknown_or_unhealthy():
    unknown = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_OPUS,
            risk="medium",
            review_profile="code",
            routing_snapshot=None,
            claude_account=HOST_ACCOUNT,
        )
    )
    assert unknown.selected.name != "muse"
    assert unknown.selected.family == "openai"

    unhealthy = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_OPUS,
            risk="medium",
            review_profile="code",
            routing_snapshot={"agents": {"muse": {"status": "unhealthy"}}},
            claude_account=HOST_ACCOUNT,
        )
    )
    assert unhealthy.selected.name != "muse"
    assert unhealthy.selected.family == "openai"

    exhausted = resolve_reviewer(
        ResolverInputs(
            author_model="gemini-3.8-flash-high",
            risk="low",
            review_profile="infra",
            structural=True,
            routing_snapshot={
                "diagnostics": {"stale": False},
                "agents": {
                    "codex": {"status": "unhealthy"},
                    "cursor": {"status": "unhealthy"},
                    "claude": {"status": "unhealthy"},
                    "grok": {"status": "unhealthy"},
                    "agy": {"status": "unhealthy"},
                    "gemini": {"status": "unhealthy"},
                    "muse": {"status": "unavailable"},
                },
            },
            claude_account=HOST_ACCOUNT,
        )
    )
    assert exhausted.selected is None

    near_cap = resolve_reviewer(
        ResolverInputs(
            author_model="gemini-3.8-flash-high",
            risk="low",
            review_profile="infra",
            structural=True,
            routing_snapshot={
                "diagnostics": {"stale": False},
                "agents": {
                    "codex": {"status": "unhealthy"},
                    "cursor": {"status": "unhealthy"},
                    "claude": {"status": "unhealthy"},
                    "grok": {"status": "unhealthy"},
                    "agy": {"status": "unhealthy"},
                    "gemini": {"status": "unhealthy"},
                    "muse": {"status": "healthy", "health": {"healthy": True}, "remaining_pct": 5},
                },
            },
            claude_account=HOST_ACCOUNT,
        )
    )
    assert near_cap.selected is None


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "normalize,value,message",
    [
        (normalize_subject_seat, "not-a-seat", "unknown subject seat"),
        (normalize_subject_family, "not-a-family", "unknown subject family"),
    ],
)
def test_unknown_subject_values_fail_closed(normalize, value, message):
    with pytest.raises(ValueError, match=message):
        normalize(value)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"route": "muse"}, True),
        ({"name": "muse"}, True),
        ({"family": "meta"}, True),
        ({"route": "MUSE", "name": "MUSE", "family": "META"}, True),
        ({"route": "openai", "name": "openai", "family": "openai"}, False),
        ({"route": "anthropic", "name": "anthropic", "family": "anthropic"}, False),
        ({"route": "xai", "name": "xai", "family": "xai"}, False),
        ({"route": "muse-other", "name": "muse-other", "family": "unknown"}, False),
    ],
)
def test_muse_subject_matcher(changes, expected):
    candidate = replace(OPENAI_FRONTIER, **changes)
    assert candidate_matches_subject_seat(candidate, "muse") is expected


@pytest.mark.usefixtures('configured_roots')
def test_muse_adapter_infers_registry_subject_without_explicit_metadata():
    inputs = ResolverInputs(
        author_model="codex",
        risk="high",
        owned_paths=("lu_machinery/agent_runtime/adapters/muse.py",),
        claude_account=HOST_ACCOUNT,
    )
    subject = prepare_subject_exclusion(owned_paths=inputs.owned_paths)
    assert subject.seats == {"muse"}
    assert subject.families == frozenset()
    assert subject.evidence == inputs.owned_paths
    inferred = resolve_reviewer(inputs)
    assert inferred.fail_closed_reason is None
    assert inferred.selected is not None
    assert inferred.selected.family != "openai"
    assert not candidate_matches_subject_seat(inferred.selected, "muse")

    explicit = resolve_reviewer(replace(inputs, subject_seats=frozenset({"muse"})))
    assert explicit.fail_closed_reason is None
    assert explicit.selected is not None
    assert inferred == explicit


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_unknown_subject_seat_and_family_fail_closed():
    bad_seat = resolve_reviewer(ResolverInputs(author_model="codex", subject_seats=frozenset({"not-a-seat"}), claude_account=HOST_ACCOUNT))
    assert bad_seat.selected is None
    assert bad_seat.trace == ()
    assert "unknown subject seat" in bad_seat.fail_closed_reason

    bad_family = resolve_reviewer(ResolverInputs(author_model="codex", subject_families=frozenset({"not-a-family"}), claude_account=HOST_ACCOUNT))
    assert bad_family.selected is None
    assert "unknown subject family" in bad_family.fail_closed_reason


@pytest.mark.usefixtures('configured_roots')
def test_resolve_reviewer_subject_seat_pin_cannot_select_the_governed_seat():
    resolution = resolve_reviewer(
        ResolverInputs(
            author_model="claude",
            risk="high",
            subject_seats=frozenset({"codex-desktop"}),
            pinned_candidate="openai_frontier",
            pressure_override_reason="operator pin", claude_account=HOST_ACCOUNT,
        )
    )
    # The retired Grok seat this case used (GROK-CANCEL-1110) is replaced by the Codex seat and alias.
    assert resolution.selected is None
    assert "hard eligibility" in resolution.fail_closed_reason
    codex = next(entry for entry in resolution.trace if entry.name == "openai_frontier")
    assert codex.status == "excluded"
    assert "subject seat codex" in codex.reason


_AUTHOR_MODELS = {
    "openai": CURRENT_SOL,
    "anthropic": CURRENT_OPUS,
    "google": "gemini-3.8-flash-high",
    "xai": "grok-4.7",
    "moonshot": "composer-2.5",
    "zhipu": "glm-5.3",
    "poolside": "poolside/laguna-s-2.1",
    "deepseek": "deepseek-v4.1-flash",
    "qwen": "qwen/qwen3.6-plus",
}


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("family,author", _AUTHOR_MODELS.items())
@pytest.mark.parametrize("risk", ["critical", "high", "medium", "low"])
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_every_author_family_risk_profile_pick(family, author, risk, profile):
    # REVIEW-ROTATION-GROK-1127 / #4322: GPT-6.3 Astra @ medium is first for Google authors at every risk;
    # Sol never reviews Google-authored code or infra (C-10093); other families tie on fit and break by catalog order.
    expected = "gpt-6.3-astra" if family == "google" else (CURRENT_OPUS if family == "openai" else CURRENT_SOL)
    resolution = resolve_reviewer(ResolverInputs(author_model=author, risk=risk, review_profile=profile, claude_account=HOST_ACCOUNT))
    assert resolution.fail_closed_reason is None
    assert resolution.selected.concrete_model == expected
    assert resolution.selected.family != family


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("repository,paths", [
    ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", "src/data/daily/day-1.json")),
    ("Kube-Dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md",)),
    ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", "src/components/Quiz.astro")),
    ("kube-dojo/kube-dojo.github.io", ()),
    ("agentic-machinery/machinery", ("src/content/docs/k8s/pods.md",)),
])
def test_lesson_waiver_of_sol_google_exclusion_never_leaks_to_code(repository, paths):
    """Defect class (#4322 AC-01/AC-02): Sol reviewing Google-authored English lesson or code changes, or
    Astra @ medium failing to be selected first for Google authors on KubeDojo English lesson pages."""
    inputs = ResolverInputs(
        author_model="gemini-4-neon-high", risk="medium", review_profile="code", changed_paths=paths,
        repository=repository, claude_account=HOST_ACCOUNT, routing_snapshot={"codex": "healthy"},
    )
    sol_result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert sol_result.status == "excluded"
    assert "code review of google-authored work" in str(sol_result.reason)
    astra_result = evaluate_candidate(REVIEW_CANDIDATES["openai_astra_reviewer"], inputs)
    assert astra_result.status == "eligible"
    resolved = resolve_reviewer(inputs, recent_review_counts={})
    assert resolved.selected is not None
    assert resolved.selected.concrete_model == "gpt-6.3-astra"
    assert "--effort medium" in resolved.selected.invocation


@pytest.mark.usefixtures('configured_roots')
def test_catalog_author_exclusion_binds_in_red_team_and_low_tier():
    """Defect class (C-10093): a catalog author exclusion waived together with family independence, so the
    red-team path or the recorder's Low-tier waiver lets Sol review Google-authored code."""
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.review.record_support import facts_for

    inputs = ResolverInputs(author_model="gemini-4-neon-high", risk="medium", review_profile="code",
                            changed_paths=("lu_machinery/x.py",), claude_account=HOST_ACCOUNT,
                            routing_snapshot={"codex": "healthy"})
    for mode in ("cross_family", "red_team"):
        result = evaluate_candidate(OPENAI_FRONTIER, inputs, review_mode=mode)
        assert (result.status, "C-10093" in str(result.reason)) == ("excluded", True), mode
    task = {"agent": "codex", "review_risk": "low", "claude_account": HOST_ACCOUNT}
    with pytest.raises(recorder.RecordError, match="C-10093"):
        recorder._require_qualified_reviewer(facts_for({"google"}, changed_paths=("tests/example.py",)), task=task,
                                             model=CURRENT_SOL, family="openai", low_tier=True)
    recorder._require_qualified_reviewer(facts_for({"anthropic"}, changed_paths=("tests/example.py",)), task=task,
                                         model=CURRENT_SOL, family="openai", low_tier=True)


_KUBEDOJO_COMPLETE_LESSON_PATHS = (
    "src/content/docs/prerequisites/git-deep-dive/module-2-advanced-merging.md",
    "src/content/docs/k8s/pods.mdx",
    "docs/citation-seeds/prerequisites-git-deep-dive-module-2-advanced-merging.json",
    "docs/content-upgrade/page-reviews.json",
    "docs/content-upgrade/reviews/2027-01-01-git-deep-dive-module-2-correction-editorial.md",
    "scripts/labs/proofs/gdd-2-advanced-merging.json",
)


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("candidate_name", "author_model"),
    [
        ("gemini-4-neon-high", "gemini-4-neon-high"),
        ("openai_frontier", CURRENT_SOL),
        (CURRENT_OPUS, CURRENT_OPUS),
    ],
)
def test_kubedojo_complete_lesson_page_allows_same_model_red_team_and_keeps_short_scope_strict(
    candidate_name, author_model
):
    """Defect class (#4300, AC-01): a complete KubeDojo lesson PR (page, daily data, citation seed,
    content-upgrade records, lab proof) wrongly refused same-model red-team or blocked behind healthy
    outside-family reviewers; or widening lesson_content_paths loosened short-rules scope checks."""
    from lu_machinery.dispatcher.runtime_context import check_short_scope
    from lu_machinery.dispatcher.store import RefusalError, RefusalReason
    from lu_machinery.review.reviewer_resolver import RedTeamResolution

    candidate = REVIEW_CANDIDATES[candidate_name]
    snapshot = {"agy": "healthy", "claude": "healthy", "codex": "healthy"}
    inputs = ResolverInputs(
        author_model=author_model,
        author_models=(author_model,),
        author_task_models=(author_model,),
        risk="medium",
        review_profile="code",
        repository="kube-dojo/kube-dojo.github.io",
        changed_paths=_KUBEDOJO_COMPLETE_LESSON_PATHS,
        claude_account=HOST_ACCOUNT,
        routing_snapshot=snapshot,
    )
    # Cross-family stays refused; red_team accepts the author's model.
    assert evaluate_candidate(candidate, inputs, review_mode="cross_family").status != "eligible"
    assert evaluate_candidate(candidate, inputs, review_mode="red_team").status == "eligible"

    # Outside-family precedence does not exclude the author's model on an all-lesson KubeDojo PR.
    resolution = resolve_reviewer(inputs, review_mode="red_team")
    assert isinstance(resolution, RedTeamResolution)
    assert resolution.review_mode == "red_team"
    assert "does not attest cross-family review" in resolution.limitation
    own_row = next(row for row in resolution.trace if row.name == candidate.name)
    assert own_row.status in {"eligible", "selected"}
    assert own_row.reason != "eligible outside-family reviewer takes precedence"

    pinned = resolve_reviewer(
        replace(inputs, pinned_candidate=candidate.name, pressure_override_reason="same-model lesson red-team"),
        review_mode="red_team",
    )
    assert pinned.selected is not None
    assert pinned.selected.concrete_model == candidate.concrete_model
    assert pinned.review_mode == "red_team"

    # #4322 AC-01/AC-02: Sol no longer reviews Google-authored KubeDojo lessons; Astra @ medium takes them.
    if author_model == "gemini-4-neon-high":
        assert evaluate_candidate(OPENAI_FRONTIER, inputs, review_mode="cross_family").status == "excluded"
        assert evaluate_candidate(REVIEW_CANDIDATES["openai_astra_reviewer"], inputs, review_mode="cross_family").status == "eligible"

    # runtime_context.check_short_scope reader: every widened lesson record/proof path is refused as SHORT_CONTENT.
    for path in (
        "docs/citation-seeds/example.json",
        "docs/content-upgrade/page-reviews.json",
        "docs/content-upgrade/reviews/2027-01-01-editorial.md",
        "scripts/labs/proofs/gdd-2.json",
    ):
        with pytest.raises(RefusalError) as exc_info:
            check_short_scope([path])
        assert exc_info.value.refusal_reason == RefusalReason.SHORT_CONTENT

    # Executable tools under docs/content-upgrade/ never match lesson_content_paths (so C-10093 still binds).
    tool_inputs = replace(inputs, changed_paths=("docs/content-upgrade/tool.py",))
    if author_model == "gemini-4-neon-high":
        sol_on_tool = evaluate_candidate(OPENAI_FRONTIER, tool_inputs, review_mode="cross_family")
        assert sol_on_tool.status == "excluded"
        assert "C-10093" in str(sol_on_tool.reason)


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("repository", "paths", "review_profile", "language_lane"),
    [
        ("kube-dojo/kube-dojo.github.io", (*_KUBEDOJO_COMPLETE_LESSON_PATHS, "src/components/Quiz.astro"), "code", False),
        ("kube-dojo/kube-dojo.github.io", (*_KUBEDOJO_COMPLETE_LESSON_PATHS, ".github/workflows/ci.yml"), "code", False),
        ("kube-dojo/kube-dojo.github.io", (*_KUBEDOJO_COMPLETE_LESSON_PATHS, "scripts/labs/run.py"), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("scripts/labs/proofs/runner.py",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("docs/citation-seeds/build.py",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("docs/content-upgrade/tool.py",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("docs/content-upgrade/reviews/run.sh",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/tool.py",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/helper.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/helper.js",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/Widget.astro",), "code", False),
        ("kube-dojo/kube-dojo.github.io", (*_KUBEDOJO_COMPLETE_LESSON_PATHS, "src/data/daily/git-deep-dive-advanced-merging.ts"), "code", False),
        ("kube-dojo/kube-dojo.github.io", (*_KUBEDOJO_COMPLETE_LESSON_PATHS, "src/data/daily/registry.ts"), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/withdrawn.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/day-1.json",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/tool.py",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/run.sh",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/packs.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/types.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/validator.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/scripts/tool.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/scripts/cka-module-2.1.ts",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/../../scripts/labs/run.py",), "code", False),
        ("kube-dojo/kube-dojo.github.io", (), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/uk/prerequisites/git-deep-dive/module-2-advanced-merging.md",), "code", False),
        ("kube-dojo/kube-dojo.github.io", ("scripts/labs/proofs/kb-1.2-kubectl-basics-uk.json",), "code", False),
        ("kube-dojo/kube-dojo.github.io", _KUBEDOJO_COMPLETE_LESSON_PATHS, "code", True),
        ("kube-dojo/kube-dojo.github.io", _KUBEDOJO_COMPLETE_LESSON_PATHS, "infra", False),
        ("agentic-machinery/machinery", _KUBEDOJO_COMPLETE_LESSON_PATHS, "code", False),
        ("learn-ukrainian/learn-ukrainian.github.io", _KUBEDOJO_COMPLETE_LESSON_PATHS, "code", False),
        (None, _KUBEDOJO_COMPLETE_LESSON_PATHS, "code", False),
    ],
)
def test_same_model_red_team_stays_refused_outside_kubedojo_english_lesson_paths(
    repository, paths, review_profile, language_lane
):
    """Defect class (#4300, AC-03): same-model red-team leaking to a mixed code/workflow/tool/lab-runner
    change, Ukrainian content, infra profile, missing paths, path traversal, or another repository."""
    candidate = REVIEW_CANDIDATES["gemini-4-neon-high"]
    inputs = ResolverInputs(
        author_model="gemini-4-neon-high",
        author_models=("gemini-4-neon-high",),
        author_task_models=("gemini-4-neon-high",),
        risk="medium",
        review_profile=review_profile,
        language_lane=language_lane,
        repository=repository,
        changed_paths=paths,
        claude_account=HOST_ACCOUNT,
        routing_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
    )
    result = evaluate_candidate(candidate, inputs, review_mode="red_team")
    assert result.status == "excluded"
    assert "reviewer model equals a branch author model" in str(result.reason)

    # Outside-family precedence remains enforced on every non-lesson target.
    resolution = resolve_reviewer(inputs, review_mode="red_team")
    assert resolution.selected is not None
    assert resolution.selected.family != "google"


_KUBEDOJO_EXAM_BASELINE = "scripts/quality/exam-version-literal-baseline.yaml"


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    "lesson_paths",
    [
        ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE),
        ("src/content/docs/k8s/pods.mdx", _KUBEDOJO_EXAM_BASELINE),
        (*_KUBEDOJO_COMPLETE_LESSON_PATHS, _KUBEDOJO_EXAM_BASELINE),
    ],
)
def test_kubedojo_exam_version_baseline_deletion_only_with_lesson_page_qualifies_and_keeps_short_scope_strict(
    lesson_paths,
):
    """Defect class (#4300 follow-up): a KubeDojo lesson PR with a changed actual lesson page and
    verified deletion-only exam-version-literal-baseline.yaml wrongly refused same-model red-team
    or C-10094, or adding the baseline to lesson_content_paths weakened runtime_context.check_short_scope."""
    from lu_machinery.dispatcher.runtime_context import check_short_scope
    from lu_machinery.dispatcher.store import RefusalError, RefusalReason
    from lu_machinery.review.reviewer_resolver import is_lesson_content_change, same_model_lesson_red_team_allowed

    snapshot = {"agy": "healthy", "claude": "healthy", "codex": "healthy"}
    inputs = ResolverInputs(
        author_model="gemini-4-neon-high",
        author_models=("gemini-4-neon-high",),
        author_task_models=("gemini-4-neon-high",),
        risk="medium",
        review_profile="code",
        repository="kube-dojo/kube-dojo.github.io",
        changed_paths=lesson_paths,
        owned_paths=lesson_paths,
        exam_version_baseline_deletion_only=True,
        claude_account=HOST_ACCOUNT,
        routing_snapshot=snapshot,
    )
    assert is_lesson_content_change(inputs, require_changed_paths=True) is True
    assert same_model_lesson_red_team_allowed(inputs, require_changed_paths=True) is True
    assert evaluate_candidate(REVIEW_CANDIDATES["gemini-4-neon-high"], inputs, review_mode="cross_family").status != "eligible"
    assert evaluate_candidate(REVIEW_CANDIDATES["gemini-4-neon-high"], inputs, review_mode="red_team").status == "eligible"
    assert evaluate_candidate(OPENAI_FRONTIER, inputs, review_mode="cross_family").status == "excluded"
    assert evaluate_candidate(REVIEW_CANDIDATES["openai_astra_reviewer"], inputs, review_mode="cross_family").status == "eligible"

    resolution = resolve_reviewer(inputs, review_mode="red_team")
    own_row = next(row for row in resolution.trace if row.name == "gemini-4-neon-high")
    assert own_row.status in {"eligible", "selected"}
    assert own_row.reason != "eligible outside-family reviewer takes precedence"

    # runtime_context.check_short_scope refuses the baseline (alone or mixed) as SHORT_CONTENT
    # and does not widen to adjacent scripts/quality/ paths.
    for blocked in ([_KUBEDOJO_EXAM_BASELINE], ["lu_machinery/example.py", _KUBEDOJO_EXAM_BASELINE]):
        with pytest.raises(RefusalError) as exc_info:
            check_short_scope(blocked)
        assert exc_info.value.refusal_reason == RefusalReason.SHORT_CONTENT
    with pytest.raises(RefusalError) as adjacent_yaml:
        check_short_scope(["scripts/quality/other.yaml"])
    assert adjacent_yaml.value.refusal_reason == RefusalReason.SHORT_SCOPE
    check_short_scope(["scripts/quality/check.py"])


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("repository", "changed_paths", "owned_paths", "deletion_only", "review_profile", "language_lane"),
    [
        # Missing deletion-only proof fails closed even with an actual lesson page.
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), False, "code", False),
        # Standalone baseline never qualifies, even with deletion-only proof.
        ("kube-dojo/kube-dojo.github.io", (_KUBEDOJO_EXAM_BASELINE,), (), True, "code", False),
        # Baseline with non-lesson-page companion records ONLY (no actual src/content/docs/**/*.md|mdx page).
        ("kube-dojo/kube-dojo.github.io", ("docs/content-upgrade/page-reviews.json", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("docs/citation-seeds/pods.json", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("docs/content-upgrade/reviews/2027-01-02-ed.md", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("scripts/labs/proofs/pods.json", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/data/daily/day-1.json", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        # Self-reported paths in owned_paths never satisfy the lesson-page or baseline diff requirement.
        ("kube-dojo/kube-dojo.github.io", (_KUBEDOJO_EXAM_BASELINE,), ("src/content/docs/k8s/pods.md",), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", (), ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md",), (_KUBEDOJO_EXAM_BASELINE,), True, "code", False),
        # Adjacent paths under scripts/quality/ never qualify.
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", "scripts/quality/exam-version-literal-baseline.yml"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", "scripts/quality/exam-version-literal-baseline.yaml.bak"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", "scripts/quality/other-baseline.yaml"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", "scripts/quality/check.py"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", f"./{_KUBEDOJO_EXAM_BASELINE}"), (), True, "code", False),
        # Non-lesson companions alongside lesson page + deletion-only baseline never qualify.
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE, "scripts/labs/run.py"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE, "src/components/Quiz.astro"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE, "src/data/daily/day-1.ts"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE, "src/data/daily/day-1.json"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE, "src/content/docs/k8s/tool.py"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE, ".github/workflows/ci.yml"), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), ("scripts/labs/run.py",), True, "code", False),
        # Non-English lesson page, infra profile, language_lane, or other repositories never qualify.
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/uk/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), True, "infra", False),
        ("kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), True, "code", True),
        ("agentic-machinery/machinery", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        ("learn-ukrainian/learn-ukrainian.github.io", ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
        (None, ("src/content/docs/k8s/pods.md", _KUBEDOJO_EXAM_BASELINE), (), True, "code", False),
    ],
)
def test_kubedojo_exam_version_baseline_refusals_preserve_cross_company_review(
    repository, changed_paths, owned_paths, deletion_only, review_profile, language_lane
):
    """Defect class (#4300 follow-up): exam-version-literal-baseline.yaml qualifying without verified
    deletion-only proof, without a changed actual lesson page, via self-reported owned_paths, with
    adjacent paths or non-lesson companions, or breaking normal cross-company review fallback."""
    from lu_machinery.review.reviewer_resolver import is_lesson_content_change, same_model_lesson_red_team_allowed

    inputs = ResolverInputs(
        author_model="gemini-4-neon-high",
        author_models=("gemini-4-neon-high",),
        author_task_models=("gemini-4-neon-high",),
        risk="medium",
        review_profile=review_profile,
        language_lane=language_lane,
        repository=repository,
        changed_paths=changed_paths,
        owned_paths=owned_paths,
        exam_version_baseline_deletion_only=deletion_only,
        claude_account=HOST_ACCOUNT,
        routing_snapshot={"agy": "healthy", "claude": "healthy", "codex": "healthy"},
    )
    assert same_model_lesson_red_team_allowed(inputs) is False
    # Except for a Ukrainian lesson page under C-10094 or explicit language_lane/infra profile,
    # non-qualifying baseline changes also keep is_lesson_content_change False so C-10093 binds on Sol.
    if (
        review_profile == "code"
        and not language_lane
        and not any("/uk/" in p for p in changed_paths)
    ):
        assert is_lesson_content_change(inputs) is False
        sol = evaluate_candidate(OPENAI_FRONTIER, inputs, review_mode="cross_family")
        assert sol.status == "excluded"
        assert "C-10093" in str(sol.reason)

    same_model = evaluate_candidate(REVIEW_CANDIDATES["gemini-4-neon-high"], inputs, review_mode="red_team")
    assert same_model.status == "excluded"
    assert "reviewer model equals a branch author model" in str(same_model.reason)

    # Normal cross-company review (Anthropic Opus) remains selected on non-qualifying baseline PRs.
    resolution = resolve_reviewer(inputs, review_mode="cross_family")
    assert resolution.selected is not None
    assert resolution.selected.family != "google"


def test_resolver_inputs_rejects_non_bool_baseline_deletion_flag():
    """Defect class (#4300 follow-up): truthy non-bool value spoofing exam_version_baseline_deletion_only."""
    with pytest.raises(TypeError, match="exam_version_baseline_deletion_only must be a bool"):
        ResolverInputs(
            author_model="gemini-4-neon-high",
            claude_account=HOST_ACCOUNT,
            exam_version_baseline_deletion_only="true",  # type: ignore[arg-type]
        )


@pytest.mark.usefixtures("configured_roots")
def test_declared_ukrainian_owned_path_never_disables_c10093_on_code_diff():
    """Defect class (F1): caller-declared Ukrainian owned_paths switching off C-10093 on a verified code diff."""
    inputs = ResolverInputs(
        author_model="gemini-4-neon-high",
        risk="medium",
        review_profile="code",
        repository="kube-dojo/kube-dojo.github.io",
        changed_paths=("scripts/tool.py",),
        owned_paths=("curriculum/x.md",),
        claude_account=HOST_ACCOUNT,
        routing_snapshot={"codex": "healthy"},
    )
    sol = evaluate_candidate(OPENAI_FRONTIER, inputs, review_mode="cross_family")
    assert sol.status == "excluded"
    assert "C-10093" in str(sol.reason)


_AUTHORITY_DOWN = {
    "agy": "unhealthy",
    "agy:gemini:b": "unhealthy",
    "codex": "unhealthy",
    "claude": "unhealthy",
    "muse": "unhealthy",
}


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("author", [CURRENT_SOL, CURRENT_OPUS, "claude-sonnet-5-5", "grok-4.7", "kimi-code/k3"])
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize(
    "state,snapshot,fallback",
    [
        ("healthy", {"codex": "healthy", "claude": "healthy", "grok": "healthy", "cursor": "healthy"}, False),
        ("unknown", None, False),
        ("native-down-authorities-up", {"grok": "unhealthy"}, False),
        ("cursor-down-authorities-up", {"cursor": "unhealthy"}, False),
        ("authorities-down", {**_AUTHORITY_DOWN, "grok": "healthy", "cursor": "healthy"}, True),
        ("native-degraded", {**_AUTHORITY_DOWN, "grok": "degraded", "cursor": "healthy"}, True),
        ("native-near-cap", {**_AUTHORITY_DOWN, "grok": "near_cap", "cursor": "healthy"}, True),
        ("native-down", {**_AUTHORITY_DOWN, "grok": "unhealthy", "cursor": "healthy"}, True),
        ("all-down", {**_AUTHORITY_DOWN, "grok": "unhealthy", "cursor": "unhealthy"}, True),
    ],
)
def test_exact_review_seat_matrix(author, risk, profile, state, snapshot, fallback):
    """Whole-ladder choices preserve other models' suitability at every risk."""
    if fallback:
        # Native Grok still requires a healthy route and independent lineage at every risk (#2133).
        expected = (
            None
            if state in {"all-down", "native-down"} or author == "grok-4.7"
            else "grok-4.7-native"
        )
    elif author == CURRENT_SOL:
        expected = CURRENT_OPUS
    else:
        expected = "openai_frontier"
    if state == "native-near-cap":
        # A routing-budget snapshot publishes AGY account b on its own agy_accounts row, never under agents.
        account_b = {pool: snapshot[pool] for pool in ("agy:gemini:b",) if pool in snapshot}
        snapshot = {
            "agents": {route: {"status": status} for route, status in snapshot.items() if route not in account_b},
            "agy_accounts": {pool: {"status": status, "agy_account": "b"} for pool, status in account_b.items()},
            "diagnostics": {"stale": False},
        }
        snapshot["agents"]["grok"]["remaining_pct"] = 5
    result = resolve_reviewer(
        ResolverInputs(author_model=author, risk=risk, review_profile=profile, routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    )
    assert (result.selected.name if result.selected else None) == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("primary", ["openai_frontier", CURRENT_OPUS])
def test_last_resort_never_beats_eligible_sol_or_opus(profile, primary):
    fallback = replace(REVIEW_CANDIDATES["gemini-4-neon-high"], last_resort=True)
    first = REVIEW_CANDIDATES[primary]
    inputs = ResolverInputs(author_model="grok-4.7", risk="medium", review_profile=profile, claude_account=HOST_ACCOUNT)
    # Higher load and a reversed ladder must not put the last resort first.
    snapshot = {"agents": {first.route: {"status": "healthy", "scheduler": {"completed_input_bytes": 999999}}}}
    resolution = resolve_reviewer(inputs, ladder=((fallback,), (first,)), runtime_state=snapshot)
    assert resolution.selected.name == primary
    # Only the first model is unhealthy; the shared provider remains available.
    resolution = resolve_reviewer(
        replace(inputs, routing_snapshot={primary: "unhealthy"}), ladder=((first,), (fallback,))
    )
    assert resolution.selected.name == fallback.name
    assert "last resort" in resolution.substitution_note


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("candidate", ["grok-4.7-native"])
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_grok_critical_review_pin_qualifies_for_both_profiles(candidate, profile):
    inputs = ResolverInputs(
        author_model=CURRENT_SOL,
        risk="critical",
        review_profile=profile,
        pinned_candidate=candidate,
        pressure_override_reason="admission probe", claude_account=HOST_ACCOUNT,
    )
    resolution = resolve_reviewer(inputs, ladder=((REVIEW_CANDIDATES[candidate],),))
    assert resolution.selected is not None and resolution.selected.name == candidate


_SOL_OPUS = {CURRENT_SOL, CURRENT_OPUS}


_HIGH_SEATS = {
    "openai_frontier_b",
    "openai_frontier",
    "openai_astra_reviewer_b",
    "openai_astra_reviewer",
    CURRENT_OPUS,
    "gemini-4-neon-high",
    "grok-4.7-native",
}


_SOL_UNAVAILABLE = {"codex": "unhealthy"}


_HIGH_DENOMINATOR = {
    (author, sol, profile): (
        (CURRENT_SOL if sol == "healthy" else "gemini-4-neon")
        if author in {CURRENT_OPUS, "claude-sonnet-5-5"}
        else (
            CURRENT_OPUS
            if author in {CURRENT_SOL, "gpt-6-luna"} or sol == "unavailable"
            else CURRENT_SOL
        )
    )
    for author in (CURRENT_OPUS, "claude-sonnet-5-5", CURRENT_SOL, "gpt-6-luna", "grok-4.7", "composer-2.5")
    for sol in ("healthy", "unavailable")
    for profile in ("code", "infra")
}


@pytest.mark.usefixtures("neon_code_review_on")
@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("key", sorted(_HIGH_DENOMINATOR))
def test_high_risk_resolves_to_sol_or_opus(key):
    """REVIEW-ROTATION-GROK-1127: Sol, Opus, Neon and pinned Cursor Grok are one equal peer group at high."""
    author, sol, profile = key
    snapshot = _SOL_UNAVAILABLE if sol == "unavailable" else None
    resolution = resolve_reviewer(
        ResolverInputs(author_model=author, risk="high", review_profile=profile, routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    )
    expected = _HIGH_DENOMINATOR[key]
    assert {entry.name for entry in resolution.trace} <= _HIGH_SEATS
    if expected is None:
        assert resolution.selected is None
        assert resolution.fail_closed_reason is None
        # The reason is stated per seat: Sol is down, Opus shares the author's family.
        reasons = {entry.name: entry.reason for entry in resolution.trace}
        assert reasons["openai_frontier"] == "lane health is unhealthy — route is operationally unavailable"
        assert "same family as author" in reasons[CURRENT_OPUS]
        return
    assert resolution.selected is not None
    assert resolution.selected.concrete_model == expected
    assert resolution.selected.concrete_model in _SOL_OPUS | {"gemini-4-neon", "grok-4.7"}
    assert resolution.selected.transport in {"native_codex", "native_claude", "agy", "cursor"}


_HIGH_RISK_RULE = f"a formal review at high risk is performed only by {CURRENT_SOL}, gpt-6.3-astra, {CURRENT_OPUS}, gemini-4-neon, grok-4.7"
# No catalog seat is outside the high-risk list, so the gate is driven with a synthetic one.
OUTSIDE_HIGH_RISK = replace(OPENAI_FRONTIER, name="synthetic-terra", concrete_model="gpt-6.1-terra")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_high_risk_pin_and_custom_ladder_refuse_seats_outside_sol_and_opus(profile, monkeypatch):
    """#9538: the rule is an eligibility gate, so neither a pin nor a caller ladder bypasses it."""
    name = OUTSIDE_HIGH_RISK.name
    monkeypatch.setitem(REVIEW_CANDIDATES, name, OUTSIDE_HIGH_RISK)
    inputs = ResolverInputs(author_model="grok-4.7", review_profile=profile, domain=profile, risk="high", claude_account=HOST_ACCOUNT)
    pinned = resolve_reviewer(replace(inputs, pinned_candidate=name, pressure_override_reason="pressure probe"))
    assert pinned.selected is None
    assert pinned.fail_closed_reason == f"explicit reviewer pin {name!r} failed a hard eligibility gate"
    assert {entry.name: entry.reason for entry in pinned.trace}[name].startswith(_HIGH_RISK_RULE)
    custom = resolve_reviewer(inputs, ladder=((REVIEW_CANDIDATES[name],),))
    assert custom.selected is None
    assert custom.trace[0].status == "excluded" and custom.trace[0].reason.startswith(_HIGH_RISK_RULE)
    medium = evaluate_candidate(REVIEW_CANDIDATES[name], replace(inputs, risk="medium"))
    assert medium.reason is None or not medium.reason.startswith(_HIGH_RISK_RULE)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_high_risk_opus_pin_is_still_admitted(profile):
    inputs = ResolverInputs(
        author_model=CURRENT_SOL,
        review_profile=profile,
        domain=profile,
        risk="high",
        pinned_candidate=CURRENT_OPUS,
        pressure_override_reason="pressure probe", claude_account=HOST_ACCOUNT,
    )
    assert resolve_reviewer(inputs).selected.name == CURRENT_OPUS


@pytest.mark.usefixtures('configured_roots')
def test_advisory_resolution_is_outside_the_formal_high_risk_rule():
    inputs = ResolverInputs(author_model=CURRENT_SOL, risk="high", formal_review=False, claude_account=HOST_ACCOUNT)
    assert not (evaluate_candidate(OUTSIDE_HIGH_RISK, inputs).reason or "").startswith(_HIGH_RISK_RULE)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("risk", ["low", "medium", "high"])
@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("launcher_path", ["lu_machinery/dispatch.py", "scripts/delegate.py"])
def test_security_diff_has_critical_floor_before_ladder_selection(risk, profile, launcher_path):
    inputs = ResolverInputs(
        author_model=CURRENT_SOL,
        risk=risk,
        review_profile=profile,
        changed_paths=(launcher_path,),
        owned_paths=("site/src/app.ts",), claude_account=HOST_ACCOUNT,
    )
    result = resolve_reviewer(inputs)
    assert result.resolved_risk == "critical"
    assert result.selected.concrete_model == CURRENT_OPUS
    assert "critical_review" in REVIEW_CANDIDATES[result.selected.name].model_roles
    assert {entry.name for entry in result.trace} == {
        candidate.name for rung in REVIEW_LADDERS["critical"] for candidate in rung
    }
    assert inputs.risk == risk  # Caller input is immutable.


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("risk", ["low", "medium", "high"])
@pytest.mark.parametrize("candidate", [PRACTICAL_CLAUDE])
@pytest.mark.parametrize("launcher_path", ["lu_machinery/dispatch.py", "scripts/delegate.py"])
def test_security_floor_cannot_be_bypassed_by_pin_custom_ladder_or_direct_evaluation(risk, candidate, launcher_path):
    inputs = ResolverInputs(author_model=CURRENT_SOL, risk=risk, changed_paths=(launcher_path,), claude_account=HOST_ACCOUNT)
    direct = evaluate_candidate(candidate, inputs)
    assert direct.status == "excluded" and direct.reason
    custom = resolve_reviewer(inputs, ladder=((candidate,),))
    assert custom.resolved_risk == "critical"
    assert custom.selected is None and custom.fail_closed_reason
    assert custom.trace[0].reason
    pinned = resolve_reviewer(replace(inputs, pinned_candidate=candidate.name, pressure_override_reason="bypass probe"))
    assert pinned.resolved_risk == "critical"
    assert pinned.selected is None and pinned.fail_closed_reason


@pytest.mark.usefixtures("neon_code_review_on")
@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_critical_ladder_admits_neon_for_non_google_authors_and_excludes_google_authors(profile):
    """CTO-approved NEON-SOLTIER-1120 defect class: Neon blocked on critical/security/infra or admitted same-family."""
    critical_names = [candidate.name for rung in REVIEW_LADDERS["critical"] for candidate in rung]
    high_names = [candidate.name for rung in REVIEW_LADDERS["high"] for candidate in rung]
    assert critical_names == high_names
    assert high_names == [
        "openai_frontier_b",
        "openai_frontier",
        "openai_astra_reviewer_b",
        "openai_astra_reviewer",
        CURRENT_OPUS,
        "gemini-4-neon-high",
        "grok-4.7-native",
    ]
    # Non-Google authors: Sol/Opus stay primary when healthy, and Neon fills critical/security when they are down.
    anthropic_down = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_OPUS,
            review_profile=profile,
            risk="low",
            changed_paths=("lu_machinery/dispatcher/admission.py",),
            routing_snapshot={"codex": "unhealthy"},
            claude_account=HOST_ACCOUNT,
        )
    )
    assert anthropic_down.resolved_risk == "critical"
    assert anthropic_down.selected is not None and anthropic_down.selected.name == "gemini-4-neon-high"

    openai_claude_excluded = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_SOL,
            review_profile=profile,
            risk="critical",
            subject_seats=frozenset({"claude"}),
            claude_account=HOST_ACCOUNT,
        )
    )
    assert openai_claude_excluded.resolved_risk == "critical"
    assert openai_claude_excluded.selected is not None and openai_claude_excluded.selected.name == "gemini-4-neon-high"

    # Google author: Neon is still excluded as same-family.
    google_author = resolve_reviewer(
        ResolverInputs(
            author_model="gemini-4-neon-high",
            review_profile=profile,
            risk="critical",
            claude_account=HOST_ACCOUNT,
        )
    )
    assert google_author.selected is not None and google_author.selected.family != "google"
    neon_rows = [entry for entry in google_author.trace if entry.name == "gemini-4-neon-high"]
    assert len(neon_rows) == 1 and neon_rows[0].status == "excluded"
    assert "same family as author" in (neon_rows[0].reason or "")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("launcher_path", ["lu_machinery/dispatch.py", "scripts/delegate.py"])
def test_changed_paths_take_precedence_over_security_owned_paths(launcher_path):
    inputs = ResolverInputs(
        author_model=CURRENT_SOL, risk="low", changed_paths=("site/src/app.ts",), owned_paths=(launcher_path,), claude_account=HOST_ACCOUNT
    )
    assert resolve_reviewer(inputs).resolved_risk == "low"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("launcher_path", ["lu_machinery/dispatch.py", "scripts/delegate.py"])
def test_security_qualified_reviewer_unavailable_refuses_without_downgrade(launcher_path):
    result = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_SOL,
            risk="low",
            changed_paths=(launcher_path,),
            routing_snapshot={"claude": "unhealthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy", "grok": "unhealthy", "cursor": "unhealthy"}, claude_account=HOST_ACCOUNT,
        )
    )
    assert result.resolved_risk == "critical"
    assert result.selected is None and result.fail_closed_reason
    assert all(entry.reason for entry in result.trace)


@pytest.mark.usefixtures("neon_code_review_on")
@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("launcher_path", ["lu_machinery/dispatch.py", "scripts/delegate.py"])
def test_security_subject_seat_exclusion_still_binds(launcher_path):
    result = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_SOL,
            risk="low",
            changed_paths=(launcher_path,),
            subject_seats=frozenset({"claude"}), claude_account=HOST_ACCOUNT,
        )
    )
    assert result.resolved_risk == "critical"
    # NEON-SOLTIER-1120: Claude remains excluded by subject seat; Neon fills critical review.
    assert result.selected is not None and result.selected.name == "gemini-4-neon-high"
    assert all(entry.status == "excluded" for entry in result.trace if entry.family == "anthropic")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
def test_ordinary_paths_preserve_resolution(risk):
    inputs = ResolverInputs(author_model=CURRENT_SOL, risk=risk, claude_account=HOST_ACCOUNT)
    assert resolve_reviewer(inputs) == resolve_reviewer(replace(inputs, changed_paths=("site/src/app.ts",)))


_REAL_RATE_LIMIT_READER = credit_lane.read_recent_rate_limits


_FRESH_PROBE = {"freshness": "fresh", "age_s": 60.0}


def _credit_codex(credit: dict | None, *, diagnostics: dict | None = None, **overrides) -> dict:
    """A near-cap, healthy Codex routing-budget record with a fresh probe, publishing ``credit``.

    The record carries the inputs the producer computed ``credit`` from (remaining
    allowance, raw balance and its fetch time): relief is re-decided from them (#9740).
    """
    evidence = credit.get("evidence") if isinstance(credit, dict) else None
    fetched = (evidence or {}).get("credit_fetched_at") or (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    record = {
        "status": "near_cap",
        "health": {"healthy": True},
        "remaining_pct": 1.0,
        "credit_balance": 62500.0,
        "fetched_at": fetched,
        **_FRESH_PROBE,
        **overrides,
    }
    if credit is not None:
        record["credit"] = credit
    snapshot: dict = {"agents": {"codex": record}, "diagnostics": {"stale": False}}
    if diagnostics is not None:
        snapshot["diagnostics"] = diagnostics
    return snapshot


def _published_credit(*, fetched_at: datetime | None = None, balance: float = 62500.0) -> dict:
    """The credit field routing-budget publishes, computed by credit_lane itself (conftest: no rate limits)."""
    now = datetime.now(UTC)
    fetched = (fetched_at or now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    info = {
        "remaining_pct": 1.0,
        "freshness": "fresh",
        "age_s": 60.0,
        "credit_balance": balance,
        "codexbar": {"weekly_remaining_pct": 1.0, "freshness": "fresh", "age_s": 60.0, "fetched_at": fetched},
    }
    return credit_lane.lane_credit_state("codex", info, credit_lane.load_policy(), now=now)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    ("balance", "state"),
    [(62500.0, credit_lane.CREDIT_BALANCE_PRESENT), (0.0, credit_lane.CREDITS_EXHAUSTED)],
    ids=["credit-relief", "credits-exhausted-with-positive-plan"],
)
def test_near_cap_codex_does_not_require_credit_relief(balance, state):
    credit = _published_credit(balance=balance)
    assert credit["state"] == state
    snapshot = _credit_codex(credit, credit_balance=balance)
    inputs = ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible"
    assert result.health == "healthy"
    assert result.credit is None
    assert resolve_reviewer(inputs).selected.name == "openai_frontier"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "credit",
    [
        None,
        {"state": credit_lane.CREDIT_USE_UNCONFIRMED, "reason": "recent rate limit"},
        {"state": credit_lane.CREDITS_UNVERIFIED, "reason": "credit probe freshness=stale"},
        {"state": credit_lane.CREDITS_EXHAUSTED, "reason": "credit balance 0"},
        {"state": credit_lane.POLICY_ERROR, "reason": "credit-lane policy unreadable"},
        {"state": credit_lane.PLAN_UNKNOWN, "reason": "plan allowance unknown"},
        {"state": credit_lane.NOT_CONFIGURED},
    ],
    ids=[
        "no-credit-field",
        "use-unconfirmed",
        "unverified",
        "exhausted",
        "policy-error",
        "plan-unknown",
        "not-configured",
    ],
)
def test_near_cap_without_usable_credits_still_admits_sol(credit):
    inputs = ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot=_credit_codex(credit), claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible"
    assert result.credit is None


@pytest.mark.usefixtures('configured_roots')
def test_flat_near_cap_map_without_allowance_stays_unknown():
    inputs = ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot={"codex": "near_cap"}, claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible" and result.health is None and result.credit is None


@pytest.mark.usefixtures('configured_roots')
def test_stale_published_credit_balance_does_not_exclude_sol():
    stale = _published_credit(fetched_at=datetime.now(UTC) - timedelta(minutes=1))
    stale["evidence"]["credit_fetched_at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    inputs = ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot=_credit_codex(stale), claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible"
    assert result.credit is None


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    ("record", "diagnostics", "why"),
    [
        ({"freshness": "stale_last_good"}, None, "credit probe freshness=stale_last_good"),
        ({"stale": True}, None, "credit probe freshness=fresh"),
        ({"freshness": None, "age_s": None}, None, "credit probe freshness=missing"),
        ({}, {"stale": True}, "routing-budget snapshot is stale"),
    ],
    ids=["stale-probe", "stale-flag", "missing-freshness", "stale-snapshot"],
)
def test_published_credit_relief_is_rechecked_against_the_full_record(record, diagnostics, why):
    """#9740 F6: a published ``credit_balance_present`` leaf never outlives contradictory probe evidence."""
    snapshot = _credit_codex(_published_credit(), diagnostics=diagnostics, **record)
    result = evaluate_candidate(
        OPENAI_FRONTIER, ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    )
    assert result.status == "eligible" and result.credit is None
    # Credit relief itself remains fail-closed, even when stale allowance is advisory.
    relief = credit_lane.published_credit_relief(
        "codex",
        snapshot["agents"]["codex"]["credit"],
        CURRENT_SOL,
        record=snapshot["agents"]["codex"],
        snapshot_stale=bool((diagnostics or {}).get("stale")),
    )
    assert relief["state"] == credit_lane.CREDITS_UNVERIFIED


@pytest.mark.usefixtures('configured_roots')
def test_credit_balance_never_relaxes_hard_health_exclusion():
    snapshot = _credit_codex(_published_credit(), health={"healthy": False})
    result = evaluate_candidate(
        OPENAI_FRONTIER, ResolverInputs(author_model=CURRENT_OPUS, routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    )
    assert result.status == "excluded"
    assert result.reason == "lane health is unhealthy — route is operationally unavailable"


@pytest.mark.usefixtures('configured_roots')
def test_review_ignores_credit_period_model_allowlist(monkeypatch):
    policy = credit_lane.load_policy()
    monkeypatch.setattr(
        credit_lane, "load_policy", lambda path=None: replace(policy, allowed_models={"codex": ("gpt-6-luna",)})
    )
    inputs = ResolverInputs(
        author_model=CURRENT_OPUS, risk="high", routing_snapshot=_credit_codex(_published_credit()), claude_account=HOST_ACCOUNT
    )
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible"
    assert result.credit is None


@pytest.mark.usefixtures('configured_roots')
def test_review_ranks_by_load_regardless_of_credit_balance(practical_astra):
    claude = PRACTICAL_CLAUDE
    inputs = ResolverInputs(author_model="grok-4.7", exact_head="d" * 40, requested_role="implementation", claude_account=HOST_ACCOUNT)
    ladder = ((PRACTICAL_ASTRA, claude),)
    # The lighter-loaded Codex seat wins with or without credit evidence.
    light_codex = {"completed_input_bytes": 0, "active_reserved_input_bytes": 0}
    busy_claude = {"completed_input_bytes": 900, "active_reserved_input_bytes": 0}
    plain = {"agents": {"codex": {"scheduler": light_codex}, "claude": {"scheduler": busy_claude}}}
    assert resolve_reviewer(inputs, ladder=ladder, runtime_state=plain).selected.name == "synthetic-practical-astra"

    credit_backed = {
        "diagnostics": {"stale": False},
        "agents": {
            "codex": {**_credit_codex(_published_credit())["agents"]["codex"], "scheduler": light_codex},
            "claude": {"status": "healthy", "scheduler": busy_claude},
        },
    }
    resolution = resolve_reviewer(inputs, ladder=ladder, runtime_state=credit_backed)
    assert resolution.selected.name == "synthetic-practical-astra"
    assert next(item for item in resolution.trace if item.name == PRACTICAL_CLAUDE.name).status == "eligible"

    # Claude cap protection still excludes its near-cap seat.
    only_credit = {
        "diagnostics": {"stale": False},
        "agents": {
            "codex": _credit_codex(_published_credit())["agents"]["codex"],
            "claude": {"status": "near_cap", "remaining_pct": 5},
        },
    }
    resolution = resolve_reviewer(inputs, ladder=ladder, runtime_state=only_credit)
    assert resolution.selected.name == "synthetic-practical-astra"
    assert resolution.selected.credit is None
    assert credit_lane.DRAW_NOT_VERIFIED not in (resolution.substitution_note or "")


def _shared_rate_limit(monkeypatch, tmp_path, *, at: datetime) -> None:
    """One codex ``rate_limited`` record at ``at`` in a simulated shared runtime log, read by the real reader."""
    from lu_machinery.agent_runtime import usage

    usage._reset_rate_limit_cache_for_tests()
    monkeypatch.setattr(usage, "_usage_dir", lambda: tmp_path)
    monkeypatch.setattr(credit_lane, "read_recent_rate_limits", _REAL_RATE_LIMIT_READER)
    stamp = at.astimezone(UTC)
    (tmp_path / f"usage_codex-delegate_{stamp:%Y-%m-%d}.jsonl").write_text(
        json.dumps({"ts": stamp.isoformat().replace("+00:00", "Z"), "outcome": "rate_limited"}) + "\n",
        encoding="utf-8",
    )


@pytest.mark.usefixtures('configured_roots')
def test_historical_rate_limit_does_not_exclude_review_without_operational_failure(monkeypatch, tmp_path):
    credit = _published_credit()  # published while the lane had no rate limit
    assert credit["state"] == credit_lane.CREDIT_BALANCE_PRESENT
    _shared_rate_limit(monkeypatch, tmp_path, at=datetime.now(UTC) - timedelta(minutes=10))
    inputs = ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot=_credit_codex(credit), claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible"
    assert result.credit is None


@pytest.mark.usefixtures('configured_roots')
def test_unreadable_credit_evidence_does_not_exclude_review(monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("usage dir unreadable")

    credit = _published_credit()
    monkeypatch.setattr(credit_lane, "read_recent_rate_limits", broken)
    inputs = ResolverInputs(author_model=CURRENT_OPUS, risk="high", routing_snapshot=_credit_codex(credit), claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(OPENAI_FRONTIER, inputs)
    assert result.status == "eligible"
    assert result.credit is None


def _complete(families, *, risk="medium", author_model="", author_family=None, paths=("docs/a.md",)):
    from lu_machinery.review.reviewer_resolver import ResolverInputs
    from lu_machinery.review.reviewer_resolver import resolve_reviewer

    return resolve_reviewer(
        ResolverInputs(
            author_model=author_model,
            author_family=author_family,
            author_families=frozenset(families),
            risk=risk,
            changed_paths=paths,
            owned_paths=paths, claude_account=HOST_ACCOUNT,
        )
    )


@pytest.mark.usefixtures("neon_code_review_on")
@pytest.mark.usefixtures('configured_roots')
def test_complete_author_set_excludes_every_member_not_only_the_latest():
    from lu_machinery.review.reviewer_resolver import ResolverInputs
    from lu_machinery.review.reviewer_resolver import resolve_reviewer

    latest_only = resolve_reviewer(
        ResolverInputs(author_model=CURRENT_SOL, risk="medium", changed_paths=("docs/a.md",), claude_account=HOST_ACCOUNT)
    )
    complete_inputs = ResolverInputs(
        author_model=CURRENT_SOL, author_families=frozenset({"anthropic", "openai"}),
        author_commits=(("a" * 40, "anthropic"), ("b" * 40, "openai")),
        risk="medium", changed_paths=("docs/a.md",), claude_account=HOST_ACCOUNT,
    )
    complete = resolve_reviewer(complete_inputs)

    assert latest_only.selected.family == "anthropic"
    assert complete.selected is not None and complete.selected.family == "google"
    assert complete.quorum == () and complete.review_scopes == ()
    assert {entry.family for entry in complete.trace if entry.status in {"excluded", "advisory_only"}} >= {"anthropic", "openai"}
    assert all(entry.status in {"excluded", "advisory_only"} for entry in complete.trace if entry.family in {"anthropic", "openai"})
    fallback = resolve_reviewer(replace(complete_inputs, subject_families=frozenset({"google", "xai"})))
    assert fallback.selected is None and {seat.family for seat in fallback.quorum} == {"anthropic", "openai"}
    assert {scope.reviewer_family: scope.commits for scope in fallback.review_scopes} == {
        "anthropic": ("b" * 40,), "openai": ("a" * 40,),
    }
    # NEON-SOLTIER-1120: Neon covers critical when Anthropic, OpenAI and xAI authored the branch; adding Google leaves none.
    assert _complete({"anthropic", "openai", "xai"}, risk="critical").selected.name == "gemini-4-neon-high"
    assert _complete({"anthropic", "openai", "xai", "google"}, risk="critical").selected is None


@pytest.mark.usefixtures('configured_roots')
def test_single_author_fields_add_to_the_complete_set_and_never_shrink_it():
    # The single field names a family outside the set; both stay excluded.
    resolution = _complete({"anthropic", "xai", "google"}, author_model=CURRENT_SOL, risk="critical")
    assert resolution.selected is None and resolution.fail_closed_reason is None
    # An explicit override cannot replace the set either.
    overridden = _complete(
        {"openai", "xai", "google"}, author_model=CURRENT_OPUS, author_family="anthropic", risk="critical"
    )
    assert overridden.selected is None


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "families,author_model",
    [({"anthropic", "ambiguous"}, ""), ({"anthropic"}, "cursor")],
)
def test_complete_set_with_an_unresolved_member_fails_closed(families, author_model):
    from lu_machinery.review.reviewer_resolver import ResolverInputs
    from lu_machinery.review.reviewer_resolver import evaluate_candidate

    resolution = _complete(families, author_model=author_model)
    assert resolution.selected is None and "holds an unresolved family" in resolution.fail_closed_reason
    inputs = ResolverInputs(author_model=author_model, author_families=frozenset(families), risk="medium", claude_account=HOST_ACCOUNT)
    assert evaluate_candidate(OPENAI_FRONTIER, inputs).status == "excluded"


@pytest.mark.usefixtures('configured_roots')
def test_cursor_auto_member_keeps_cursor_transport_restrictions():
    resolution = _complete({"openai", "cursor"})
    # No reviewer shares the Cursor harness since #2133; every family of the complete set stays excluded.
    assert not [entry for entry in resolution.trace if entry.transport == "cursor"]
    assert resolution.selected.family not in {"openai", "cursor"}


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("candidate", [REVIEW_CANDIDATES[CURRENT_OPUS], OPENAI_FRONTIER])
@pytest.mark.parametrize("author_model", ["", "unmapped"])
def test_unknown_committed_author_accepts_any_qualified_known_family(candidate, author_model):
    inputs = ResolverInputs(author_model=author_model, author_families=frozenset({"unknown"}), risk="medium", claude_account=HOST_ACCOUNT)
    assert evaluate_candidate(candidate, inputs).status == "eligible"
    selected = resolve_reviewer(inputs, ladder=((candidate,),)).selected
    assert (selected.name, selected.family, selected.concrete_model) == (
        candidate.name,
        candidate.family,
        candidate.concrete_model,
    )


@pytest.mark.usefixtures('configured_roots')
def test_unknown_committed_author_does_not_hide_known_author_exclusions():
    resolution = _complete({"unknown", "anthropic"})
    assert resolution.selected.family != "anthropic"
    assert (
        evaluate_candidate(
            PRACTICAL_CLAUDE, ResolverInputs(author_model="", author_families=frozenset({"unknown", "anthropic"}), claude_account=HOST_ACCOUNT)
        ).status
        == "excluded"
    )


@pytest.mark.usefixtures('configured_roots')
def test_unknown_committed_author_does_not_hide_incoming_cursor_family():
    inputs = ResolverInputs(author_model="cursor:auto", author_families=frozenset({"unknown", "cursor"}), claude_account=HOST_ACCOUNT)
    alone = ResolverInputs(author_model="cursor:auto", claude_account=HOST_ACCOUNT)
    # The unknown member neither hides nor widens the Cursor member's exclusions.
    for candidate in REVIEW_CANDIDATES.values():
        assert evaluate_candidate(candidate, inputs).status == evaluate_candidate(candidate, alone).status
    selected = resolve_reviewer(inputs).selected
    assert selected is not None and selected.family != "cursor"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("authors", [{"unknown"}, {"anthropic"}])
def test_unknown_reviewer_family_is_always_refused(authors):
    candidate = replace(OPENAI_FRONTIER, family="unknown")
    inputs = ResolverInputs(author_model="", author_families=frozenset(authors), claude_account=HOST_ACCOUNT)
    result = evaluate_candidate(candidate, inputs)
    assert result.status == "excluded" and "reviewer family unknown" in result.reason
    assert resolve_reviewer(inputs, ladder=((candidate,),)).selected is None


@pytest.mark.usefixtures('configured_roots')
def test_empty_complete_set_keeps_single_author_selection_identical():
    from lu_machinery.review.reviewer_resolver import ResolverInputs
    from lu_machinery.review.reviewer_resolver import resolve_reviewer

    single = ResolverInputs(author_model=CURRENT_OPUS, risk="high", changed_paths=("docs/a.md",), claude_account=HOST_ACCOUNT)
    assert resolve_reviewer(single) == resolve_reviewer(replace(single, author_families=frozenset()))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("candidate", [PRACTICAL_CLAUDE, OPENAI_FRONTIER])
def test_cursor_author_accepts_each_other_qualified_family(candidate):
    inputs = ResolverInputs(author_model="cursor:auto", risk="medium", claude_account=HOST_ACCOUNT)
    assert evaluate_candidate(candidate, inputs).status == "eligible"


@pytest.mark.usefixtures('configured_roots')
def test_cursor_family_reviewer_cannot_certify_cursor_author():
    candidate = replace(OPENAI_FRONTIER, family="cursor")
    assert evaluate_candidate(candidate, ResolverInputs(author_model="cursor:auto", claude_account=HOST_ACCOUNT)).status == "excluded"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    "case",
    ["a-prepaid-credits", "a-no-credits-fallback-b", "b-prepaid-credits-a-plan-wins"],
)
def test_codex_a_prepaid_credits_selects_sub_over_b_sub_and_falls_back_without_credits(monkeypatch, case):
    """Defect class (#2552 AC-01, F4): credit-backed Codex account a at 0% weekly is dropped or outranked
    by plan-backed account b, or omits ``--codex-account sub``; without verified credits on account a,
    selection falls back to account b (``--codex-account b-sub``); conversely, when account a has plan
    allowance and account b is only credit-backed, account a's included plan wins over account b's credits."""
    now = datetime.now(UTC)
    fetched = (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        credit_lane,
        "read_recent_rate_limits",
        lambda *_a, **_k: {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}},
    )

    def credit_row(label: str, *, remaining: float, balance: float) -> dict:
        if remaining > 0:
            credit_block = {"state": credit_lane.PLAN_HEALTHY, "allowlist_applies": False}
        elif balance > 0:
            credit_block = {
                "state": credit_lane.CREDIT_BALANCE_PRESENT,
                "allowlist_applies": True,
                "allowed_models": [CURRENT_SOL, "gpt-6-luna"],
                "credit_balance": balance,
                "plan_remaining_pct": 0.0,
                "evidence": {"credit_balance": balance, "credit_fetched_at": fetched, "rate_limited_count": 0},
            }
        else:
            credit_block = {
                "state": credit_lane.CREDITS_EXHAUSTED,
                "allowlist_applies": False,
                "allowed_models": [CURRENT_SOL, "gpt-6-luna"],
                "credit_balance": 0.0,
                "plan_remaining_pct": 0.0,
                "evidence": {"credit_balance": 0.0, "credit_fetched_at": fetched, "rate_limited_count": 0},
            }
        return {
            "codex_account": label,
            "status": "cool" if remaining > 0 else "near_cap",
            "status_source": "weekly_pace",
            "freshness": "fresh",
            "stale": False,
            "age_s": 30.0,
            "remaining_pct": remaining,
            "credit_balance": balance,
            "health": {"healthy": True, "formal_review_healthy": True},
            "codexbar": {
                "fetched_at": fetched,
                "freshness": "fresh",
                "stale": False,
                "age_s": 30.0,
                "weekly_remaining_pct": remaining,
                "secondary_remaining_pct": remaining,
                "credit_balance": balance,
            },
            "credit": credit_block,
        }

    if case == "a-prepaid-credits":
        a_row = credit_row("sub", remaining=0.0, balance=48264.1)
        b_row = credit_row("b-sub", remaining=33.0, balance=0.0)
    elif case == "a-no-credits-fallback-b":
        a_row = credit_row("sub", remaining=0.0, balance=0.0)
        b_row = credit_row("b-sub", remaining=33.0, balance=0.0)
    else:
        a_row = credit_row("sub", remaining=33.0, balance=0.0)
        b_row = credit_row("b-sub", remaining=0.0, balance=48264.1)

    snapshot = {
        "diagnostics": {"stale": False, "data_age_s": 30.0, "stale_threshold_s": 900},
        "agents": {"codex": a_row},
        "codex_accounts": {"codex:a": a_row, "codex:b": b_row},
    }
    inputs = ResolverInputs(
        author_model=CURRENT_OPUS,
        review_profile="infra",
        risk="critical",
        domain="infra",
        routing_snapshot=snapshot,
        claude_account=HOST_ACCOUNT,
    )
    ladder = ((REVIEW_CANDIDATES["openai_frontier_b"], REVIEW_CANDIDATES["openai_frontier"]),)
    resolution = resolve_reviewer(inputs, ladder=ladder)
    assert resolution.selected is not None
    if case == "a-prepaid-credits":
        assert resolution.selected.name == "openai_frontier"
        assert resolution.selected.quota_bucket == "codex:a"
        assert "--codex-account sub" in resolution.selected.invocation
        assert resolution.selected.credit is not None
        assert resolution.selected.credit["state"] == credit_lane.CREDIT_BALANCE_PRESENT
    elif case == "a-no-credits-fallback-b":
        assert resolution.selected.name == "openai_frontier_b"
        assert resolution.selected.quota_bucket == "codex:b"
        assert "--codex-account b-sub" in resolution.selected.invocation
        a_trace = next(entry for entry in resolution.trace if entry.name == "openai_frontier")
        assert a_trace.status == "excluded"
    else:
        assert resolution.selected.name == "openai_frontier"
        assert resolution.selected.quota_bucket == "codex:a"
        assert "--codex-account sub" in resolution.selected.invocation
        assert resolution.selected.credit is None


# The xAI seat's whole-ladder contracts hold once its one catalog switch is on (#2133); the shipped,
# switched-off catalog is pinned by the frozen receipts in test_model_catalog_roles.py.
pytestmark = pytest.mark.usefixtures("grok_review_on")
