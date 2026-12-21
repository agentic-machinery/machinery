"""Seat/role schema, transport provenance and frozen-routing equivalence."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from copy import deepcopy
from functools import partial

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.fleet import credit_lane
from lu_machinery.review.model_catalog import (
    ModelCatalogError,
    canonical_model_id,
    load_model_catalog,
    resolve_role,
    retired_model_refusal,
    validate_catalog,
)
from lu_machinery.review.reviewer_resolver import (
    REVIEW_CANDIDATES,
    ResolverInputs,
    evaluate_candidate,
    resolve_reviewer,
)
from lu_machinery.review.role_resolution import expanded_legacy_view
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_sol
from tests.review.conftest import _replace_review_candidate
from tests.review.test_model_catalog import (
    CURRENT_BASELINE as APPROVED_BASELINE,
)
from tests.review.test_model_catalog import (
    CURRENT_BASELINE as BASELINE,
)
from tests.review.test_model_catalog import (
    CURRENT_CATALOG_REVIEW_DATE,
    FIXED_NOW,
    approved_dispatcher_spelling,
    assert_frozen_surfaces,
    encode,
    observed,
    with_advisory_roles,
    without_advisory_roles,
)
from tests.review.test_model_catalog import (
    CURRENT_INPUTS as APPROVED_INPUTS,
)

CURRENT_SOL = current_sol()






@pytest.fixture
def catalog():
    return deepcopy(load_model_catalog())


def test_v1_without_extension_and_v11_with_extension_are_accepted(catalog):
    assert without_advisory_roles(validate_catalog(with_advisory_roles(BASELINE["catalog"]))) == BASELINE["catalog"]
    catalog["schema_version"] = "model-catalog.v1.1"
    assert validate_catalog(catalog)["schema_version"] == "model-catalog.v1.1"
    assert_frozen_surfaces({"catalog": expanded_legacy_view(catalog)}, surfaces=("catalog",))


def test_expansion_is_independent_and_does_not_mutate_catalog(catalog):
    before = deepcopy(catalog)
    expanded = expanded_legacy_view(catalog)
    assert_frozen_surfaces({"catalog": expanded}, surfaces=("catalog",))
    expanded["models"][CURRENT_SOL]["roles"].clear()
    assert catalog == before
    assert without_advisory_roles(expanded_legacy_view(with_advisory_roles(BASELINE["catalog"]))) == BASELINE["catalog"]


def test_roles_and_identity_aliases_remain_distinct():
    assert canonical_model_id("bounded_advisor") is None
    assert canonical_model_id("anthropic_authority") is None
    assert canonical_model_id("claude-opus-5-6[1m]") == "claude-opus-5-6"
    with pytest.raises(ModelCatalogError, match="unknown routing role"):
        resolve_role(CURRENT_SOL, purpose="inspect")
    with pytest.raises(ModelCatalogError, match="stable routing role"):
        resolve_role([], purpose="inspect")


def test_authorities_have_one_native_holder_per_family():
    # D-129 (#10464): no Claude model reviews or holds authority through Cursor.
    # #2391 / #2542 (ASTRA63-COUNCIL-1211): three-member council — OpenAI (gpt-6.3-astra),
    # Anthropic (claude-opus-5-6), and Google (gemini-4-neon).
    result = resolve_role("designated_authorities", purpose="inspect")
    assert [(row.model_id, row.family, row.transport) for row in result.candidates] == [
        ("gpt-6.3-astra", "openai", "native_codex"),
        ("gpt-6.3-astra", "openai", "native_codex"),
        ("claude-opus-5-6", "anthropic", "native_claude"),
        ("claude-opus-5-6", "anthropic", "agy"),
        ("gemini-4-neon", "google", "agy"),
        ("gemini-4-neon", "google", "agy"),
    ]
    assert [row.route_name for row in result.candidates if row.family == "openai"] == ["native_b", "native"]
    assert all(row.decision_reference and row.qualification_reference is None for row in result.candidates)
    # Excluding any council member's author family must still leave the other two independent families eligible.
    for excluded_family, expected_families in (
        ("openai", {"anthropic", "google"}),
        ("anthropic", {"openai", "google"}),
        ("google", {"openai", "anthropic"}),
    ):
        scoped = resolve_role(
            "designated_authorities", purpose="inspect", context={"excluded_families": [excluded_family]}
        )
        eligible_families = {row.family for row in scoped.candidates if not row.exclusion_reasons}
        assert eligible_families == expected_families, excluded_family


def test_astra63_advisor_and_council_fallback_resolves_to_latest_sol_never_astra62(catalog, tmp_path, monkeypatch):
    """Defect class (#2542, C-10673): gpt-6.3-astra advisor/council fallback resolving to gpt-6.2-astra or nothing,
    or skipping a healthy gpt-6.3-astra seat."""
    import os

    fake_python = tmp_path / "fake-python"
    fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(fake_python, 0o700)
    monkeypatch.delenv("LEARN_UKRAINIAN_PYTHON", raising=False)
    monkeypatch.setenv("LU_PYTHON", str(fake_python))

    # Explicit catalog routing data pins fallback to openai_frontier (latest Sol), never gpt-6.2-astra.
    assert catalog["seats"]["openai_advisor"]["fallback_seat"] == "openai_frontier"
    assert catalog["seats"]["openai_frontier"]["model_id"] == CURRENT_SOL
    assert catalog["budget_substitution_models"]["codex"]["gpt-6.3-astra"] == CURRENT_SOL
    assert catalog["budget_substitution_models"]["codex"]["gpt-6.3-astra"] != "gpt-6.2-astra"

    # Healthy or partially healthy Astra 6.3 must NEVER be skipped in favour of its fallback.
    for role in ("designated_authorities", "openai_advisor"):
        for health in (
            None,
            {"gpt-6.3-astra": "healthy", "codex:b": "healthy"},
            {"codex:b": "unhealthy", "codex:a": "healthy"},
        ):
            res = resolve_role(role, catalog=catalog, purpose="launch", health=health)
            openai_rows = [row for row in res.candidates if row.family == "openai"]
            assert [row.model_id for row in openai_rows] == ["gpt-6.3-astra", "gpt-6.3-astra"], (role, health)
            assert "gpt-6.2-astra" not in {row.model_id for row in res.candidates}

    # Unavailability via non-entitlement, unhealthiness, or capacity depletion falls back to gpt-6.2-sol @ high.
    for role in ("designated_authorities", "openai_advisor"):
        # 1. Not entitled on account
        not_entitled = resolve_role(
            role, catalog=catalog, purpose="launch", context={"unavailable_models": ["gpt-6.3-astra"]}
        )
        openai_primary = [row for row in not_entitled.candidates if row.seat == "openai_advisor"]
        assert openai_primary and all("model_unavailable" in row.exclusion_reasons for row in openai_primary)
        eligible_openai = [row for row in not_entitled.candidates if row.family == "openai" and not row.exclusion_reasons]
        assert [(row.seat, row.route_name, row.model_id, row.effort) for row in eligible_openai] == [
            ("openai_frontier", "native_b", CURRENT_SOL, "high"),
            ("openai_frontier", "native", CURRENT_SOL, "high"),
        ]
        assert all(row.argv[row.argv.index("--model") + 1] == CURRENT_SOL for row in eligible_openai)
        assert "gpt-6.2-astra" not in {row.model_id for row in not_entitled.candidates}
        if role == "designated_authorities":
            assert [row.model_id for row in not_entitled.candidates if row.family == "anthropic"] == [
                "claude-opus-5-6",
                "claude-opus-5-6",
            ]

        # 2. Unhealthy or out of capacity (near_cap / hot)
        for snap, expected_health, expected_excl in (
            ({"gpt-6.3-astra": "unhealthy", "codex:b": "healthy"}, "unhealthy", "route_unhealthy"),
            ({"gpt-6.3-astra": "need_login", "codex:b": "healthy"}, "unhealthy", "route_unhealthy"),
            ({"gpt-6.3-astra": "near_cap", "codex:b": "healthy"}, "near_cap", "route_near_cap"),
            (
                {"agents": {"gpt-6.3-astra": {"status": "hot"}}, "codex_accounts": {"codex:b": {"status": "cool"}}},
                "near_cap",
                "route_near_cap",
            ),
            # F1: degraded_telemetry on account a must NOT erase a confirmed hot/near_cap model limit.
            (
                {
                    "agents": {
                        "gpt-6.3-astra": {"status": "hot"},
                        "codex": {"status": "unavailable", "health": {"healthy": True}},
                    },
                    "codex_accounts": {"codex:b": {"status": "cool"}},
                },
                "near_cap",
                "route_near_cap",
            ),
        ):
            res = resolve_role(role, catalog=catalog, purpose="launch", health=snap)
            primary_rows = [row for row in res.candidates if row.seat == "openai_advisor"]
            fallback_rows = [row for row in res.candidates if row.seat == "openai_frontier"]
            assert len(primary_rows) == 2 and all(row.health == expected_health for row in primary_rows)
            assert all(expected_excl in row.exclusion_reasons for row in primary_rows)
            assert [(row.route_name, row.model_id, row.effort) for row in fallback_rows] == [
                ("native_b", CURRENT_SOL, "high"),
                ("native", CURRENT_SOL, "high"),
            ]
            assert fallback_rows[0].health == "healthy" and fallback_rows[0].health_rank == 0
            assert fallback_rows[0].exclusion_reasons == ()
            assert fallback_rows[0].health_rank < primary_rows[0].health_rank
            assert "gpt-6.2-astra" not in {row.model_id for row in res.candidates}

    # Both Astra 6.3 and Sol 6.2 unavailable fails closed to zero eligible OpenAI routes (never gpt-6.2-astra).
    both_down = resolve_role(
        "openai_advisor",
        catalog=catalog,
        purpose="launch",
        context={"unavailable_models": ["gpt-6.3-astra", CURRENT_SOL]},
    )
    assert [row for row in both_down.candidates if not row.exclusion_reasons] == []
    assert "gpt-6.2-astra" not in {row.model_id for row in both_down.candidates}

    # F3: both Codex subscriptions hot or unhealthy leaves zero eligible OpenAI routes (health-driven fail closed),
    # while unrelated roles (bounded_advisor) preserve observation-only health without new exclusions.
    for snap, expected_excl in (
        ({"agents": {}, "codex_accounts": {"codex:b": {"status": "hot"}, "codex:a": {"status": "hot"}}}, "route_near_cap"),
        (
            {"agents": {}, "codex_accounts": {"codex:b": {"status": "unhealthy"}, "codex:a": {"status": "unhealthy"}}},
            "route_unhealthy",
        ),
    ):
        health_down = resolve_role("openai_advisor", catalog=catalog, purpose="launch", health=snap)
        assert len(health_down.candidates) == 4
        assert all(expected_excl in row.exclusion_reasons for row in health_down.candidates)
        assert [row for row in health_down.candidates if not row.exclusion_reasons] == []
        unrelated = resolve_role("bounded_advisor", catalog=catalog, purpose="launch", health=snap)
        assert all(row.exclusion_reasons == () for row in unrelated.candidates)

    # Model-level healthy must not hide an unhealthy Codex account.
    acct_down = resolve_role(
        "openai_advisor",
        catalog=catalog,
        purpose="launch",
        health={"gpt-6.3-astra": "healthy", "codex:b": "unhealthy", "codex:a": "unhealthy"},
    )
    assert all(row.health == "unhealthy" for row in acct_down.candidates if row.seat == "openai_advisor")


def test_advisor_routes_pin_account_a_under_b_sub_default_and_use_project_interpreter(catalog, tmp_path, monkeypatch):
    """Defect classes (#2542 F2, F5 & F7): unpinned Codex native advisor/fallback routes shadowing account a when
    b-sub is the configured default, standalone Sol routes diverging from their dispatch account under b-sub,
    or advisor launch returning eligible relative .venv/bin/python when no project interpreter is available."""
    import os

    from lu_machinery.agent_runtime import codex_accounts

    # F2: Even when the configured Codex default is b-sub, native must evaluate against codex:a and launch pinned to sub.
    monkeypatch.setattr(codex_accounts, "resolve_dispatch_codex_account", lambda _acct=None: ("b-sub", "config-override"))

    # F5: Configure LU_PYTHON to a real executable in tmp_path so launch argv resolves it instead of .venv/bin/python.
    fake_python = tmp_path / "fake-python"
    fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(fake_python, 0o700)
    monkeypatch.delenv("LEARN_UKRAINIAN_PYTHON", raising=False)
    monkeypatch.setenv("LU_PYTHON", str(fake_python))

    # Account b unhealthy, account a healthy -> Astra native (sub) stays healthy and must NOT be skipped.
    snap = {"agents": {}, "codex_accounts": {"codex:b": {"status": "unhealthy"}, "codex:a": {"status": "cool"}}}
    astra_res = resolve_role("openai_advisor", catalog=catalog, purpose="launch", health=snap)
    assert [row.seat for row in astra_res.candidates] == ["openai_advisor", "openai_advisor"]
    by_route = {row.route_name: row for row in astra_res.candidates}
    assert by_route["native_b"].health == "unhealthy" and "route_unhealthy" in by_route["native_b"].exclusion_reasons
    assert by_route["native"].health == "healthy" and by_route["native"].exclusion_reasons == ()
    assert by_route["native"].health_provenance["normalized_key"] == "codex:a"
    assert by_route["native"].argv[0] == str(fake_python)
    assert by_route["native"].argv[by_route["native"].argv.index("--codex-account") + 1] == "sub"
    assert by_route["native_b"].argv[by_route["native_b"].argv.index("--codex-account") + 1] == "b-sub"

    # When Astra is not entitled and b-sub is unhealthy while account a is healthy, Sol fallback native must evaluate
    # against codex:a (healthy, eligible) and launch explicitly pinned to --codex-account sub with project interpreter.
    sol_res = resolve_role(
        "openai_advisor",
        catalog=catalog,
        purpose="launch",
        context={"unavailable_models": ["gpt-6.3-astra"]},
        health=snap,
    )
    sol_by_route = {row.route_name: row for row in sol_res.candidates if row.seat == "openai_frontier"}
    assert sol_by_route["native_b"].health == "unhealthy" and "route_unhealthy" in sol_by_route["native_b"].exclusion_reasons
    assert sol_by_route["native"].health == "healthy" and sol_by_route["native"].exclusion_reasons == ()
    assert sol_by_route["native"].health_provenance["normalized_key"] == "codex:a"
    assert sol_by_route["native"].argv[0] == str(fake_python)
    assert sol_by_route["native"].argv[sol_by_route["native"].argv.index("--codex-account") + 1] == "sub"

    # F7: Standalone unpinned Sol routes (outside fallback chains) stay aligned with the configured b-sub default
    # so health evaluation matches their unpinned dispatch command.
    standalone_res = resolve_role("code_review_critical", catalog=catalog, purpose="launch", health=snap)
    standalone_sol = {row.route_name: row for row in standalone_res.candidates if row.seat == "openai_frontier"}
    assert standalone_sol["native"].health == "unhealthy"
    assert standalone_sol["native"].health_provenance["normalized_key"] == "codex:b"
    assert "--codex-account" not in standalone_sol["native"].argv

    # F5: When no project interpreter is available (unset or missing binding and no primary .venv/bin/python),
    # advisor-chain launch candidates fail closed with an explicit exclusion while inspect mode stays intact.
    empty_root = tmp_path / "no-venv-root"
    empty_root.mkdir()
    monkeypatch.setenv("LU_PRIMARY_REPO_ROOT", str(empty_root))
    for bad_python in (None, str(tmp_path / "missing-python"), ".venv/bin/python"):
        if bad_python is None:
            monkeypatch.delenv("LU_PYTHON", raising=False)
        else:
            monkeypatch.setenv("LU_PYTHON", bad_python)
        no_interp_launch = resolve_role("openai_advisor", catalog=catalog, purpose="launch")
        assert no_interp_launch.candidates
        assert all("project_interpreter_unavailable" in row.exclusion_reasons for row in no_interp_launch.candidates)
        assert [row for row in no_interp_launch.candidates if not row.exclusion_reasons] == []
        no_interp_fallback = resolve_role(
            "openai_advisor",
            catalog=catalog,
            purpose="launch",
            context={"unavailable_models": ["gpt-6.3-astra"]},
        )
        assert all("project_interpreter_unavailable" in row.exclusion_reasons for row in no_interp_fallback.candidates)
        assert [row for row in no_interp_fallback.candidates if not row.exclusion_reasons] == []
        inspect_res = resolve_role("openai_advisor", catalog=catalog, purpose="inspect")
        assert all(row.exclusion_reasons == () for row in inspect_res.candidates)
        assert all(row.argv[0] == ".venv/bin/python" for row in inspect_res.candidates)


def test_seat_fallback_validation_rejects_cycles_cross_family_unqualified_and_unknown(catalog):
    """Defect class (#2542): malformed, cyclic, cross-family or unqualified (e.g. gpt-6.2-astra) fallback_seat
    accepted by catalog validation, or unknown unavailable_models silently ignored."""
    # Unknown seat / non-string
    for bad in ("missing_seat", "", None, 123):
        broken = deepcopy(catalog)
        broken["seats"]["openai_advisor"]["fallback_seat"] = bad
        with pytest.raises(ModelCatalogError, match="fallback_seat references unknown seat"):
            validate_catalog(broken)

    # Self-cycle and two-seat cycle
    self_cycle = deepcopy(catalog)
    self_cycle["seats"]["openai_advisor"]["fallback_seat"] = "openai_advisor"
    with pytest.raises(ModelCatalogError, match="cycle"):
        validate_catalog(self_cycle)

    two_cycle = deepcopy(catalog)
    two_cycle["seats"]["openai_frontier"]["fallback_seat"] = "openai_advisor"
    with pytest.raises(ModelCatalogError, match="cycle"):
        validate_catalog(two_cycle)

    # Cross-family fallback would violate per_family council independence
    cross_family = deepcopy(catalog)
    cross_family["seats"]["openai_advisor"]["fallback_seat"] = "anthropic_authority"
    with pytest.raises(ModelCatalogError, match="must stay in the 'openai' family"):
        validate_catalog(cross_family)

    # Unqualified OpenAI model (gpt-6.2-astra lacks architecture / consequential_advisory)
    astra62 = deepcopy(catalog)
    astra62["seats"]["bad_astra62"] = {
        "model_id": "gpt-6.2-astra",
        "bindings": ["extra_security"],
        "priority": 90,
        "decision_reference": "fixture:bad-fallback",
        "routes": {
            "native": {
                "effort": "high",
                "route": "codex",
                "transport": "native_codex",
                "invocation": ".venv/bin/python -m lu_machinery.dispatch dispatch --agent codex --model {wire_id} --effort high",
            }
        },
    }
    astra62["seats"]["openai_advisor"]["fallback_seat"] = "bad_astra62"
    with pytest.raises(ModelCatalogError, match="lacks required model roles"):
        validate_catalog(astra62)

    # Unknown model in context.unavailable_models fails closed
    with pytest.raises(ModelCatalogError, match="unavailable_models must name concrete catalog identities"):
        resolve_role("openai_advisor", catalog=catalog, purpose="inspect", context={"unavailable_models": ["unknown-x"]})


def test_wire_ids_belong_to_identity_and_transport_and_opus_has_native_and_agy_pins(catalog):
    """Opus has native and AGY review routes, and neither uses Cursor.

    No reviewer launches through Cursor: the xAI seat runs the native grok CLI since #2133.
    """
    result = resolve_role("legacy_reviewers", purpose="launch", transport="cursor")
    assert [(row.model_id, row.wire_id) for row in result.candidates if not row.exclusion_reasons] == []
    native = resolve_role("legacy_reviewers", purpose="launch", transport="native_grok")
    assert [(row.model_id, row.wire_id) for row in native.candidates if not row.exclusion_reasons] == [
        ("grok-4.7", "grok-4.7"),
    ]
    assert catalog["seats"]["xai_reviewer"]["model_id"] == "grok-4.7"
    assert catalog["models"]["grok-4.7"]["routing_wire_ids"] == {
        "native_grok": "grok-4.7", "cursor": "grok-4.7-high",
    }
    opus_routes = resolve_role("anthropic_authority_reviewer", purpose="launch", transport="cursor").candidates
    assert [(row.wire_id, row.transport, row.exclusion_reasons) for row in opus_routes] == [
        ("claude-opus-5-6", "native_claude", ("transport_mismatch",)),
        ("claude-opus-5-6-high", "agy", ("transport_mismatch",)),
    ]
    assert list(catalog["seats"]["anthropic_authority"]["routes"]) == ["native", "agy"]
    assert catalog["models"]["claude-opus-5-6"]["routing_wire_ids"] == {
        "native_claude": "claude-opus-5-6",
        "agy": "claude-opus-5-6-high",
    }
    # #2356 AC-03 restores the default route without disturbing language review.
    # (The expanded review_candidates rows are compared in full by assert_frozen_surfaces.)
    neon = REVIEW_CANDIDATES["gemini-4-neon-high"]
    for profile in ("code", "infra", "ukrainian"):
        result = evaluate_candidate(neon, ResolverInputs(
            author_model=CURRENT_SOL, review_profile=profile, domain=profile, risk="medium",
            routing_snapshot={}, claude_account=HOST_ACCOUNT,
        ))
        assert result.status == "eligible", result.reason


def test_launch_explicitly_pins_current_review_models():
    launched = resolve_role("legacy_reviewers", purpose="launch")
    assert {row.model_id for row in launched.candidates} == {
        CURRENT_SOL,
        "claude-opus-5-6",
        "gemini-4-neon",
        "grok-4.7",
    }
    for row in launched.candidates:
        assert row.argv.count("--model") == 1
        assert row.argv[row.argv.index("--model") + 1] == row.wire_id
        assert canonical_model_id(row.wire_id) == row.model_id


def test_implicit_bridge_wire_ids_match_existing_provider_defaults():
    source = machinery_path("ai_agent_bridge/_opencode.py")
    defaults = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"POOL_MODEL", "GLM_MODEL"}
    }
    result = resolve_role("legacy_reviewers", purpose="launch")
    assert not {"volume_reviewer", "local_reviewer"} & {row.seat for row in result.candidates}
    assert all(retired_model_refusal(model) for model in defaults.values())


def test_role_aliases_preserve_holder_and_constraints():
    assert resolve_role("autonomous_fallback", purpose="inspect").candidates == resolve_role(
        "openai_frontier_coder", purpose="inspect").candidates


@pytest.mark.parametrize("health,observation,rank,diagnostic", [
    (None, "unknown", 0, "HEALTH_UNKNOWN"), ({}, "unknown", 0, "HEALTH_UNKNOWN"),
    ({"absent": "healthy"}, "unknown", 0, "HEALTH_UNKNOWN"),
    ({"codex": "unknown"}, "unknown", 0, "HEALTH_UNKNOWN"),
    ({"codex": "unavailable"}, "unknown", 0, "HEALTH_UNKNOWN"),
    ({"codex": "healthy"}, "healthy", 0, None),
    ({"codex": "degraded"}, "degraded", 1, None),
    ({"codex": "near_cap"}, "near_cap", 2, None),
    ({"codex": "degraded_telemetry"}, "degraded_telemetry", 3, None),
    ({"codex": "unhealthy"}, "unhealthy", 4, None),
    ({"agents": {"codex": {"status": "unavailable", "health": {"healthy": True}}}}, "degraded_telemetry", 3, None),
])
def test_health_observation_is_separate_from_baseline_rank(health, observation, rank, diagnostic):
    for purpose in ("inspect", "launch"):
        row = next(row for row in resolve_role("bounded_advisor", purpose=purpose, health=health).candidates
                   if row.route_name == "native")
        assert (row.health, row.health_rank, row.health_provenance["diagnostic"]) == (observation, rank, diagnostic)
        assert not row.exclusion_reasons  # no new universal health prerequisite


def test_health_evidence_does_not_echo_unrelated_account_fields():
    row = resolve_role("bounded_advisor", purpose="inspect", health={
        "agents": {"codex": {"status": "cool", "account": "private-account", "credit_balance": 9}},
    }).candidates[1]
    assert row.route_name == "native" and row.health == "healthy"
    assert "private-account" not in json.dumps(row.health_provenance)
    routes = resolve_role("bounded_advisor", purpose="launch", health={
        "agents": {"codex": {"status": "unhealthy"}},
        "codex_accounts": {"codex:b": {"status": "cool", "account": "private-account", "credit_balance": 9}},
    }).candidates
    assert routes[0].route_name == "native_b" and routes[0].health == "healthy"
    assert routes[1].route_name == "native" and routes[1].health == "unhealthy"
    assert routes[0].health_provenance["normalized_key"] == "codex:b"
    assert "private-account" not in json.dumps(routes[0].health_provenance)


def test_neon_account_b_route_reads_only_its_own_pool_health():
    """Defect class: the AGY account b Neon route inheriting account a's agy/gemini health (#2356 AC-04)."""
    def neon_routes(health):
        return {row.route_name: row for row in resolve_role("code_review_medium", purpose="inspect", health=health)
                .candidates if row.seat == "google_bounded"}

    account_a_down = {"agents": {"agy": {"status": "unhealthy"}, "gemini": {"status": "unhealthy"}}}
    routes = neon_routes({**account_a_down, "agy_accounts": {"agy:gemini:b": {"status": "cool"}}})
    assert routes["native"].health == "unhealthy"
    assert routes["native_b"].health == "healthy"
    assert routes["native_b"].health_provenance["normalized_key"] == "agy:gemini:b"
    assert neon_routes(account_a_down)["native_b"].health == "unknown"  # no b row: unknown, never a's reading


@pytest.fixture
def account_b_usable(monkeypatch):
    """This host can dispatch on AGY account b (binding, login, no recent b rate limit), whatever the CI host has."""
    from lu_machinery.review import reviewer_resolver

    monkeypatch.setattr(reviewer_resolver, "_agy_account_usable", lambda candidate: True)


@pytest.mark.usefixtures("account_b_usable")
def test_neon_account_b_seat_reads_only_its_own_flat_health_label():
    """Defect class: a legacy flat health map's account a ``agy`` label deciding the account b seat, or no flat label
    able to mark account b down (as ``codex:b`` can for Codex account b)."""
    seat = REVIEW_CANDIDATES["gemini-4-neon-high-b"]

    def judged(snapshot):
        return evaluate_candidate(seat, ResolverInputs(
            author_model=CURRENT_SOL, review_profile="code", domain="code", risk="medium",
            routing_snapshot=snapshot, claude_account=HOST_ACCOUNT,
        ))

    assert judged({"agy": "unhealthy", "gemini": "unhealthy"}).status == "eligible"
    down = judged({"agy": "healthy", "agy:gemini:b": "unhealthy"})
    assert (down.status, down.health) == ("excluded", "unhealthy"), down.reason


_NEON_FRESH = {"freshness": "fresh", "age_s": 60.0}


@pytest.mark.usefixtures("account_b_usable")
@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("risk", ["medium", "critical"])
@pytest.mark.parametrize("author", [CURRENT_SOL, "claude-opus-5-6"])
def test_profile_exclusion_on_one_route_cannot_borrow_the_other_routes_eligibility(
    profile, risk, author, monkeypatch,
):
    """A pinned seat must retain its own meter and eligibility when another seat loses a profile."""
    from dataclasses import replace

    from lu_machinery.review.role_resolution import invocation_agy_account

    default = REVIEW_CANDIDATES["gemini-4-neon-high"]
    _replace_review_candidate(monkeypatch, replace(default, review_profiles=frozenset({"ukrainian"})))
    neon = {name: seat for name, seat in REVIEW_CANDIDATES.items() if seat.concrete_model == "gemini-4-neon"}
    assert {name: invocation_agy_account(seat.invocation) for name, seat in neon.items()} == {
        "gemini-4-neon-high": "a", "gemini-4-neon-high-b": "b",
    }
    snapshot = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": {"status": "cool", "remaining_pct": 90.0, **_NEON_FRESH}},
        "agy_accounts": {"agy:gemini:b": {"status": "cool", "remaining_pct": 80.0, "agy_account": "b", **_NEON_FRESH}},
    }
    inputs = ResolverInputs(author_model=author, review_profile=profile, domain=profile, risk=risk,
                            routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    on_a = evaluate_candidate(neon["gemini-4-neon-high"], inputs)
    assert on_a.status == "excluded" and on_a.reason.startswith("review profile exclusion"), on_a.reason
    on_b = evaluate_candidate(neon["gemini-4-neon-high-b"], inputs)
    assert on_b.status == "eligible", on_b.reason
    assert on_b.invocation.count("--agy-account b") == 1
    assert on_b.capacity is not None and on_b.capacity.remaining_pct == 80.0
    b_drained = {**snapshot, "agy_accounts": {"agy:gemini:b": {**snapshot["agy_accounts"]["agy:gemini:b"],
                                                               "remaining_pct": 0.0}}}
    drained = evaluate_candidate(neon["gemini-4-neon-high-b"], replace(inputs, routing_snapshot=b_drained))
    assert drained.status == "excluded", "account a's full pool must not fund account b's seat"
    for snap in (snapshot, b_drained):
        resolution = resolve_reviewer(replace(inputs, routing_snapshot=snap))
        offered = [entry for entry in (resolution.selected, *resolution.trace, *resolution.quorum)
                   if entry is not None and entry.concrete_model == "gemini-4-neon" and entry.status != "excluded"]
        assert all(invocation_agy_account(entry.invocation) == "b" for entry in offered), offered


@pytest.mark.usefixtures("account_b_usable")
def test_neon_account_b_seat_reads_only_its_own_formal_review_streak():
    """Defect class (#2356 AC-04, round 2 F3): account a's formal-review failure streak (``agents.gemini.health``)
    excluding the healthy account b seat, or account a's clean streak hiding account b's own failure streak."""
    seat = REVIEW_CANDIDATES["gemini-4-neon-high-b"]
    tripped = {"formal_review_healthy": False, "formal_review_consecutive_failures": 2}
    clean = {"formal_review_healthy": True, "formal_review_consecutive_failures": 0}

    def judged(a_streak, b_streak):
        snapshot = {
            "diagnostics": {"stale": False},
            "agents": {"gemini": {"status": "cool", "remaining_pct": 90.0, "health": a_streak, **_NEON_FRESH}},
            "agy_accounts": {"agy:gemini:b": {"status": "cool", "remaining_pct": 80.0, "agy_account": "b",
                                              "health": b_streak, **_NEON_FRESH}},
        }
        return evaluate_candidate(seat, ResolverInputs(
            author_model=CURRENT_SOL, review_profile="code", domain="code", risk="medium",
            routing_snapshot=snapshot, claude_account=HOST_ACCOUNT,
        ))

    assert judged(tripped, clean).status == "eligible"
    b_down = judged(clean, tripped)
    assert b_down.status == "excluded" and b_down.reason == "formal_review_failure_streak", b_down.reason


@pytest.mark.parametrize(("recorded", "seats"), [
    (None, ["gemini-4-neon-high"]),
    ("a", ["gemini-4-neon-high"]),
    ("b", ["gemini-4-neon-high", "gemini-4-neon-high-b"]),
])
def test_neon_review_qualifies_only_through_the_seats_of_its_recorded_agy_account(recorded, seats):
    """Defect class (#2356 AC-04, round 1 F1): an account a Neon review qualifying through the account b seat's code
    and infra eligibility at dispatch admission or verdict recording. The unpinned seat stays on every account, so
    a dynamically bound account b Ukrainian review still qualifies."""
    from lu_machinery.review.record_cf_verdict import RecordError, _review_candidates

    task = {"agent": "agy"} if recorded is None else {"agent": "agy", "agy_account": recorded}
    assert [seat.name for seat in _review_candidates(task, "gemini-4-neon")] == seats
    with pytest.raises(RecordError, match="agy_account malformed"):
        _review_candidates({"agent": "agy", "agy_account": "c"}, "gemini-4-neon")


def test_pinned_neon_account_b_seat_needs_a_host_that_can_dispatch_on_b(monkeypatch):
    """Defect class (#2356 AC-04, round 1 F2): live resolution returning the account b pin on a host whose b binding,
    login or recent b rate limits make dispatch refuse it; a finished (structural) review is never re-judged."""
    from dataclasses import replace

    from lu_machinery.agent_runtime import agy_accounts

    def unbound(label, environ):
        if label == "b":
            raise agy_accounts.AgyAccountRefused("agy_account_unbound")
        return dict(environ)

    monkeypatch.setattr(agy_accounts, "agy_account_env", unbound)
    inputs = ResolverInputs(author_model=CURRENT_SOL, review_profile="code", domain="code", risk="medium",
                            routing_snapshot={}, claude_account=HOST_ACCOUNT)
    seat = REVIEW_CANDIDATES["gemini-4-neon-high-b"]
    live = evaluate_candidate(seat, inputs)
    assert live.status == "excluded" and live.reason.startswith("AGY_ACCOUNT_UNUSABLE"), live.reason
    finished = evaluate_candidate(seat, replace(inputs, structural=True))
    assert not (finished.reason or "").startswith("AGY_ACCOUNT_UNUSABLE"), finished.reason


def test_neon_account_b_seat_counts_only_its_own_pool_in_flight():
    """Defect class (#2356 AC-04, round 1 F4): account a's AGY tasks counted as in flight on the account b seat."""
    from lu_machinery.review.reviewer_scheduler import metrics_for

    seat = REVIEW_CANDIDATES["gemini-4-neon-high-b"]
    row = {"status": "cool", "agy_account": "b", "in_flight": 0}
    snapshot = {"agents": {"agy": {"status": "cool"}}, "in_flight": {"agy": 3}, "agy_accounts": {"agy:gemini:b": row}}
    assert metrics_for(seat, snapshot).inflight == 0
    unknown = {**snapshot, "agy_accounts": {"agy:gemini:b": {"status": "cool", "agy_account": "b"}}}
    assert metrics_for(seat, unknown).inflight is None
    assert metrics_for(REVIEW_CANDIDATES["gemini-4-neon-high"], snapshot).inflight == 3


@pytest.mark.usefixtures("account_b_usable")
@pytest.mark.parametrize("profile", ["code", "infra"])
def test_astra_authored_machinery_security_code_needs_an_independent_critical_seat(catalog, profile):
    """Defect classes (#2699): Astra losing the write role its Machinery author rule needs; Astra or another OpenAI
    seat formally reviewing an Astra-authored critical change (self-review); no qualified cross-family seat left."""
    astra = catalog["models"]["gpt-6.3-astra"]
    assert "implementation" in astra["roles"] and "workspace-write" in astra["modes"]
    assert not set(astra["roles"]) & set(catalog["review_scheduler"]["activity_roles"]["review"])
    snapshot = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": {"status": "cool", "remaining_pct": 90.0, **_NEON_FRESH}},
        "agy_accounts": {"agy:gemini:b": {"status": "cool", "remaining_pct": 80.0, "agy_account": "b", **_NEON_FRESH}},
    }
    inputs = ResolverInputs(author_model="gpt-6.3-astra", review_profile=profile, domain=profile, risk="critical",
                            routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    judged = {name: evaluate_candidate(seat, inputs) for name, seat in REVIEW_CANDIDATES.items()}
    assert all(seat.concrete_model != "gpt-6.3-astra" for seat in REVIEW_CANDIDATES.values())
    openai = {name: result.status for name, result in judged.items() if REVIEW_CANDIDATES[name].family == "openai"}
    assert openai and set(openai.values()) <= {"advisory_only", "excluded"}, openai
    assert judged["gemini-4-neon-high-b"].status == "eligible", judged["gemini-4-neon-high-b"].reason


def test_family_capability_isolation_subject_and_explicit_pin_exclusions():
    result = resolve_role("anthropic_authority_reviewer", purpose="inspect", family="openai", context={
        "required_capabilities": ["unsupported"], "isolation_required": True,
        "excluded_seats": ["anthropic_authority"], "excluded_families": ["anthropic"],
        "pinned_model": CURRENT_SOL,
    })
    assert [row.route_name for row in result.candidates] == ["native", "agy"]
    for opus in result.candidates:
        assert {"family_mismatch", "subject_seat_excluded", "subject_family_excluded",
                "required_capability_missing", "explicit_pin_mismatch"} <= set(opus.exclusion_reasons)
        assert ("isolation_required" in opus.exclusion_reasons) == (opus.route_name == "agy")
    result = resolve_role("legacy_reviewers", purpose="inspect", family="openai", context={
        "required_capabilities": ["unsupported"], "isolation_required": True,
        "excluded_seats": ["anthropic_authority"], "excluded_families": ["anthropic"],
        "pinned_model": CURRENT_SOL,
    })
    (opus_agy,) = (row for row in result.candidates
                   if row.seat == "anthropic_authority" and row.route_name == "agy")
    assert {"family_mismatch", "subject_seat_excluded", "subject_family_excluded",
            "required_capability_missing", "explicit_pin_mismatch"} <= set(opus_agy.exclusion_reasons)
    assert "isolation_required" in opus_agy.exclusion_reasons


def test_risk_roles_use_existing_hard_gate_evidence():
    result = resolve_role("code_review_critical", purpose="inspect", context={"isolation_required": True})
    for row in result.candidates:
        if row.transport == "cursor":
            assert row.exclusion_reasons
    low = resolve_role("code_review_low", purpose="inspect")
    assert "volume_reviewer" not in {row.seat for row in low.candidates}


def test_role_evidence_uses_supplied_catalog_and_egress_policy(catalog):
    catalog["review_scheduler"]["profile_risk_role_order"]["code"]["low"] = ["ukrainian_review"]
    result = resolve_role("code_review_low", catalog=catalog, purpose="inspect")
    grok = next(row for row in result.candidates if row.seat == "xai_reviewer")
    assert "review_role_suitability_missing" in grok.exclusion_reasons
    unknown = resolve_role("legacy_reviewers", purpose="inspect")
    admitted = resolve_role("legacy_reviewers", purpose="inspect", context={"data_egress_policy": "local_interactive"})
    for selection in (unknown, admitted):
        assert "local_reviewer" not in {row.seat for row in selection.candidates}


def test_catalog_digest_is_exact_and_evidence_is_serializable(catalog):
    result = resolve_role("bounded_advisor", catalog=catalog, purpose="inspect")
    digest = hashlib.sha256(json.dumps(validate_catalog(catalog), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert result.catalog_digest == digest
    assert json.loads(json.dumps(result.to_dict()))["schema_version"] == "role-resolution.v1"


@pytest.mark.parametrize("context", [{"unsafe_override": True}, [], {"isolation_required": "yes"},
    {"required_capabilities": [1]}, {"excluded_families": ["openai", "openai"]}, {"pinned_model": "bounded_advisor"}])
def test_context_refuses_unsupported_or_ambiguous_inputs(context):
    with pytest.raises(ModelCatalogError):
        resolve_role("bounded_advisor", purpose="launch", context=context)


def test_invalid_purpose_and_legacy_catalog_without_roles():
    with pytest.raises(ModelCatalogError, match="purpose"):
        resolve_role("bounded_advisor", purpose="execute")
    with pytest.raises(ModelCatalogError, match="no routing roles"):
        resolve_role("bounded_advisor", catalog=with_advisory_roles(BASELINE["catalog"]), purpose="inspect")
    with pytest.raises(ValueError, match="unsupported health status"):
        resolve_role("bounded_advisor", purpose="inspect", health={"codex": "stale"})


@pytest.mark.parametrize("field,value", [("schema_version", []), ("schema_version", "model-catalog.v2"),
    ("routing_schema_version", "model-catalog.v1.2"), ("roles", {}), ("seats", None)])
def test_invalid_extension_versions_or_empty_sections(catalog, field, value):
    catalog[field] = value
    with pytest.raises(ModelCatalogError):
        validate_catalog(catalog)


@pytest.mark.parametrize("model", ["unregistered", "gpt-6-astra", "qwen/qwen3.6-plus", f"{CURRENT_SOL}-high"])
def test_holder_requires_concrete_registered_routable_identity(catalog, model):
    catalog["seats"]["bounded_worker"]["model_id"] = model
    reason = r"unknown concrete|unroutable"
    with pytest.raises(ModelCatalogError, match=reason):
        validate_catalog(catalog)


@pytest.mark.parametrize("value", [[], [1], ["design_approval", "design_approval"], None])
def test_bindings_must_be_explicit_unique_strings(catalog, value):
    catalog["seats"]["bounded_worker"]["bindings"] = value
    with pytest.raises(ModelCatalogError, match="bindings"):
        validate_catalog(catalog)


@pytest.mark.parametrize("spec,match", [
    ({"seat": "missing"}, "unknown seat"), ({"role": "missing"}, "unknown routing role"),
    ({"role": []}, "routing role name"), ({"seat": "bounded_worker", "role": "bounded_advisor"}, "selector"),
    ({"routes": ["bounded_worker/missing"]}, "unknown seat route"),
    ({"select_binding": "missing", "order_by": "priority"}, "unheld binding"),
    ({"select_binding": "legacy_review_candidate"}, "order_by"),
    ({"select_binding": "legacy_review_candidate", "order_by": "priority", "cardinality": "one"}, "ambiguous singleton"),
    ({"seat": "bounded_worker", "cardinality": []}, "cardinality"),
    ({"seat": "bounded_worker", "risk": []}, "unsupported risk"),
    ({"seat": "bounded_worker", "required_model_roles": ["architecture"]}, "lacks required"),
    ({"role": "code_review_critical", "required_model_roles": []}, "inherit constraints"),
])
def test_invalid_role_references_and_constraints(catalog, spec, match):
    catalog["roles"]["invalid_role"] = spec
    with pytest.raises(ModelCatalogError, match=match):
        validate_catalog(catalog)


def test_role_cycle_fails_closed(catalog):
    catalog["roles"].update({"first": {"role": "second"}, "second": {"role": "first"}})
    with pytest.raises(ModelCatalogError, match="cycle"):
        validate_catalog(catalog)


def test_authority_family_cannot_have_two_logical_holders(catalog):
    catalog["seats"]["mechanical_worker"]["bindings"].append("design_approval")
    with pytest.raises(ModelCatalogError, match="one holder per independence family"):
        validate_catalog(catalog)


def test_tier_alone_does_not_grant_design_authority(catalog):
    catalog["roles"]["wrong_authority"] = {"seat": "bounded_worker", "required_model_roles": ["architecture"]}
    with pytest.raises(ModelCatalogError, match="lacks required model roles"):
        validate_catalog(catalog)


@pytest.mark.parametrize("seat", ["mechanical_worker"])
def test_review_role_does_not_relax_family_or_risk_exclusions(catalog, seat):
    """#2643 defect class: a routing role turns the Haiku helper into a reviewer."""
    catalog["roles"]["forbidden_review"] = {"seat": seat, "risk": "critical"}
    with pytest.raises(ModelCatalogError, match=r"outside the existing risk ladder|family exclusions"):
        validate_catalog(catalog)


def test_wire_mapping_cannot_come_from_predecessor(catalog):
    catalog["models"]["gpt-6-luna"]["routing_wire_ids"]["native_codex"] = CURRENT_SOL
    with pytest.raises(ModelCatalogError, match="mismatched identity"):
        validate_catalog(catalog)
    catalog = deepcopy(load_model_catalog())
    del catalog["models"]["gpt-6-luna"]["routing_wire_ids"]
    with pytest.raises(ModelCatalogError, match="holder's own"):
        validate_catalog(catalog)


@pytest.mark.parametrize("field,value", [("effort", "ultra"), ("effort", []), ("transport", "unknown"),
    ("invocation", "dispatch --model {predecessor}"), ("invocation", "dispatch --model gpt-6-luna"),
    ("route", None), ("unapproved_flag", True)])
def test_route_errors_are_typed(catalog, field, value):
    catalog["seats"]["bounded_worker"]["routes"]["native"][field] = value
    with pytest.raises(ModelCatalogError):
        validate_catalog(catalog)


def test_duplicate_routes_labels_and_missing_legacy_coverage(catalog):
    catalog["seats"]["bounded_worker"]["routes"]["duplicate"] = deepcopy(catalog["seats"]["bounded_worker"]["routes"]["native"])
    with pytest.raises(ModelCatalogError, match="duplicate expanded routes"):
        validate_catalog(catalog)
    catalog = deepcopy(load_model_catalog())
    catalog["seats"]["anthropic_authority"]["routes"]["agy"]["legacy_name"] = "openai_frontier"
    with pytest.raises(ModelCatalogError, match="legacy receipt labels"):
        validate_catalog(catalog)
    catalog = deepcopy(load_model_catalog())
    del catalog["seats"]["anthropic_authority"]["routes"]["agy"]["legacy_name"]
    with pytest.raises(ModelCatalogError, match="cover every legacy"):
        validate_catalog(catalog)


def test_moving_last_resort_or_any_legacy_routing_value_is_rejected(catalog):
    catalog["seats"]["anthropic_authority"]["routes"]["agy"]["last_resort"] = True
    with pytest.raises(ModelCatalogError, match="changes the legacy candidate"):
        validate_catalog(catalog)


def test_qualification_is_identity_and_capability_bound(catalog):
    seat = catalog["seats"]["bounded_worker"]
    seat["qualification"] = {"model_id": seat["model_id"], "bindings": seat["bindings"], "reference": "fixture:qualified"}
    assert validate_catalog(catalog)
    assert resolve_role("bounded_recon", catalog=catalog, purpose="inspect").candidates[0].qualification_reference == "fixture:qualified"
    seat["qualification"]["model_id"] = CURRENT_SOL
    with pytest.raises(ModelCatalogError, match="qualification mismatches"):
        validate_catalog(catalog)


def test_shell_api_returns_structured_evidence_and_typed_refusal(tmp_path):
    argv = [sys.executable, "-m", "lu_machinery.review.model_catalog"]
    result = subprocess.run([*argv, "--resolve-role", "bounded_advisor"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["candidates"][0]["model_id"] == CURRENT_SOL
    context = tmp_path / "context.json"
    health = tmp_path / "health.json"
    context.write_text(json.dumps({"required_capabilities": ["missing"]}))
    health.write_text(json.dumps({"codex": "unknown"}))
    result = subprocess.run([*argv, "--resolve-role", "bounded_advisor", "--purpose", "launch", "--transport", "native_codex",
        "--family", "openai", "--role-context-file", str(context), "--role-health-file", str(health)],
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    row = json.loads(result.stdout)["candidates"][0]
    assert row["health"] == "unknown" and row["exclusion_reasons"] == ["required_capability_missing"]
    result = subprocess.run([*argv, "--resolve-role", "unregistered"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 2 and "unknown routing role" in result.stderr


@pytest.mark.parametrize("args,expected_status,expected_output", [
    (["--check-retired-model", "claude-opus-5-6"], 0, ""),
    (["--check-retired-model", "claude-fable-5"], 2, ""),
    (["--resolve-kimi-model", "k3"], 2, ""),
    (["--resolve-kimi-model", "k3", "--format", "kimicc"], 2, ""),
    (["--resolve-role", "bounded_advisor"], 0, None),
    (["--resolve-role", "bounded_advisor", "--purpose", "launch"], 0, None),
    (["--resolve-role", "unregistered"], 2, ""),
])
def test_catalog_file_path_cli_in_clean_environment(tmp_path, args, expected_status, expected_output):
    script = machinery_path("review/model_catalog.py")
    result = subprocess.run(
        [sys.executable, str(script), *args], cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == expected_status, result.stderr
    assert "Traceback" not in result.stderr
    if args and args[0] == "--resolve-kimi-model":
        # Machinery PR #141 removed the retired execution CLI, including its format.
        reason = ("argument --format: invalid choice: 'kimicc'" if "--format" in args
                  else "one of the arguments --resolve-glm-model --resolve-role --check-retired-model is required")
        assert reason in result.stderr
    if expected_output is not None:
        assert result.stdout == expected_output
    else:
        row = json.loads(result.stdout)["candidates"][0]
        assert (row["model_id"], row["family"], row["transport"]) == (
            CURRENT_SOL, "openai", "native_codex",
        )
        if "launch" in args:
            assert row["argv"][row["argv"].index("--model") + 1] == row["wire_id"]
    if expected_status == 2:
        retired = "--check-retired-model" in args or "--resolve-kimi-model" in args
        if "--resolve-kimi-model" not in args:
            assert ("is retired" if retired else "unknown routing role") in result.stderr
    else:
        assert result.stderr == ""


@pytest.mark.usefixtures("grok_review_on", "neon_code_review_on")
@pytest.mark.parametrize("index", range(len(APPROVED_INPUTS["reviewer"])))
def test_frozen_complete_reviewer_receipts(index, tmp_path, monkeypatch):
    case = deepcopy(APPROVED_INPUTS["reviewer"][index])
    for key in ("required_capabilities", "subject_seats", "subject_families", "author_families"):
        if key in case:
            case[key] = frozenset(case[key])
    if "owned_paths" in case:
        case["owned_paths"] = tuple(case["owned_paths"])
        from lu_machinery.review.security_paths import is_security_sensitive_change

        product = case["owned_paths"]
        machinery = tuple(path.replace("scripts/", "lu_machinery/", 1) for path in product)
        assert is_security_sensitive_change(product) is is_security_sensitive_change(machinery) is True
        assert is_security_sensitive_change([], product) is is_security_sensitive_change([], machinery) is True

    monkeypatch.setattr(credit_lane, "routing_facts", partial(credit_lane.routing_facts,
                        now=FIXED_NOW, usage_dir=tmp_path / "usage"))
    monkeypatch.setattr(credit_lane, "published_credit_relief", partial(credit_lane.published_credit_relief,
                        now=FIXED_NOW))
    actual = observed(lambda: resolve_reviewer(ResolverInputs(**case, claude_account=HOST_ACCOUNT)))
    res = approved_dispatcher_spelling(json.loads(encode(actual)))
    if case.get("owned_paths"):
        twin = {**case, "owned_paths": machinery}
        paired = observed(lambda: resolve_reviewer(ResolverInputs(**twin, claude_account=HOST_ACCOUNT)))
        assert res == approved_dispatcher_spelling(json.loads(encode(paired)))
        assert res["value"]["resolved_risk"] == "critical"
        assert res["value"]["selected"]["name"] == "gemini-4-neon-high"
    expected = deepcopy(APPROVED_BASELINE["reviewer"][index])
    expected["value"]["catalog_reviewed_on"] = CURRENT_CATALOG_REVIEW_DATE
    assert res == expected


@pytest.mark.usefixtures("grok_review_on", "neon_code_review_on")
def test_review_rotation_grok_1127_equal_peer_group_and_rotation():
    """Defect class: catalog order pinning one reviewer or leaking author/capped/excluded seats."""
    from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES, candidate_dispatch_model

    fresh = {"freshness": "fresh", "age_s": 10}
    snapshot = {
        "diagnostics": {"stale": False},
        "agents": {
            "claude": {"status": "cool", "remaining_pct": 60, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 60, "primary_remaining_pct": 60}},
            "agy": {"status": "cool", "health": {"healthy": True}},
            "grok": {"status": "cool", "health": {"healthy": True}},
            "codex": {"status": "near_cap", "remaining_pct": 3, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 3}},
        },
        "codex_accounts": {
            "codex:b": {"status": "cool", "remaining_pct": 63, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 63}},
            "codex:a": {"status": "near_cap", "remaining_pct": 3, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 3}},
        },
    }
    expected_cycle = {
        "anthropic": ["openai_frontier_b", "gemini-4-neon-high", "grok-4.7-native"],
        "openai": ["claude-opus-5-6", "gemini-4-neon-high", "grok-4.7-native"],
        "google": ["claude-opus-5-6", "grok-4.7-native"],  # Sol never reviews Google-authored code (C-10093)
        "xai": ["openai_frontier_b", "claude-opus-5-6", "gemini-4-neon-high"],
    }
    authors = {
        "anthropic": "claude-opus-5-6",
        "openai": CURRENT_SOL,
        "google": "gemini-4-neon",
        "xai": "grok-4.7",
    }
    for risk in ("critical", "high", "medium", "low"):
        for profile in ("code", "infra"):
            for family, author in authors.items():
                counts: dict[str, int] = {}
                picks: list[str] = []
                for _ in range(8):
                    res = resolve_reviewer(
                        ResolverInputs(
                            author_model=author,
                            review_profile=profile,
                            domain=profile,
                            risk=risk,
                            routing_snapshot=snapshot,
                            claude_account=HOST_ACCOUNT,
                        ),
                        recent_review_counts=counts,
                    )
                    assert res.selected is not None, (risk, profile, family, res.fail_closed_reason)
                    assert res.selected.family != family
                    assert res.selected.name != "openai_frontier"  # codex:a yields to funded codex:b
                    if res.selected.family == "xai":
                        assert res.selected.transport == "native_grok"
                        assert candidate_dispatch_model(REVIEW_CANDIDATES[res.selected.name]) == "grok-4.7"
                    picks.append(res.selected.name)
                    counts[res.selected.concrete_model] = counts.get(res.selected.concrete_model, 0) + 1
                cycle = expected_cycle[family]
                assert picks == [cycle[i % len(cycle)] for i in range(8)], (risk, profile, family)

    # Equal recent counts break strictly by catalog order even when scheduler workload/inflight differ (F2).
    unequal_load = deepcopy(snapshot)
    unequal_load["agents"]["claude"]["scheduler"] = {"completed_input_bytes": 100, "inflight": 3, "failures": 1}
    unequal_load["agents"]["agy"]["scheduler"] = {"completed_input_bytes": 10, "inflight": 1, "failures": 0}
    unequal_load["agents"]["grok"]["scheduler"] = {"completed_input_bytes": 5, "inflight": 0, "failures": 0}
    tied_counts = {"claude-opus-5-6": 2, "gemini-4-neon": 2, "grok-4.7": 2}
    for risk in ("critical", "high", "medium", "low"):
        for profile in ("code", "infra"):
            tied = resolve_reviewer(
                ResolverInputs(
                    author_model=CURRENT_SOL,
                    review_profile=profile,
                    domain=profile,
                    risk=risk,
                    routing_snapshot=unequal_load,
                    claude_account=HOST_ACCOUNT,
                ),
                recent_review_counts=tied_counts,
            )
            assert tied.selected is not None and tied.selected.name == "claude-opus-5-6", (risk, profile)

    # Capped Claude pool (with AGY down so Opus-AGY cannot stand in) and excluded Codex account a are never selected.
    capped = deepcopy(snapshot)
    # At the one Claude near-cap value (#2216): 1% remaining.
    capped["agents"]["claude"]["remaining_pct"] = 1
    capped["agents"]["claude"]["codexbar"]["weekly_remaining_pct"] = 1
    capped["agents"]["agy"]["status"] = "unhealthy"
    capped["codex_accounts"]["codex:b"]["remaining_pct"] = 0
    res_capped = resolve_reviewer(
        ResolverInputs(author_model="gemini-4-neon", risk="high", routing_snapshot=capped, claude_account=HOST_ACCOUNT),
        excluded_quota_buckets=frozenset({"codex:a"}),
        recent_review_counts={"grok-4.7": 99},
    )
    assert res_capped.selected is not None and res_capped.selected.name == "grok-4.7-native"
    trace_by_name = {entry.name: entry for entry in res_capped.trace}
    assert trace_by_name["claude-opus-5-6"].status == "excluded"
    assert trace_by_name["openai_frontier"].status == "excluded"
    assert trace_by_name["openai_frontier_b"].status == "excluded"
    # The same capped bench at critical retains the attested Cursor seat.
    res_capped_critical = resolve_reviewer(
        ResolverInputs(author_model="gemini-4-neon", risk="critical", routing_snapshot=capped, claude_account=HOST_ACCOUNT),
        excluded_quota_buckets=frozenset({"codex:a"}),
        recent_review_counts={},
    )
    assert res_capped_critical.selected is not None
    assert res_capped_critical.selected.name == "grok-4.7-native"


@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("requested_risk", ["low", "medium", "high"])
@pytest.mark.usefixtures("grok_review_on")
def test_security_path_review_preserves_grok_rotation_at_critical(profile, requested_risk):
    """Security paths raise the risk floor and still rotate the least-used eligible reviewer."""
    fresh = {"freshness": "fresh", "age_s": 10}
    healthy = {"status": "cool", "remaining_pct": 60, "health": {"healthy": True}}
    snapshot = {
        "diagnostics": {"stale": False},
        "agents": {
            "claude": {**healthy, "codexbar": {**fresh, "weekly_remaining_pct": 60, "primary_remaining_pct": 60}},
            "agy": {"status": "cool", "health": {"healthy": True}},
            "grok": {"status": "cool", "health": {"healthy": True}},
            "codex": {**healthy, "codexbar": {**fresh, "weekly_remaining_pct": 60}},
        },
        "codex_accounts": {"codex:b": {**healthy, "codexbar": {**fresh, "weekly_remaining_pct": 63}}},
    }
    # Grok has the fewest recent reviews among the rotation peers.
    counts = {CURRENT_SOL: 9, "claude-opus-5-6": 9, "gemini-4-neon": 9, "grok-4.7": 0}
    for author in ("claude-opus-5-6", CURRENT_SOL, "gemini-4-neon"):
        res = resolve_reviewer(
            ResolverInputs(
                author_model=author,
                review_profile=profile,
                domain=profile,
                risk=requested_risk,
                changed_paths=(".github/workflows/ci-gate.yml",),
                routing_snapshot=snapshot,
                claude_account=HOST_ACCOUNT,
            ),
            recent_review_counts=counts,
        )
        assert res.selected is not None, (author, res.fail_closed_reason)
        assert res.resolved_risk == "critical"
        assert res.selected.name == "grok-4.7-native", (author, requested_risk)
        # An ordinary path retains the requested risk and picks the same peer.
        plain = resolve_reviewer(
            ResolverInputs(
                author_model=author,
                review_profile=profile,
                domain=profile,
                risk=requested_risk,
                changed_paths=("lu_machinery/common/json_depth.py",),
                routing_snapshot=snapshot,
                claude_account=HOST_ACCOUNT,
            ),
            recent_review_counts=counts,
        )
        assert plain.selected is not None and plain.selected.family == "xai", (author, requested_risk)
        assert plain.resolved_risk == requested_risk


def test_recent_review_counts_reads_published_code_infra_records_and_fails_closed(tmp_path, monkeypatch):
    """Defect class: rotation miscounting expired, future, malformed, superseded, mismatched, or unsafe records."""
    import os
    from datetime import UTC, datetime

    from lu_machinery.review import reviewer_resolver

    stats = tmp_path / "model-stats"
    stats.mkdir()
    now = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
    repo_slug = "agentic-machinery/machinery"
    valid_tokens = {"fresh_input": 100, "cached_input": 50, "output": 25}
    sha_sol = "a" * 40
    sha_grok = "b" * 40
    sha_old = "c" * 40
    sha_uk = "d" * 40
    sha_future = "e" * 40
    sha_mismatch = "f" * 40
    sha_superseded = "1" * 40
    sha_unclassified = "2" * 40
    sha_bad_selector = "3" * 40
    sha_other_repo = "4" * 40

    def make_row(**overrides):
        base = {
            "schema": "model-stats-row.v1",
            "harness": "codex",
            "effort": "high",
            "status": "done",
            "repo": "machinery",
            "repository": repo_slug,
            "tokens": valid_tokens,
        }
        base.update(overrides)
        return base

    pubs = [
        {"schema": "review-publication.v1", "task_id": "t-sol", "repository": repo_slug, "pr": 1, "head": sha_sol, "verdict": "APPROVED", "published_at": "2026-11-26T12:00:00Z"},
        # F5: newer future-dated publication for the same target must NOT hide the valid in-window publication above.
        {"schema": "review-publication.v1", "task_id": "t-sol", "repository": repo_slug, "pr": 1, "head": sha_sol, "verdict": "APPROVED", "published_at": "2026-12-27T12:00:00Z"},
        {"schema": "review-publication.v1", "task_id": "t-grok", "repository": repo_slug, "pr": 2, "head": sha_grok, "verdict": "CHANGES_REQUESTED", "published_at": "2026-11-27T12:00:00Z"},
        {"schema": "review-publication.v1", "task_id": "t-old", "repository": repo_slug, "pr": 3, "head": sha_old, "verdict": "APPROVED", "published_at": "2026-11-10T12:00:00Z"},
        {"schema": "review-publication.v1", "task_id": "t-uk", "repository": repo_slug, "pr": 4, "head": sha_uk, "verdict": "APPROVED", "published_at": "2026-11-27T10:00:00Z"},
        # F1: malformed non-string verdict (list/dict) must be skipped, never TypeError.
        {"schema": "review-publication.v1", "task_id": "t-bad-verdict", "repository": repo_slug, "pr": 5, "head": sha_sol, "verdict": ["APPROVED"], "published_at": "2026-11-27T11:00:00Z"},
        # F3: publication with malformed fleet_repo_selector receipt must be rejected by canonical validator.
        {"schema": "review-publication.v1", "task_id": "t-bad-selector", "repository": repo_slug, "pr": 11, "head": sha_bad_selector, "verdict": "APPROVED", "published_at": "2026-11-27T11:00:00Z", "fleet_repo_selector": {"selector_value": "bad", "selector_sha256": "not-a-sha"}},
        # F5: future-only publication timestamp must be excluded.
        {"schema": "review-publication.v1", "task_id": "t-future", "repository": repo_slug, "pr": 6, "head": sha_future, "verdict": "APPROVED", "published_at": "2026-12-27T12:00:00Z"},
        # F3: publication for a different head must not match the row.
        {"schema": "review-publication.v1", "task_id": "t-mismatch", "repository": repo_slug, "pr": 7, "head": "9" * 40, "verdict": "APPROVED", "published_at": "2026-11-27T11:00:00Z"},
        # F3: superseded task whose latest valid review row names another head.
        {"schema": "review-publication.v1", "task_id": "t-superseded", "repository": repo_slug, "pr": 8, "head": sha_superseded, "verdict": "APPROVED", "published_at": "2026-11-27T11:00:00Z"},
        # F3: unclassified review class must not be counted.
        {"schema": "review-publication.v1", "task_id": "t-unclassified", "repository": repo_slug, "pr": 9, "head": sha_unclassified, "verdict": "APPROVED", "published_at": "2026-11-27T11:00:00Z"},
        # F10: a publication on another repository earns no credit for the same task id, PR and head.
        {"schema": "review-publication.v1", "task_id": "t-other-repo", "repository": "agentic-machinery/machinery-infra", "pr": 12, "head": sha_other_repo, "verdict": "APPROVED", "published_at": "2026-11-27T11:00:00Z"},
    ]
    rows = [
        make_row(task_id="t-sol", role="review", model=CURRENT_SOL, **{"class": "infra/critical"}, pr=1, pinned_head=sha_sol),
        # F3: damaged later row missing its labels must be rejected by _persisted_row_shape, preserving Sol credit.
        {"schema": "model-stats-row.v1", "task_id": "t-sol", "role": "review", "model": "grok-4.7", "class": "infra/critical", "repo": "machinery", "pr": 1, "pinned_head": sha_sol},
        # Branch-only review row (pr: None) still matches matching repo + head.
        make_row(task_id="t-grok", role="review", model="grok-4.7", **{"class": "code/high"}, pr=None, pinned_head=sha_grok),
        make_row(task_id="t-old", role="review", model="claude-opus-5-6", **{"class": "code/medium"}, pr=3, pinned_head=sha_old),
        make_row(task_id="t-uk", role="review", model="gemini-4-neon", **{"class": "ukrainian/high"}, pr=4, pinned_head=sha_uk),
        make_row(task_id="t-unpub", role="review", model="gemini-4-neon", **{"class": "code/high"}, pr=10, pinned_head=sha_sol),
        make_row(task_id="t-bad-selector", role="review", model="claude-opus-5-6", **{"class": "code/high"}, pr=11, pinned_head=sha_bad_selector),
        make_row(task_id="t-future", role="review", model="claude-opus-5-6", **{"class": "code/high"}, pr=6, pinned_head=sha_future),
        make_row(task_id="t-mismatch", role="review", model="claude-opus-5-6", **{"class": "code/high"}, pr=7, pinned_head=sha_mismatch),
        make_row(task_id="t-superseded", role="review", model="claude-opus-5-6", **{"class": "code/high"}, pr=8, pinned_head=sha_superseded),
        make_row(task_id="t-superseded", role="review", model="claude-opus-5-6", **{"class": "code/high"}, pr=8, pinned_head=sha_mismatch),
        make_row(task_id="t-unclassified", role="review", model="claude-opus-5-6", **{"class": "unclassified"}, pr=9, pinned_head=sha_unclassified),
        make_row(task_id="t-other-repo", role="review", model="claude-opus-5-6", **{"class": "code/high"}, pr=12, pinned_head=sha_other_repo),
    ]
    (stats / "publications.jsonl").write_text("\n".join(json.dumps(p) for p in pubs) + "\n", encoding="utf-8")
    (stats / "rows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    counts = reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now)
    assert counts == {CURRENT_SOL: 1, "grok-4.7": 1}
    assert reviewer_resolver.read_recent_review_counts(tmp_path / "missing") == {}

    # F5: forward expiry AND clock rollback across publication/expiry timestamps always reflect current clock.
    clock_state = {"now": datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)}

    class _ControlledDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock_state["now"] if tz is None else clock_state["now"].astimezone(tz)

    monkeypatch.setattr(reviewer_resolver, "datetime", _ControlledDatetime)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7) == {CURRENT_SOL: 1}
    # Roll clock back 1 second before t-sol publication timestamp -> must drop to {}.
    clock_state["now"] = datetime(2026, 11, 26, 11, 59, 59, tzinfo=UTC)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7) == {}
    # Advance to just before t-sol expiry, then past it, then roll back 1 second across expiry.
    clock_state["now"] = datetime(2026, 12, 3, 11, 59, 59, tzinfo=UTC)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7) == {CURRENT_SOL: 1, "grok-4.7": 1}
    clock_state["now"] = datetime(2026, 12, 3, 12, 0, 1, tzinfo=UTC)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7) == {"grok-4.7": 1}
    clock_state["now"] = datetime(2026, 12, 3, 11, 59, 59, tzinfo=UTC)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7) == {CURRENT_SOL: 1, "grok-4.7": 1}
    clock_state["now"] = datetime(2026, 12, 4, 12, 0, 0, 1, tzinfo=UTC)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7) == {}
    monkeypatch.undo()

    # F4: symlinked model-stats directory, directory at ledger filename, and FIFO fail closed to {}.
    linked_root = tmp_path / "linked-root"
    linked_root.mkdir()
    os.symlink(stats, linked_root / "model-stats")
    assert reviewer_resolver.read_recent_review_counts(linked_root, window_days=7, now=now) == {}

    dir_ledger_root = tmp_path / "dir-ledger"
    (dir_ledger_root / "model-stats" / "publications.jsonl").mkdir(parents=True)
    (dir_ledger_root / "model-stats" / "rows.jsonl").write_text("", encoding="utf-8")
    assert reviewer_resolver.read_recent_review_counts(dir_ledger_root, window_days=7, now=now) == {}

    fifo_root = tmp_path / "fifo-root"
    (fifo_root / "model-stats").mkdir(parents=True)
    os.mkfifo(fifo_root / "model-stats" / "publications.jsonl")
    (fifo_root / "model-stats" / "rows.jsonl").write_text("", encoding="utf-8")
    assert reviewer_resolver.read_recent_review_counts(fifo_root, window_days=7, now=now) == {}

    with pytest.raises(ValueError, match="window_days"):
        reviewer_resolver.read_recent_review_counts(tmp_path, window_days=0, now=now)
    with pytest.raises(ValueError, match="non-negative integer"):
        resolve_reviewer(
            ResolverInputs(author_model="claude-opus-5-5", risk="high", claude_account=HOST_ACCOUNT),
            recent_review_counts={CURRENT_SOL: -1},
        )
    with pytest.raises(ValueError, match="non-negative integer"):
        resolve_reviewer(
            ResolverInputs(author_model="claude-opus-5-5", risk="high", claude_account=HOST_ACCOUNT),
            recent_review_counts={CURRENT_SOL: True},
        )


def _nested(levels: int) -> object:
    value: object = 0
    for _ in range(levels):
        value = {"x": value}
    return value


_ROTATION_SHA = "a" * 40
_ROTATION_VALID_ROW = {
    "schema": "model-stats-row.v1",
    "task_id": "t-sol",
    "harness": "codex",
    "model": CURRENT_SOL,
    "effort": "high",
    "role": "review",
    "class": "code/high",
    "status": "done",
    "repo": "machinery",
    "repository": "agentic-machinery/machinery",
    "tokens": {"fresh_input": 100, "cached_input": 50, "output": 25},
    "pr": 1,
    "pinned_head": _ROTATION_SHA,
}


def test_approval_audit_samples_first_endpoint_approvals_once_per_head(tmp_path, monkeypatch):
    """Defect class (C-10094): Grok approvals not sampled for audit: a Grok approval of record missing from the
    sample, or a re-publication, an earlier, non-approving or other-model review taking a sample slot."""
    from datetime import UTC, datetime

    from lu_machinery.review import reviewer_resolver

    stats = tmp_path / "model-stats"
    stats.mkdir()
    repo = "agentic-machinery/machinery"
    monkeypatch.setitem(
        reviewer_resolver._SCHEDULER_POLICY["endpoints"]["grok"], "approval_audit",
        {"sample_size": 2, "since": "2026-12-08T00:00:00Z"},
    )

    def publication(task, pr, verdict, at):
        return {"schema": "review-publication.v1", "task_id": task, "repository": repo, "pr": pr,
                "head": str(pr) * 40, "verdict": verdict, "published_at": f"2026-12-{at}Z"}

    def row(task, pr, model):
        return {"schema": "model-stats-row.v1", "task_id": task, "role": "review", "model": model,
                "harness": "grok" if model == "grok-4.7" else "claude", "effort": "high", "status": "done",
                "class": "code/high", "repo": "machinery", "repository": repo, "pr": pr, "pinned_head": str(pr) * 40,
                "tokens": {"fresh_input": 100, "cached_input": 50, "output": 25}}

    pubs = [
        publication("t-early", 1, "APPROVED", "07T23:59:59"),
        publication("t-first", 2, "APPROVED", "08T01:00:00"),
        publication("t-first", 2, "APPROVED", "08T05:00:00"),
        publication("t-blocked", 3, "CHANGES_REQUESTED", "08T02:00:00"),
        publication("t-opus", 4, "APPROVED", "08T02:30:00"),
        publication("t-second", 5, "APPROVED", "08T03:00:00"),
        publication("t-third", 6, "APPROVED", "08T04:00:00"),
    ]
    rows = [row("t-early", 1, "grok-4.7"), row("t-first", 2, "grok-4.7"), row("t-blocked", 3, "grok-4.7"),
            row("t-opus", 4, "claude-opus-5-6"), row("t-second", 5, "grok-4.7"), row("t-third", 6, "grok-4.7")]
    (stats / "publications.jsonl").write_text("".join(json.dumps(p) + "\n" for p in pubs), encoding="utf-8")
    (stats / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    audit = reviewer_resolver.approval_audit_sample("grok", tmp_path, now=now)
    assert audit["schema"] == "review-approval-audit.v1"
    assert "grok-4.7" in audit["models"]
    assert [(a["task_id"], a["pr"], a["published_at"]) for a in audit["approvals"]] == [
        ("t-first", 2, "2026-12-08T01:00:00Z"), ("t-second", 5, "2026-12-08T03:00:00Z")]
    assert (audit["sampled"], audit["complete"]) == (2, True)
    monkeypatch.setitem(reviewer_resolver._SCHEDULER_POLICY["endpoints"]["grok"], "approval_audit",
                        {"sample_size": 20, "since": "2026-12-08T00:00:00Z"})
    assert [a["pr"] for a in reviewer_resolver.approval_audit_sample("grok", tmp_path, now=now)["approvals"]] == [2, 5, 6]
    with pytest.raises(ValueError, match="no approval_audit"):
        reviewer_resolver.approval_audit_sample("codex", tmp_path, now=now)


@pytest.mark.parametrize(
    ("later", "expected", "publication_suffix"),
    [
        # Malformed top-level labels: skipped, never coerced to "unknown" over the valid row.
        ({"role": ["review"]}, "sol", ""),
        ({"repo": ["machinery"]}, "sol", ""),
        ({"class": {"code": "high"}}, "sol", ""),
        ({"model": True}, "sol", ""),
        ({"status": 5}, "sol", ""),
        ({"status": "done; rm"}, "sol", ""),
        ({"harness": "bad label!"}, "sol", ""),
        ({"harness": None}, "sol", ""),
        ({"effort": ["high"]}, "sol", ""),
        ({"repo": None}, "sol", ""),
        ({"author_model": ["gpt"]}, "sol", ""),
        ({"data_class": {"public": True}}, "sol", ""),
        # Labels that are well spelled but break the persisted role, class-shape or settled-status contract.
        ({"role": "revieww"}, "sol", ""),
        ({"class": "code"}, "sol", ""),
        ({"role": "write", "class": "code/high"}, "sol", ""),
        ({"status": "running"}, "sol", ""),
        # A PR of 0, a misspelled risk or a number that overflows to infinity is not a persisted row.
        ({"pr": 0}, "sol", ""),
        # Values only the canonical row validator refuses: a PR past the signed 64-bit bound, a non-object tokens field.
        ({"pr": 2**63}, "sol", ""),
        ({"tokens": []}, "sol", ""),
        ({"class": "code/hihg"}, "sol", ""),
        (', "extra": 1e9999', "sol", ""),
        # Frozen 16-level nesting contract: a depth-17 later row is skipped; depth 16 still supersedes.
        ({"extra": _nested(16)}, "sol", ""),
        ({"extra": _nested(15)}, "grok", ""),
        # Strict JSON: a duplicate member or a NaN extension makes the later row unreadable, not a replacement.
        (', "model": "grok-4.7"', "sol", ""),
        (', "extra": NaN', "sol", ""),
        # A publication with a duplicate verdict member is unreadable, whichever value comes last.
        ({}, None, ', "verdict": "APPROVED"'),
        # A valid later review row for the same task supersedes; naming another head drops its credit.
        ({}, "grok", ""),
        ({"pinned_head": "b" * 40}, None, ""),
    ],
)
def test_recent_review_counts_malformed_later_row_never_replaces_valid_row(
    tmp_path, later, expected, publication_suffix
):
    """Defect class: a later malformed, ambiguous or over-deep ledger line erasing or transferring review credit."""
    from datetime import UTC, datetime

    from lu_machinery.review import reviewer_resolver

    stats = tmp_path / "model-stats"
    stats.mkdir()
    publication = {
        "schema": "review-publication.v1",
        "task_id": "t-sol",
        "repository": "agentic-machinery/machinery",
        "pr": 1,
        "head": _ROTATION_SHA,
        "verdict": ["APPROVED"] if publication_suffix else "APPROVED",
        "published_at": "2026-11-26T12:00:00Z",
    }
    superseding = {**_ROTATION_VALID_ROW, "model": "grok-4.7", "harness": "cursor"}
    if isinstance(later, dict):
        superseding_line = json.dumps({**superseding, **later})
    else:
        superseding_line = json.dumps(superseding)[:-1] + later + "}"
    (stats / "publications.jsonl").write_text(
        json.dumps(publication)[:-1] + publication_suffix + "}\n", encoding="utf-8"
    )
    (stats / "rows.jsonl").write_text(json.dumps(_ROTATION_VALID_ROW) + "\n" + superseding_line + "\n", encoding="utf-8")

    counts = reviewer_resolver.read_recent_review_counts(
        tmp_path, window_days=7, now=datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
    )
    assert counts == {None: {}, "sol": {CURRENT_SOL: 1}, "grok": {"grok-4.7": 1}}[expected]


def test_recent_review_counts_skips_oversized_ledger_lines_and_keeps_reading(tmp_path):
    """Defect class: an unbounded ledger line read whole, or a drained line hiding the records after it."""
    from datetime import UTC, datetime

    from lu_machinery.review import reviewer_resolver

    limit = reviewer_resolver._RECENT_REVIEW_MAX_LINE_BYTES
    stats = tmp_path / "model-stats"
    stats.mkdir()
    publication = {
        "schema": "review-publication.v1",
        "task_id": "t-sol",
        "repository": "agentic-machinery/machinery",
        "pr": 1,
        "head": _ROTATION_SHA,
        "verdict": "APPROVED",
        "published_at": "2026-11-26T12:00:00Z",
    }
    oversized_publication = {**publication, "pad": "x" * limit}
    oversized_row = {**_ROTATION_VALID_ROW, "model": "grok-4.7", "harness": "cursor", "pad": "x" * limit}
    # An oversized line first in each ledger, then valid records that must still be read.
    (stats / "publications.jsonl").write_text(
        json.dumps(oversized_publication) + "\n" + json.dumps(publication) + "\n", encoding="utf-8"
    )
    # A superseding oversized row is skipped, so the earlier valid Sol row keeps its credit.
    (stats / "rows.jsonl").write_text(
        json.dumps(oversized_row) + "\n" + json.dumps(_ROTATION_VALID_ROW) + "\n" + json.dumps(oversized_row) + "\n",
        encoding="utf-8",
    )
    now = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now) == {CURRENT_SOL: 1}
    # An oversized final line with no newline is drained to end of file without failing.
    with (stats / "rows.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("x" * (limit + 10))
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now) == {CURRENT_SOL: 1}


def test_rotation_counts_need_no_catalog_lookup(tmp_path, monkeypatch):
    """Defect class: a model or fleet catalog read failure changing review credit."""
    from datetime import UTC, datetime

    from lu_machinery.api import model_stats_rows
    from lu_machinery.review import model_catalog, reviewer_resolver

    stats = tmp_path / "model-stats"
    stats.mkdir()
    grok_head = "b" * 40
    publications = [
        {"schema": "review-publication.v1", "task_id": task, "repository": "agentic-machinery/machinery",
         "pr": pr, "head": head, "verdict": "APPROVED", "published_at": "2026-11-26T12:00:00Z"}
        for task, pr, head in (("t-sol", 1, _ROTATION_SHA), ("t-grok", 2, grok_head))
    ]
    # The writer stores the recorded spelling when its own catalog read fails (``model_id``).
    grok_row = {**_ROTATION_VALID_ROW, "task_id": "t-grok", "harness": "cursor", "model": "grok-4.7-high",
                "pr": 2, "pinned_head": grok_head}
    (stats / "publications.jsonl").write_text("".join(json.dumps(p) + "\n" for p in publications), encoding="utf-8")
    (stats / "rows.jsonl").write_text(
        json.dumps(_ROTATION_VALID_ROW) + "\n" + json.dumps(grok_row) + "\n", encoding="utf-8"
    )
    now = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
    expected = {CURRENT_SOL: 1, "grok-4.7-high": 1}
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now) == expected

    calls: list[str] = []

    def unreadable(name):
        def read(*_args, **_kwargs):
            calls.append(name)
            raise OSError(f"{name} unreadable")

        return read

    with monkeypatch.context() as patched:
        for module, name in (
            (model_stats_rows, "load_model_catalog"),
            (model_stats_rows, "model_catalog_reading"),
            (model_stats_rows, "load_fleet_repos"),
            (model_stats_rows, "fleet_catalog"),
            (model_stats_rows, "_fleet_repo_visibility"),
            (model_stats_rows, "_public_data_classes"),
            (model_catalog, "load_model_catalog"),
            (reviewer_resolver, "load_model_catalog"),
        ):
            patched.setattr(module, name, unreadable(name))
        assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now) == expected
    assert calls == []
    # The resolver maps the stored labels onto its own candidates, so the raw spelling credits Grok.
    assert reviewer_resolver._normalize_recent_review_counts(expected) == {CURRENT_SOL: 1, "grok-4.7": 1}


@pytest.mark.usefixtures("grok_review_on", "neon_code_review_on")
def test_gemini_helium_never_selected_by_any_resolver_ladder_driver_or_mechanical_role(catalog):
    """Defect class (C-12101): trial-only gemini-helium returned by any code/infra/Ukrainian/security
    review resolver, review ladder, fallback substitution, driver seat, council/approval role, or mechanical resolver."""
    # Every catalog routing role (council, review ladders, mechanical, bounded, advisor) excludes gemini-helium.
    for role_name in catalog["roles"]:
        for purpose in ("inspect", "launch"):
            resolution = resolve_role(role_name, catalog=catalog, purpose=purpose)
            for candidate in resolution.candidates:
                assert candidate.model_id != "gemini-helium", (role_name, purpose)
                assert not candidate.wire_id.startswith("gemini-helium"), (role_name, purpose, candidate.wire_id)
                assert all("gemini-helium" not in arg for arg in candidate.argv), (role_name, purpose, candidate.argv)

    # Review candidates, ladders, scheduler endpoints/allowlists, orchestrator seats, and substitutions exclude it.
    assert all(c.concrete_model != "gemini-helium" for c in REVIEW_CANDIDATES.values())
    assert all(c["model_id"] != "gemini-helium" for c in catalog["review_candidates"].values())
    for risk, rungs in catalog["review_ladders"].items():
        for rung in rungs:
            for name in rung:
                assert catalog["review_candidates"][name]["model_id"] != "gemini-helium", (risk, name)
    for endpoint_name, endpoint in catalog["review_scheduler"]["endpoints"].items():
        assert "gemini-helium" not in (endpoint.get("models") or []), endpoint_name
    for risk, models in catalog["review_scheduler"]["risk_reviewer_models"].items():
        assert "gemini-helium" not in models, risk
    for lane, seat in catalog["orchestrator_seats"].items():
        assert "gemini-helium" not in json.dumps(seat), lane
    for lane, mapping in catalog["budget_substitution_models"].items():
        assert "gemini-helium" not in json.dumps(mapping), lane

    # Code, infra, Ukrainian, and security-path review resolution never selects or traces gemini-helium,
    # including when all non-Google or all known review seats are unhealthy/unavailable.
    down_snapshot = {
        "diagnostics": {"stale": False},
        "agents": {
            "claude": {"status": "unhealthy"},
            "codex": {"status": "unhealthy"},
            "grok": {"status": "unhealthy"},
            "agy": {"status": "cool", "health": {"healthy": True}},
            "gemini": {"status": "cool", "health": {"healthy": True}},
        },
        "codex_accounts": {
            "codex:a": {"status": "unhealthy"},
            "codex:b": {"status": "unhealthy"},
        },
    }
    for profile in ("code", "infra", "ukrainian"):
        risks = ("low", "medium", "high") if profile == "ukrainian" else ("low", "medium", "high", "critical")
        for risk in risks:
            for author in (CURRENT_SOL, "claude-opus-5-6", "grok-4.7", "gemini-4-neon", "gemini-helium"):
                for snapshot in ({}, down_snapshot):
                    changed = (".github/workflows/ci-gate.yml",) if profile != "ukrainian" else ()
                    res = resolve_reviewer(
                        ResolverInputs(
                            author_model=author,
                            review_profile=profile,
                            domain=profile,
                            risk=risk,
                            changed_paths=changed,
                            routing_snapshot=snapshot,
                            claude_account=HOST_ACCOUNT,
                        ),
                        recent_review_counts={},
                    )
                    entries = [entry for entry in (res.selected, *res.trace, *res.quorum) if entry is not None]
                    assert all(entry.concrete_model != "gemini-helium" for entry in entries), (profile, risk, author)
                    assert all("gemini-helium" not in entry.invocation for entry in entries), (profile, risk, author)


@pytest.mark.parametrize("role,expected", [
    ("routine_claude", {"claude-opus-5-6": "medium", "claude-sonnet-5-6": "medium"}),
    ("routine_mechanical", {"claude-opus-5-6": "medium"}),
    ("mechanical_classification", {"claude-opus-5-6": "medium"}),
    ("readonly_recon", {"claude-opus-5-6": "medium"}),
    ("anthropic_authority_reviewer", {"claude-opus-5-6": "high"}),
])
def test_claude_job_effort_cannot_drift_between_role_receipt_and_command(role, expected):
    rows = [row for row in resolve_role(role, purpose="inspect").candidates
            if row.model_id in {"claude-opus-5-6", "claude-sonnet-5-6"}]
    assert {row.model_id: row.effort for row in rows} == expected
    for row in rows:
        assert row.argv[row.argv.index("--effort") + 1] == expected[row.model_id]
