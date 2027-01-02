"""Contract tests for the canonical, freshness-gated fleet model catalog."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from lu_machinery.agent_runtime.registry import AGENTS
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import checks
from lu_machinery.review.model_catalog import (
    ModelCatalogError,
    activity_role_refusal,
    advisory_role_policy,
    bounded_execution_policy,
    canonical_model_id,
    cursor_non_dispatch_model_refusal,
    glm_model_aliases,
    is_cursor_auto_selector,
    load_model_catalog,
    model_aliases,
    require_execution_model,
    resolve_catalog_model_id,
    resolve_glm_model,
    retired_model_refusal,
    risk_reviewer_refusal,
    runtime_model_matches_requested,
    session_model_refusal,
    unknown_model_refusal,
    validate_catalog,
)
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_opus, current_sol

CURRENT_OPUS = current_opus()
CURRENT_SOL = current_sol()


@pytest.mark.parametrize("seat,route,launcher,agent,model,effort", [
    ("openai_frontier", "native", "lu_machinery.dispatch", "codex", CURRENT_SOL, "high"),
    ("anthropic_authority", "native", "lu_machinery.dispatch", "claude", CURRENT_OPUS, "high"),
    ("mechanical_worker", "native", "lu_machinery.dispatch", "claude", "claude-haiku-5-5", "high"),
    ("bounded_worker", "native", "lu_machinery.dispatch", "codex", "gpt-6-luna", "high"),
    ("google_bounded", "native", "lu_machinery.dispatch", "agy", "gemini-4-neon-high", "high"),
])
def test_catalog_invocations_pin_supported_launchers_and_flags(seat, route, launcher, agent, model, effort):
    catalog = load_model_catalog()
    template = catalog["seats"][seat]["routes"][route]["invocation"]
    argv = shlex.split(template.format(wire_id=model))
    expected = [".venv/bin/python", "-m", launcher, "dispatch", "--agent", agent, "--model", model]
    if effort:
        expected += ["--effort", effort]
    assert argv == expected
    from lu_machinery.dispatcher.cli import build_parser

    args = build_parser().parse_args([*argv[3:],
        "--worktree", "--mode", "read-only", "--task-id", "catalog-review", "--prompt-file", "prompt.md",
    ])
    assert (args.agent, args.model, args.effort, args.task_id) == (agent, model, effort, "catalog-review")


@pytest.mark.parametrize("value", [None, "grok-4.7-build", [], [""], [" "], [1], ["grok-4.7-build", None]])
def test_runtime_model_ids_require_nonempty_strings(value):
    catalog = deepcopy(load_model_catalog())
    catalog["models"]["grok-4.7"]["runtime_model_ids"] = value
    with pytest.raises(ModelCatalogError, match="runtime_model_ids"):
        validate_catalog(catalog)


@pytest.mark.parametrize("runtime", ["claude-opus-5-6-fast", "claude-opus-5-6-FAST", "claude-opus-fast-high", "claude_opus_5_6_fast"])
def test_review_runtime_model_ids_reject_fast_variants(runtime):
    catalog = deepcopy(load_model_catalog())
    catalog["models"]["claude-opus-5-6"]["runtime_model_ids"] = [runtime]
    with pytest.raises(ModelCatalogError, match="must not admit fast review variants"):
        validate_catalog(catalog)


@pytest.mark.parametrize("requested,runtime,expected", [
    ("grok-4.7", "grok-4.7-build", True),
    ("grok-4.7-high", "grok-4.7-build", True),
    ("grok-4.7", "grok-4.7", True),
    ("grok-4.7", "grok-4.7-build-fast", False),
    ("grok-4.7", "grok-4.6", False),
    ("grok-4.7", "grok-4.7-build-extra", False),
    ("unknown", "grok-4.7-build", False),
    (CURRENT_SOL, "grok-4.7-build", False),
])
def test_runtime_substitution_matches_only_requested_model_ids(requested, runtime, expected):
    assert runtime_model_matches_requested(requested, runtime) is expected


@pytest.mark.parametrize("roles", [[], ["not-a-role"], ["document_authoring"]])
def test_candidate_suitability_roles_must_be_nonempty_and_held(roles):
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"][CURRENT_OPUS]["suitability_roles"] = roles
    with pytest.raises(ModelCatalogError, match="suitability_roles"):
        validate_catalog(catalog)


@pytest.mark.parametrize("primary", ["unknown", "openai_astra_reviewer", "gemini-4-neon-high-b"])
def test_transport_fallback_must_reference_primary_of_same_model(primary):
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"]["gemini-4-neon-high-b"]["transport_fallback_for"] = primary
    with pytest.raises(ModelCatalogError, match="transport_fallback_for"):
        validate_catalog(catalog)


@pytest.mark.parametrize("model_id", [
    model_id for model_id, entry in load_model_catalog()["models"].items()
    if entry["lifecycle"] == "retired"
])
def test_retired_models_cannot_retain_any_transport(model_id):
    catalog = deepcopy(load_model_catalog())
    catalog["models"][model_id]["transports"] = ["native_grok"]
    with pytest.raises(ModelCatalogError, match="transports must be empty for retired models"):
        validate_catalog(catalog)


@pytest.mark.parametrize(("model", "transport", "message"), [
    ("cursor:grok-4.5-high", "cursor", "is retired"),
    ("claude-opus-4.6", "native_claude", "not in the model catalog"),
    ("claude-opus-5-5", "native_codex", "no admitted native_codex transport"),
    ("gemini-4-hydrogen-medium", "native_gemini", "no admitted native_gemini transport"),
])
def test_execution_defaults_refused_by_catalog_identity_and_transport(model, transport, message):
    with pytest.raises(ModelCatalogError, match=message):
        require_execution_model(model, transport=transport)


def test_execution_default_resolves_active_selector_and_rejects_hold():
    catalog = deepcopy(load_model_catalog())
    assert require_execution_model("gpt-6.1-terra", transport="native_codex", catalog=catalog) == "gpt-6.1-terra"
    terra = catalog["models"]["gpt-6.1-terra"]
    assert terra["family"] == "openai"
    assert terra["tier"] == "frontier_practical"
    assert terra["routing_wire_ids"] == {"native_codex": "gpt-6.1-terra"}
    assert set(terra["roles"]) == {"implementation", "agentic_coding", "bounded_checks"}
    for activity in ("review", "consult"):
        assert activity_role_refusal("gpt-6.1-terra", activity, catalog=catalog)
    assert all(row["model_id"] != "gpt-6.1-terra" for row in catalog["review_candidates"].values())
    assert catalog["review_scheduler"]["endpoints"]["codex"]["models"] == ["gpt-6.3-astra"]
    assert catalog["orchestrator_seats"]["codex"]["model_id"] == CURRENT_SOL
    assert require_execution_model("gemini-4-hydrogen-low", transport="agy", catalog=catalog) == "gemini-4-hydrogen"
    catalog["models"]["gemini-4-hydrogen"]["lifecycle"] = "hold"
    with pytest.raises(ModelCatalogError, match="not admitted for execution"):
        require_execution_model("gemini-4-hydrogen-low", transport="agy", catalog=catalog)


@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
def test_retired_sonnet_cannot_reenter_a_review_ladder_or_seat(risk):
    """Defect class (#2643): a catalog edit routes a retired model again."""
    broken = deepcopy(load_model_catalog())
    broken["review_ladders"][risk].append(["claude-sonnet-5-5"])
    with pytest.raises(ModelCatalogError, match="unknown candidate"):
        validate_catalog(broken)
    broken = deepcopy(load_model_catalog())
    broken["review_candidates"][CURRENT_OPUS]["model_id"] = "claude-sonnet-5-5"
    with pytest.raises(ModelCatalogError, match="retired"):
        validate_catalog(broken)


def test_luna_worker_does_not_enter_formal_review_ladders() -> None:
    """Same-family bounded execution must never become its own formal gate."""
    catalog = load_model_catalog()
    assert "gpt-5.6-luna" not in catalog["review_candidates"]
    for ladder in catalog["review_ladders"].values():
        assert "gpt-5.6-luna" not in {candidate for rung in ladder for candidate in rung}


def test_kimi_is_absent_from_review_candidates_and_every_ladder() -> None:
    """Kimi seats admit web, UI and backend coding only (formerly a rung on every ladder); glm is pin-only."""
    catalog = load_model_catalog()
    assert "kimi-k3" not in catalog["review_candidates"]
    for ladder in catalog["review_ladders"].values():
        candidates = {candidate for rung in ladder for candidate in rung}
        assert "kimi-k3" not in candidates
        assert "glm-5.3" not in candidates


def test_generic_model_aliases_resolve_k3_256k_but_kimicc_does_not_route_it() -> None:
    """k3-256k stays a historical alias. The kimicc endpoint is gone with the Kimi execution stack (#141)."""
    aliases = model_aliases()
    assert aliases["kimi-code/k3-256k"] == "kimi-code/k3-256k"
    assert aliases["k3-256k"] == "kimi-code/k3-256k"
    assert aliases["kimi-k3-256k"] == "kimi-code/k3-256k"
    endpoints = load_model_catalog()["review_scheduler"]["endpoints"]
    assert "kimicc" not in endpoints


def test_glm_retirement_refuses_aliases_and_keeps_historical_identity() -> None:
    assert glm_model_aliases() == {}
    for alias in ("glm-5.3", "glm53", "glm"):
        assert model_aliases()[alias] == "glm-5.3"
        with pytest.raises(ModelCatalogError, match="is retired in the model catalog"):
            resolve_glm_model(alias)
    assert model_aliases()["glm52"] == "glm-5.2"


def test_runtime_registry_defaults_resolve_to_catalog_model_or_alias():
    catalog = load_model_catalog()
    known = set(catalog["models"])
    for model_id, model in catalog["models"].items():
        known.update(model.get("aliases", []))
        # A lane default may be the model's own routing wire id (the AGY default
        # gemini-4-hydrogen-medium); the loop below proves each one resolves to its row.
        known.update(wire for wire in (model.get("routing_wire_ids") or {}).values() if isinstance(wire, str))
        known.add(model_id)

    unresolved = {
        agent: entry["default_model"]
        for agent, entry in AGENTS.items()
        if entry["default_model"] not in {None, "auto"} and entry["default_model"] not in known
    }
    assert unresolved == {}
    for model_id, model in catalog["models"].items():
        assert canonical_model_id(model_id) == model_id
        for alias in model.get("aliases") or []:
            assert canonical_model_id(alias) == model_id, alias
        for wire in (model.get("routing_wire_ids") or {}).values():
            if isinstance(wire, str):
                assert canonical_model_id(wire) == model_id, wire
    # Census of every distinct resolved_model in batch_state task records on 2026-11-09:
    # 1827 fields, 14 values, zero identity changes. Display names stay unresolved.
    recorded = {
        "Grok 4.7 256K High": None,
        "gemini-3.8-flash-high": "gemini-3.8-flash-high",
        "grok-4.7-build": "grok-4.7",
        "claude-sonnet-5-5": "claude-sonnet-5-5",
        "deepseek-v4.1-flash": "deepseek-v4.1-flash",
        "unattested-harness": None,
        "unknown": None,
        "claude-opus-5-5-high": "claude-opus-5-5",
        "Composer 2.5": None,
        "claude-sonnet-5-5-high": "claude-sonnet-5-5",
        "Claude Opus 5.5 300K High": None,
        "Grok 4.7  High": None,
        "Claude Fable 5.1 300K High": None,
        "Claude Fable 5.1 300K Medium": None,
    }
    assert {value: canonical_model_id(value) for value in recorded} == recorded
    assert "echo" not in model_aliases()
    assert "blocked" not in model_aliases()


def test_fable_holds_no_review_or_advisory_role():
    """#9583 roles still bar review/advice while OO-58 parks the active model.

    C-4965 adds Fable 5.2 under the same roles as an explicit pin only.
    """
    catalog = load_model_catalog()
    for model_id in ("claude-fable-5-1", "claude-fable-5-2"):
        fable = catalog["models"][model_id]
        assert fable["lifecycle"] == "active"
        assert fable["transports"] == ["native_claude"]
        assert "replaced_by" not in fable
        assert fable["roles"] == ["long_horizon_coding", "orchestration"]
        assert all(c["model_id"] != model_id for c in catalog["review_candidates"].values())
        assert model_id not in catalog["review_scheduler"]["endpoints"]["claude"]["models"]
        assert model_id not in catalog["formal_cf_defaults"]["claude"]["family_models"]
        assert model_id not in catalog["budget_substitution_models"].get("cursor", {})
    for risk, ladder in catalog["review_ladders"].items():
        assert not any(name.startswith("claude-fable") for rung in ladder for name in rung), risk


def test_astra_6_2_is_pin_only():
    """Defect class: a pin-only model silently entering routing (operator 2026-11-17).

    Astra 6.2 runs only when a dispatch pins it: no seat, ladder, endpoint, candidate,
    substitution, default or advisory route names it, and it holds no review or consult role.
    """
    import json

    import yaml

    from lu_machinery.review.model_catalog import (
        CATALOG_PATH,
        REVIEW_ACTIVITY,
        activity_role_refusal,
    )

    astra = "gpt-6.2-astra"
    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    routing = {key: value for key, value in raw.items() if key != "models"}
    assert astra not in json.dumps(routing, default=str), "a routing section names the pin-only model"
    catalog = load_model_catalog()
    expanded = {key: value for key, value in catalog.items() if key != "models"}
    assert astra not in json.dumps(expanded, default=str), "role expansion routes the pin-only model"
    entry = catalog["models"][astra]
    assert entry["lifecycle"] == "active" and entry["transports"] == ["native_codex"]
    assert entry["efforts"] == ["high"]
    assert entry["modes"] == ["read-only"]
    activity = catalog["review_scheduler"]["activity_roles"]
    assert not set(entry["roles"]) & {*activity["review"], *activity["consult"]}
    assert activity_role_refusal(astra, REVIEW_ACTIVITY, catalog) is not None
    checks.check_model_admission("codex", astra, "read-only", {"effort": "high"}, b"")
    for mode in ("workspace-write", "danger"):
        with pytest.raises(ValueError, match="does not run in mode"):
            checks.check_model_admission("codex", astra, mode, {"effort": "high"}, b"")
    with pytest.raises(ValueError, match="holds no review"):
        checks.check_model_admission("codex", astra, "read-only", {"effort": "high", "risk": "medium"}, b"")
    # A serialized empty selector does not type the run; a scalar review flag set to "[]" still does.
    checks.check_model_admission("codex", astra, "read-only", {"effort": "high", "subject_seat": "[]"}, b"")
    for flag in ("review_mode", "risk", "review_profile", "language_lane"):
        with pytest.raises(ValueError, match="holds no review"):
            checks.check_model_admission("codex", astra, "read-only", {"effort": "high", flag: "[]"}, b"")


@pytest.mark.parametrize(
    "model", ["claude-fable-5-1", "claude-fable-5-1[1m]", "claude-fable-5-1-thinking-high", "claude-fable-5-2"]
)
@pytest.mark.parametrize("activity", ["review", "consult"])
def test_fable_is_refused_every_review_and_consult_activity(model, activity):
    """#9583: activity admission reads the catalog roles, so every Fable spelling is refused."""

    refusal = activity_role_refusal(model, activity)
    expected = "holds no review, critique or approval role" if activity == "review" else "holds no ACP ask, consult or discussion role"
    assert refusal and expected in refusal
    assert f"review_scheduler.activity_roles.{activity}" in refusal


@pytest.mark.parametrize("model", ["claude-opus-5-5", "gpt-6.3-astra", "gemini-4-neon-high"])
@pytest.mark.parametrize("activity", ["review", "consult"])
def test_opus_astra_and_reviewers_are_admitted_every_activity(model, activity):

    assert activity_role_refusal(model, activity) is None


def test_sol_consults_but_never_reviews():
    assert activity_role_refusal(CURRENT_SOL, "consult") is None
    assert "holds no review" in activity_role_refusal(CURRENT_SOL, "review")


def test_recon_models_consult_but_never_review():
    """Defect class (#2630, #4322): Astra loses write/medium-review admission or gains ordinary driver/high-effort review authority."""

    assert activity_role_refusal("gpt-6-luna", "consult") is None
    assert activity_role_refusal("gemini-4-neon-high", "consult") is None
    assert activity_role_refusal("gpt-6.3-astra", "consult") is None
    assert activity_role_refusal("gpt-6.3-astra", "review") is None
    assert "holds no review" in activity_role_refusal("gemini-4-hydrogen-medium", "review")
    assert "is retired" in activity_role_refusal("gemini-3.8-flash-high", "review")
    assert "is retired" in activity_role_refusal("gemini-4-carbon-medium", "consult")
    assert "holds no review" in activity_role_refusal("gpt-6-luna", "review")
    # #2570: the interactive CTO seat leaves ordinary driver admission intact.
    catalog = load_model_catalog()
    codex = catalog["orchestrator_seats"]["codex"]
    assert codex["model_id"] == CURRENT_SOL
    assert codex["escalate_model_id"] == CURRENT_SOL
    assert codex["cto"]["model_id"] == "gpt-6.3-astra"
    driver = subprocess.run(
        [
            "bash", "-c",
            'source "$1"; LC_PROVIDER=codex LC_MODE=driver LC_MODEL=gpt-6.3-astra LC_EFFORT=high; launcher_check_model',
            "codex-driver-admission", str(machinery_path("lib/launcher_core.sh")),
        ],
        capture_output=True, text=True, timeout=30, cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "LU_PYTHON": sys.executable},
    )
    assert driver.returncode == 4
    assert driver.stderr == "model 'gpt-6.3-astra' is not certified for the codex driver.\n"
    assert "Codex model gpt-6.3-astra rejected" in session_model_refusal("codex", "gpt-6.3-astra")
    astra63 = catalog["models"]["gpt-6.3-astra"]
    assert astra63["lifecycle"] == "active" and astra63["transports"] == ["native_codex"]
    assert astra63["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert astra63["modes"] == ["read-only", "workspace-write"]
    assert {"implementation", "document_authoring", "standard_review", "critical_review"} <= set(astra63["roles"])
    assert "ukrainian_review" not in astra63["roles"]
    assert {name for name, c in catalog["review_candidates"].items() if c["model_id"] == "gpt-6.3-astra"} == {
        "openai_astra_reviewer",
        "openai_astra_reviewer_b",
    }
    assert catalog["execution_routing"]["sol_advised_bounded"]["advisor"]["model_id"] == CURRENT_SOL
    for mode in ("read-only", "workspace-write"):
        for effort in ("low", "medium", "high", "xhigh", "max", None):
            checks.check_model_admission("codex", "gpt-6.3-astra", mode, {"effort": effort}, b"")
        with pytest.raises(ValueError, match="review_effort_refused"):
            checks.check_model_admission("codex", "gpt-6.3-astra", mode, {"effort": "high", "risk": "medium"}, b"")
    checks.check_model_admission("codex", "gpt-6.3-astra", "read-only", {"effort": "medium", "risk": "medium"}, b"")
    with pytest.raises(ValueError, match="does not run in mode"):
        checks.check_model_admission("codex", "gpt-6.3-astra", "danger", {"effort": "high"}, b"")


def test_unknown_activity_and_unknown_model():
    """An unknown id still has no activity refusal, and dispatch refuses it before any exemption.

    C-5307 restores Grok's explicit Cursor pin. Model admission recognizes its
    exact wire pin and refuses Auto and other models. A bare Claude alias is normalized
    first, so ``opus`` stays admitted. A newer minor version is not an effort suffix.
    """
    from lu_machinery.dispatcher.checks import check_model_admission

    assert activity_role_refusal("not-a-catalog-model", "review") is None
    with pytest.raises(ValueError, match="unknown activity"):
        activity_role_refusal("claude-opus-5-5", "approve")
    for mode, model in (("workspace-write", "auto"), ("read-only", "grok-4.7-build"), ("read-only", "claude-opus-5-5")):
        with pytest.raises(ValueError, match=r"cursor_auto_outside_coding_task|CURSOR_MODEL_NOT_APPROVED|CURSOR_CLAUDE_REFUSED"):
            check_model_admission("cursor", model, mode, {}, b"")
    with pytest.raises(ValueError, match=r"model grok-4\.7 is closed"):
        check_model_admission("cursor", "grok-4.7-high", "read-only", {}, b"")
    check_model_admission("claude", "opus", "read-only", {}, b"")
    check_model_admission("claude", "fable", "read-only", {}, b"")
    check_model_admission("codex", f"{CURRENT_SOL}-high", "read-only", {}, b"")
    check_model_admission("agy", "claude-opus-5-5-high", "read-only", {}, b"")
    for pin in (
        "claude-opus-5-7", "claude-sonnet-5-7", "claude-fable-5-3", "claude-opus-5-7[1m]",
        "gpt-6-luna-garbage", "gpt-6-luna-highest", "grok-4.7-builds",
    ):
        with pytest.raises(ValueError, match=re.escape(unknown_model_refusal(pin))):
            check_model_admission("codex", pin, "read-only", {}, b"")
    with pytest.raises(ValueError, match="FAST_MODEL_REFUSED"):
        check_model_admission("codex", "grok-4.7-build-fast", "read-only", {}, b"")
    with pytest.raises(ValueError, match=re.escape(unknown_model_refusal("auto"))):
        check_model_admission("codex", "auto", "read-only", {}, b"")


def test_unknown_google_ais_gemma_stays_refused_under_the_routing_override(monkeypatch):
    """Only catalogued AIS models pass; holding the kept row still refuses it."""
    from lu_machinery.ai_agent_bridge.routing_guard import RoutingGuardError, assert_model_routing_allowed

    unknown_gemma = (
        "google-ais/gemma-4-26b-a4b-it",
        "gemma-4-26b-a4b-it",
        "openrouter/google/gemma-4-26b-a4b-it",
    )
    for spelling in unknown_gemma:
        assert canonical_model_id(spelling) is None
        assert retired_model_refusal(spelling) is None
    for spelling in (unknown_gemma[0], "google-ais/gemmaX"):
        with pytest.raises(RoutingGuardError, match=re.escape(unknown_model_refusal(spelling))):
            assert_model_routing_allowed(spelling, context="probe")
    for retained in (
        "google-ais/gemma-4-31b-it", "gemma-4-31b-it", "gemma",
        "openrouter/google/gemma-4-31b-it",
    ):
        assert retired_model_refusal(retained) is None
        assert_model_routing_allowed(retained, context="probe")
    from lu_machinery.review.model_catalog import activity_role_refusal

    assert activity_role_refusal("google-ais/gemma-4-31b-it", "review") is not None
    assert activity_role_refusal("google-ais/gemma-4-31b-it", "consult") is not None
    catalog = deepcopy(load_model_catalog())
    catalog["models"]["google-ais/gemma-4-31b-it"]["lifecycle"] = "hold"
    monkeypatch.setattr("lu_machinery.review.model_catalog.load_model_catalog", lambda: catalog)
    with pytest.raises(RoutingGuardError, match="is not admitted for routing"):
        assert_model_routing_allowed("google-ais/gemma-4-31b-it", context="probe")


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda c: c["review_scheduler"].pop("activity_roles"), "activity_roles must be a mapping"),
        (lambda c: c["review_scheduler"]["activity_roles"].pop("consult"), "must define exactly"),
        (lambda c: c["review_scheduler"]["activity_roles"]["review"].append("typo_review"), "which no model holds"),
        (
            lambda c: (
                c["review_candidates"][CURRENT_OPUS].update(
                    model_id="claude-fable-5-1",
                    invocation=c["review_candidates"][CURRENT_OPUS]["invocation"].replace(
                        CURRENT_OPUS, "claude-fable-5-1"
                    ),
                ),
            ),
            rf"review_candidates\.{re.escape(CURRENT_OPUS)}: model 'claude-fable-5-1'.*holds no review",
        ),
        (
            lambda c: c["review_scheduler"]["endpoints"]["claude"]["models"].append("claude-fable-5-1"),
            r"review_scheduler\.endpoints\.claude\.models: model 'claude-fable-5-1'.*holds no review",
        ),
        (
            lambda c: c["review_scheduler"]["risk_reviewer_models"]["high"].append("claude-fable-5-1"),
            r"review_scheduler\.risk_reviewer_models\.high: model 'claude-fable-5-1'.*holds no review",
        ),
        (
            lambda c: c["models"][CURRENT_SOL]["roles"].remove("bounded_advisory_envelope"),
            rf"advisor\.model_id '{re.escape(CURRENT_SOL)}' does not hold the 'bounded_advisory_envelope' role",
        ),
    ],
    ids=["missing", "missing-activity", "unheld-role", "candidate", "endpoint", "risk-model", "advisor"],
)
def test_catalog_requires_activity_roles_for_reviewers_and_the_advisor(mutate, message):
    catalog = deepcopy(load_model_catalog())
    mutate(catalog)
    with pytest.raises(ModelCatalogError, match=message):
        validate_catalog(catalog)


def test_catalog_rejects_a_high_ladder_seat_outside_risk_reviewer_models():
    """#9538: the high ladder can list only the models risk_reviewer_models.high names."""
    broken = deepcopy(load_model_catalog())
    broken["review_scheduler"]["risk_reviewer_models"]["high"].remove("gemini-4-neon")
    with pytest.raises(
        ModelCatalogError,
        match=rf"review_ladders\.high candidate 'gemini-4-neon-high'.*performed only by xai-grok5, gpt-6\.3-astra, {CURRENT_OPUS}",
    ):
        validate_catalog(broken)


def test_risk_reviewer_models_names_active_reviewers_at_high():
    """The high-risk model allowlist contains all active review peers (no Sol, #4322)."""
    catalog = load_model_catalog()
    assert catalog["review_scheduler"]["risk_reviewer_models"] == {
        "high": ["gemini-4-neon", "xai-grok5", "gpt-6.3-astra", CURRENT_OPUS, "grok-4.7"],
    }
    assert risk_reviewer_refusal("gemini-4-neon-high", "high", catalog) is None
    assert risk_reviewer_refusal("grok-4.7", "high", catalog) is None
    assert risk_reviewer_refusal(CURRENT_OPUS, "high", catalog) is None
    assert risk_reviewer_refusal("gpt-6.3-astra", "HIGH", catalog) is None
    assert "performed only by" in risk_reviewer_refusal(CURRENT_SOL, "HIGH", catalog)
    assert "performed only by" in risk_reviewer_refusal("claude-sonnet-5-5", "high", catalog)
    for risk in ("medium", "low"):
        assert risk_reviewer_refusal("claude-sonnet-5-5", risk, catalog) is None


@pytest.mark.parametrize(
    "value,match",
    [
        ({"urgent": [CURRENT_SOL]}, "unknown risk"),
        ({"high": []}, "non-empty list"),
        ({"high": ["no-such-model"]}, "unknown model"),
        ({"high": ["deepseek-v4-pro"]}, "retired model|DeepSeek"),
    ],
)
def test_catalog_rejects_malformed_risk_reviewer_models(value, match):
    broken = deepcopy(load_model_catalog())
    broken["review_scheduler"]["risk_reviewer_models"] = value
    with pytest.raises(ModelCatalogError, match=match):
        validate_catalog(broken)


def test_catalog_refuses_gemini_on_other_review_transport():
    broken = deepcopy(load_model_catalog())
    broken["review_candidates"]["google_review"] = {
        **broken["review_candidates"]["openai_astra_reviewer"],
        "model_id": "gemini-4-neon",
    }
    with pytest.raises(ModelCatalogError, match="requires the native AGY route"):
        validate_catalog(broken)


def test_catalog_rejects_learner_content_as_a_code_closeout_profile():
    broken = deepcopy(load_model_catalog())
    broken["review_candidates"]["openai_astra_reviewer"]["review_profiles"].append("content")
    with pytest.raises(ModelCatalogError, match="unsupported review profiles"):
        validate_catalog(broken)


def test_catalog_rejects_unknown_candidate_model_reference():
    broken = deepcopy(load_model_catalog())
    broken["review_candidates"][CURRENT_OPUS]["model_id"] = "missing-model"
    with pytest.raises(ModelCatalogError, match="unknown model"):
        validate_catalog(broken)


def test_catalog_rejects_missing_risk_ladder():
    broken = deepcopy(load_model_catalog())
    del broken["review_ladders"]["critical"]
    with pytest.raises(ModelCatalogError, match="define exactly"):
        validate_catalog(broken)


def test_catalog_rejects_candidate_transport_not_supported_by_model():
    broken = deepcopy(load_model_catalog())
    broken["review_candidates"][CURRENT_OPUS]["transport"] = "native_codex"
    with pytest.raises(ModelCatalogError, match="is not listed"):
        validate_catalog(broken)


# GROK-CANCEL-1110: the live catalog has no Cursor seat (its only pin, grok-4.7, is retired).
# The seat validator still guards a future operator-approved pin, so these cases install one
# simulated approved pin and its seat, then mutate that seat.
_SIMULATED_CURSOR_PIN = CURRENT_SOL


def _cursor_seat(pin: str, family: str) -> dict:
    return {
        "model_id": pin,
        "effort": "high",
        "escalate_model_id": CURRENT_SOL,
        "escalate_effort": "high",
        "escalate_when": "deep_single_shot_or_architecture",
        "auto_allowlist": [pin],
        "auto_scope": "write_implementation_dispatch_with_green_dor",
        "attestation_rule": "driver_of_record_requires_attested_resolved_model",
        "unknown_auto_family_resolution": "cursor_family",
        "unknown_auto_union_families": [family],
    }


def _catalog_with_approved_cursor_pin(monkeypatch, pin: str = _SIMULATED_CURSOR_PIN) -> dict:
    from lu_machinery.review import model_catalog as model_catalog_module

    monkeypatch.setattr(model_catalog_module, "_cursor_role_pins", lambda _catalog: (pin,))
    catalog = deepcopy(load_model_catalog())
    catalog["orchestrator_seats"]["cursor"] = _cursor_seat(pin, catalog["models"][pin]["family"])
    return catalog


def test_catalog_rejects_cursor_orchestrator_without_allowlist(monkeypatch):
    broken = _catalog_with_approved_cursor_pin(monkeypatch)
    del broken["orchestrator_seats"]["cursor"]["auto_allowlist"]
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.auto_allowlist"):
        validate_catalog(broken)


def test_catalog_rejects_cursor_orchestrator_foreign_allowlist_entry(monkeypatch):
    # Reviewer mutation (a): adding kimi-code/k3 to allowlist must fail
    broken = _catalog_with_approved_cursor_pin(monkeypatch)
    broken["orchestrator_seats"]["cursor"]["auto_allowlist"].append("kimi-code/k3")
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.auto_allowlist must equal exactly"):
        validate_catalog(broken)

    broken_foreign = _catalog_with_approved_cursor_pin(monkeypatch)
    broken_foreign["orchestrator_seats"]["cursor"]["auto_allowlist"] = ["grok-4.6", "claude-sonnet-5"]
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.auto_allowlist must equal exactly"):
        validate_catalog(broken_foreign)


def test_catalog_rejects_cursor_orchestrator_without_or_weakened_attestation_rule(monkeypatch):
    broken = _catalog_with_approved_cursor_pin(monkeypatch)
    del broken["orchestrator_seats"]["cursor"]["attestation_rule"]
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.attestation_rule"):
        validate_catalog(broken)

    # Reviewer mutation (b): replacing attestation_rule with driver_of_record_allows_unknown must fail
    broken_weak = _catalog_with_approved_cursor_pin(monkeypatch)
    broken_weak["orchestrator_seats"]["cursor"]["attestation_rule"] = "driver_of_record_allows_unknown"
    with pytest.raises(
        ModelCatalogError,
        match=r"orchestrator_seats\.cursor\.attestation_rule must be 'driver_of_record_requires_attested_resolved_model'",
    ):
        validate_catalog(broken_weak)


def test_cursor_orchestrator_auto_resolves_to_cursor_family(monkeypatch):
    live = load_model_catalog()
    assert "cursor" not in live["orchestrator_seats"]
    models = live["models"]
    assert models["grok-4.6"]["family"] == "xai"
    assert models["composer-2.5"]["family"] == "moonshot"
    catalog = _catalog_with_approved_cursor_pin(monkeypatch)
    cursor_seat = catalog["orchestrator_seats"]["cursor"]
    validate_catalog(catalog)
    assert cursor_seat["unknown_auto_family_resolution"] == "cursor_family"

    # Reject missing unknown_auto_family_resolution
    broken_missing_res = deepcopy(catalog)
    del broken_missing_res["orchestrator_seats"]["cursor"]["unknown_auto_family_resolution"]
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.unknown_auto_family_resolution"):
        validate_catalog(broken_missing_res)

    # Reject invalid unknown_auto_family_resolution
    broken_invalid_res = deepcopy(catalog)
    broken_invalid_res["orchestrator_seats"]["cursor"]["unknown_auto_family_resolution"] = "single_family"
    with pytest.raises(
        ModelCatalogError, match=r"orchestrator_seats\.cursor\.unknown_auto_family_resolution must be 'cursor_family'"
    ):
        validate_catalog(broken_invalid_res)

    # Reject missing unknown_auto_union_families
    broken_missing_fams = deepcopy(catalog)
    del broken_missing_fams["orchestrator_seats"]["cursor"]["unknown_auto_union_families"]
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.unknown_auto_union_families"):
        validate_catalog(broken_missing_fams)

    # Reject mismatched unknown_auto_union_families (e.g. wrong family or missing family)
    broken_mismatched_fams = deepcopy(catalog)
    broken_mismatched_fams["orchestrator_seats"]["cursor"]["unknown_auto_union_families"] = ["xai", "moonshot"]
    with pytest.raises(
        ModelCatalogError,
        match=r"orchestrator_seats\.cursor\.unknown_auto_union_families must match allowlist model families",
    ):
        validate_catalog(broken_mismatched_fams)


@pytest.mark.parametrize("model_id", ["auto", "Auto", "cursor:auto", "grok-4.7-fast", "grok-4.6", "kimi-code/k3"])
def test_catalog_rejects_cursor_orchestrator_without_concrete_allowlisted_pin(model_id: str, monkeypatch):
    broken = _catalog_with_approved_cursor_pin(monkeypatch)
    broken["orchestrator_seats"]["cursor"]["model_id"] = model_id
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.model_id must be a concrete pin"):
        validate_catalog(broken)


def test_catalog_accepts_each_allowlisted_cursor_orchestrator_pin(monkeypatch):
    # The live allowlist is empty: the retired Grok seat no longer validates (GROK-CANCEL-1110).
    historical = deepcopy(load_model_catalog())
    historical["orchestrator_seats"]["cursor"] = _cursor_seat("grok-4.7", "xai")
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.auto_allowlist must equal exactly \[\]"):
        validate_catalog(historical)
    # An approved pin and its seat validate.
    validate_catalog(_catalog_with_approved_cursor_pin(monkeypatch))


@pytest.mark.parametrize("scope", [None, "any", "driver_seat"])
def test_catalog_rejects_cursor_orchestrator_missing_or_widened_auto_scope(scope: str | None, monkeypatch):
    broken = _catalog_with_approved_cursor_pin(monkeypatch)
    if scope is None:
        del broken["orchestrator_seats"]["cursor"]["auto_scope"]
    else:
        broken["orchestrator_seats"]["cursor"]["auto_scope"] = scope
    with pytest.raises(ModelCatalogError, match=r"orchestrator_seats\.cursor\.auto_scope"):
        validate_catalog(broken)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("auto", True),
        ("Auto", True),
        (" AUTO ", True),
        ("cursor:auto", True),
        ("cursor/Auto", True),
        ("default", True),
        (None, False),
        ("", False),
        ("grok-4.7", False),
        ("grok-4.7-high", False),
        ("composer-2.5", False),
        ("autonomous", False),
    ],
)
def test_is_cursor_auto_selector(model: str | None, expected: bool):
    assert is_cursor_auto_selector(model) is expected


@pytest.mark.parametrize(
    ("model", "code"),
    [
        (None, "cursor_model_unpinned"),
        ("  ", "cursor_model_unpinned"),
        ("auto", "cursor_auto_outside_coding_task"),
        ("Cursor:Auto", "cursor_auto_outside_coding_task"),
        ("default", "cursor_auto_outside_coding_task"),
        ("composer-2.5-fast", "cursor_model_not_approved"),
        ("composer-2.5[fast=true]", "cursor_model_not_approved"),
        ("composer-2.5[arbitrary=value]", "cursor_model_not_approved"),
        ("grok-4.7-fast", "cursor_model_not_approved"),
        ("claude-opus-5-5", "cursor_model_not_approved"),
    ],
)
def test_cursor_non_dispatch_model_refusal_is_typed(model: str | None, code: str, monkeypatch):
    # Live catalog: Cursor has no approved pin, so every model is refused with that typed reason.
    live = cursor_non_dispatch_model_refusal(model)
    assert live is not None
    assert "(cursor_no_approved_model_pin)" in live
    # With an approved pin the finer typed refusals still apply.
    catalog = _catalog_with_approved_cursor_pin(monkeypatch)
    refusal = cursor_non_dispatch_model_refusal(model, catalog)
    assert refusal is not None
    assert f"({code})" in refusal
    assert f"pin {_SIMULATED_CURSOR_PIN}" in refusal


@pytest.mark.parametrize("model", ["grok-4.7", "grok-4.7-high"])
def test_cursor_non_dispatch_model_refusal_requires_a_driver_pin_context(model: str, monkeypatch):
    refusal = cursor_non_dispatch_model_refusal(model)
    assert refusal is not None
    assert "(cursor_no_approved_model_pin)" in refusal
    # A driver context admits the restored exact wire pin, never its bare selector.
    catalog = _catalog_with_approved_cursor_pin(monkeypatch)
    if model == "grok-4.7-high":
        assert cursor_non_dispatch_model_refusal(model, catalog) is None
    else:
        assert "(cursor_model_not_approved)" in cursor_non_dispatch_model_refusal(model, catalog)
    assert cursor_non_dispatch_model_refusal(_SIMULATED_CURSOR_PIN, catalog) is None


def test_catalog_rejects_cursor_auto_as_formal_review_identity():
    # In review_scheduler.endpoints
    # #9488: the Cursor endpoint is formal only for an explicit, policy-admitted
    # pin; Composer (Kimi lineage) stays non-eligible.
    broken_ep = deepcopy(load_model_catalog())
    broken_ep["review_scheduler"]["endpoints"]["cursor"]["models"] = ["composer-2.5"]
    with pytest.raises(ModelCatalogError, match="references retired model"):
        validate_catalog(broken_ep)
    # #2133 moves the xAI seat to the native grok CLI, so the Cursor endpoint pins no formal reviewer;
    # turning it back on without an exact pin must still fail.
    assert load_model_catalog()["review_scheduler"]["endpoints"]["cursor"]["formal_review_eligible"] is False
    unpinned_ep = deepcopy(load_model_catalog())
    unpinned_ep["review_scheduler"]["endpoints"]["cursor"]["formal_review_eligible"] = True
    unpinned_ep["review_scheduler"]["endpoints"]["cursor"]["models"] = []
    with pytest.raises(ModelCatalogError, match=r"review_scheduler\.endpoints\.cursor needs an explicit models pin"):
        validate_catalog(unpinned_ep)

    broken_ep_models = deepcopy(load_model_catalog())
    broken_ep_models["review_scheduler"]["endpoints"]["cursor"]["models"] = ["auto"]
    with pytest.raises(ModelCatalogError, match=r"cannot treat 'auto' as a formal review identity"):
        validate_catalog(broken_ep_models)

    # In formal_cf_defaults
    broken_cf = deepcopy(load_model_catalog())
    broken_cf["formal_cf_defaults"]["cursor"] = {"model_id": "auto", "effort": "high"}
    with pytest.raises(ModelCatalogError, match=r"cannot use 'auto' as formal CF default"):
        validate_catalog(broken_cf)

    # In review_candidates (cursor transport)
    broken_rc = deepcopy(load_model_catalog())
    broken_rc["review_candidates"]["cursor-auto"] = {
        "model_id": "auto",
        "route": "cursor",
        "transport": "cursor",
        "invocation": ".venv/bin/python scripts/dispatch.py dispatch --agent cursor",
        "review_profiles": ["code", "infra"],
        "capabilities": ["code_review"],
    }
    with pytest.raises(ModelCatalogError, match=r"requires a concrete Cursor model id, not 'auto'"):
        validate_catalog(broken_rc)

    # In review_candidates (generic transport)
    broken_rc_gen = deepcopy(load_model_catalog())
    broken_rc_gen["review_candidates"]["grok-auto"] = {
        "model_id": "auto",
        "route": "grok",
        "transport": "native_grok",
        "invocation": ".venv/bin/python scripts/dispatch.py dispatch --agent cursor",
        "review_profiles": ["code", "infra"],
        "capabilities": ["code_review"],
    }
    with pytest.raises(ModelCatalogError, match=r"cannot use 'auto' as a formal review candidate"):
        validate_catalog(broken_rc_gen)


def test_catalog_enforces_quality_floor_and_homogeneous_rungs():
    broken = deepcopy(load_model_catalog())
    broken["models"]["gemini-4-neon"]["tier"] = "economical"
    with pytest.raises(ModelCatalogError, match="improves quality in a later rung"):
        validate_catalog(broken)
    broken["review_ladders"]["critical"] = [["gemini-4-neon-high", CURRENT_OPUS]]
    with pytest.raises(ModelCatalogError, match="mixes quality tiers"):
        validate_catalog(broken)


@pytest.mark.parametrize(
    ("field", "member"),
    [
        ("task_types", "bounded_investigation"),
        ("prohibited_decisions", "security"),
        ("escalation_triggers", "final_disposition"),
    ],
)
def test_catalog_rejects_luna_safety_set_member_removal(field, member):
    broken = deepcopy(load_model_catalog())
    broken["execution_routing"]["sol_advised_bounded"]["preferred_worker"][field].remove(member)

    with pytest.raises(ModelCatalogError, match=rf"preferred_worker\.{field} must include exactly"):
        validate_catalog(broken)


@pytest.mark.parametrize(
    ("section", "field", "operation", "value", "message"),
    [
        ("advisor", "model_id", "set", "missing-model", "advisor.model_id references unknown model"),
        ("preferred_worker", "model_id", "set", "poolside/laguna-m.1", "preferred_worker.model_id must reference an active model"),
        ("autonomous_fallback", "model_id", "set", "missing-model", "autonomous_fallback.model_id references unknown model"),
        ("preferred_worker", "escalate_to", "set", "missing-model", "preferred_worker.escalate_to references unknown model"),
        ("advisor", "effort", "set", "ultra", "advisor.effort must be one of"),
        ("preferred_worker", "effort", "set", "ultra", "preferred_worker.effort must be one of"),
        ("autonomous_fallback", "effort", "set", "ultra", "autonomous_fallback.effort must be one of"),
        ("advisor", "role", "set", "unbounded", "advisor.role must be"),
        (
            "advisor",
            "output_fields",
            "set",
            ["task_contract", "constraints", "risk_boundaries", "acceptance_evidence", "escalation_triggers"],
            "output_fields must be exactly",
        ),
        ("advisor", "output_fields", "delete", None, "advisor must define exactly"),
        (
            "preferred_worker",
            "requires",
            "set",
            ["complete_advisory_envelope"],
            "requires must bind",
        ),
        (
            "preferred_worker",
            "escalation_triggers",
            "set",
            ["unresolved_consequential_ambiguity", "broader_integration", "final_disposition"],
            "must include",
        ),
        ("preferred_worker", "prohibited_decisions", "delete", None, "preferred_worker must define exactly"),
        ("review_boundary", "advisory_family", "set", "anthropic", "must match the advisor model family"),
        ("review_boundary", "advisory_satisfies_cross_family_review", "set", True, "must remain false"),
        ("review_boundary", "independent_cross_family_review_required", "set", False, "must remain true"),
    ],
)
def test_catalog_rejects_malformed_sol_advised_route(
    section, field, operation, value, message
):
    broken = deepcopy(load_model_catalog())
    target = broken["execution_routing"]["sol_advised_bounded"][section]
    if operation == "delete":
        del target[field]
    else:
        target[field] = value

    with pytest.raises(ModelCatalogError, match=message):
        validate_catalog(broken)


def test_bounded_policy_reads_the_one_advisory_roles_entry():
    """Defect: the envelope loader kept its own fence, route and fields, so a catalog change broke dispatch."""
    catalog = load_model_catalog()
    entry = catalog["advisory_roles"]["bounded_advisory_envelope"]
    advisor = catalog["execution_routing"]["sol_advised_bounded"]["advisor"]
    policy = bounded_execution_policy(catalog)
    assert (policy.advisor_role, policy.advisor_route, policy.advisor_fence) == (
        "bounded_advisory_envelope", "advisory_roles.bounded_advisory_envelope", entry["fence"],
    )
    assert list(policy.advisor_output_fields) == entry["output_fields"] == advisor["output_fields"]
    assert advisor["effort"] == entry["effort"]
    assert policy.advisor_model_id in advisory_role_policy("bounded_advisory_envelope", catalog).advisor_models


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda c: c["advisory_roles"].pop("bounded_advisory_envelope"), "advisory_roles must define exactly"),
        (lambda c: c.pop("advisory_roles"), "advisory_roles must be a mapping"),
        (lambda c: c.update(advisory_roles=None), "advisory_roles must be a mapping"),
        (lambda c: c["advisory_roles"]["bounded_advisory_envelope"].update(fence="other"), "fence must be"),
        (
            lambda c: c["advisory_roles"]["bounded_advisory_envelope"].update(effort="medium"),
            "advisor must agree with advisory_roles.bounded_advisory_envelope",
        ),
        (
            lambda c: c["execution_routing"]["sol_advised_bounded"]["advisor"].update(effort="medium"),
            "advisor must agree with advisory_roles.bounded_advisory_envelope",
        ),
    ],
    ids=["role-missing", "section-missing", "section-null", "fence", "entry-effort", "advisor-effort"],
)
def test_catalog_holds_the_bounded_envelope_role_and_advisor_in_agreement(mutate, message):
    broken = deepcopy(load_model_catalog())
    mutate(broken)
    with pytest.raises(ModelCatalogError, match=message):
        validate_catalog(broken)


def test_catalog_refuses_a_direct_bounded_worker_route():
    """#9275: a restored ``direct_worker`` route fails validation (operator decision 2026-09-30)."""
    broken = deepcopy(load_model_catalog())
    broken["execution_routing"]["sol_advised_bounded"]["direct_worker"] = {
        "model_id": "gpt-6-luna",
        "effort": "high",
        "task_types": ["recon"],
        "constraints": ["objective_scope_ceiling"],
    }
    with pytest.raises(ModelCatalogError, match="sol_advised_bounded must define exactly"):
        validate_catalog(broken)


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        ("gpt-6-luna", "gpt-6-luna"),
        ("GPT-6-Luna", "gpt-6-luna"),
        ("codex:gpt-6-luna", "gpt-6-luna"),
        ("openai/gpt-6-luna", "gpt-6-luna"),
        ("gpt-6-luna-high", "gpt-6-luna"),
        ("gemini-3.8-flash", "gemini-3.8-flash-high"),
        ("gemini-3.8-flash-low", "gemini-3.8-flash-high"),
        ("claude-opus-5-5[1m]", "claude-opus-5-5"),
        ("claude-opus-5-6", "claude-opus-5-6"),
        ("claude-opus-5-7", None),
        ("claude-sonnet-5-6", "claude-sonnet-5-6"),
        ("claude-sonnet-5-7", None),
        ("claude-fable-5-3", None),
        ("claude-opus-5-6[1m]", "claude-opus-5-6"),
        ("claude-opus-5-7[1m]", None),
        ("claude-opus-5-5-thinking-xhigh", "claude-opus-5-5"),
        ("gpt-6-luna-highest", None),
        ("grok-4.7-build", "grok-4.7"),
        ("grok-4.7-build-fast", None),
        ("grok-4.7-cursor-fallback", None),
        ("claude-opus-5-5-agy", None),
        ("claude-sonnet-5-5-agy", None),
        (f"{CURRENT_SOL}-high", CURRENT_SOL),
        ("claude-fable-5-1-thinking-high", "claude-fable-5-1"),
        ("claude-opus-5-5-high", "claude-opus-5-5"),
        ("claude-fable-5-2", "claude-fable-5-2"),
        ("claude-fable-5-2[1m]", "claude-fable-5-2"),
        ("not-a-model", None),
        (None, None),
    ],
)
def test_canonical_model_id_resolves_aliases_prefixes_and_variants(spelling, expected):
    assert canonical_model_id(spelling) == expected


def test_budget_substitution_table_admits_cursor_slugs_and_rejects_gpt6():
    """#8855: GPT-6 stays native Codex. D-129 (#10464): Opus has no Cursor substitution row.

    GROK-CANCEL-1110: the Cursor row held only retired Grok, so Cursor has no substitution row.
    """
    catalog = load_model_catalog()
    table = catalog["budget_substitution_models"]
    assert "cursor" not in table
    assert table["codex"][CURRENT_SOL] == CURRENT_SOL
    broken = deepcopy(catalog)
    broken["budget_substitution_models"]["cursor"] = {CURRENT_SOL: CURRENT_SOL}
    with pytest.raises(ModelCatalogError, match=re.escape(CURRENT_SOL)):
        validate_catalog(broken)


@pytest.mark.parametrize(
    ("model", "retired_id"),
    [
        ("gpt-6-sol", "gpt-6-sol"),
        ("gpt-6-astra", "gpt-6-astra"),
        ("cursor:openai/GPT-6-Astra", "gpt-6-astra"),
        ("gpt-6-sol-high", "gpt-6-sol"),
    ],
)
def test_retired_model_refusal_names_id_and_replacement(model, retired_id):
    refusal = retired_model_refusal(model)
    assert refusal == f"model {model!r} is retired in the model catalog ({retired_id}); use {CURRENT_SOL}"


@pytest.mark.parametrize("model", [None, "", CURRENT_SOL, f"{CURRENT_SOL}-high", "gpt-6-luna", "claude-opus-5-5", "auto"])
def test_retired_model_refusal_admits_non_retired_ids(model):
    assert retired_model_refusal(model) is None


@pytest.mark.parametrize(
    ("model", "prefix", "kind"),
    [
        ("claude-opus-5-7", "claude-opus-5", "retired"),
        ("claude-sonnet-5-7", "claude-sonnet-5", "retired"),
        ("claude-fable-5-3", "claude-fable-5", "retired"),
        ("gemma-4-26b-a4b-it", "google-ais/gemma-4-31b-it", "active"),
        ("google-ais/gemma-4-26b-a4b-it", "google-ais/gemma-4-31b-it", "active"),
        ("openrouter/google/gemma-4-26b-a4b-it", "google-ais/gemma-4-31b-it", "active"),
        ("composer-2.5-fast", "composer-2.5", "retired"),
        ("gpt-6-astra-extra", "gpt-6-astra", "retired"),
    ],
)
def test_retired_model_refusal_refuses_an_unknown_spelling_of_a_retired_or_red_team_prefix(model, prefix, kind):
    """An unknown extension keeps no identity, and the retired or red-team owner still refuses it."""
    assert canonical_model_id(model) is None
    refusal = retired_model_refusal(model)
    if kind == "active":
        assert refusal is None
    elif kind == "retired":
        assert refusal == f"model {model!r} names no catalog model; its prefix {prefix} is retired in the model catalog"
    else:
        assert refusal == (
            f"model {model!r} names no catalog model; its prefix {prefix} is restricted to red-team review (#10437)"
        )


def test_replaced_by_must_sit_on_retired_model_and_name_active_model():
    broken = deepcopy(load_model_catalog())
    broken["models"]["gpt-6-luna"]["replaced_by"] = CURRENT_SOL
    with pytest.raises(ModelCatalogError, match="replaced_by is only valid on retired models"):
        validate_catalog(broken)
    broken = deepcopy(load_model_catalog())
    broken["models"]["gpt-6-sol"]["replaced_by"] = "gpt-6-astra"
    with pytest.raises(ModelCatalogError, match="replaced_by must reference an active model"):
        validate_catalog(broken)


@pytest.mark.parametrize(
    ("model", "canonical"),
    [(None, None), ("unknown", None), ("cursor:claude-fable-5-1-thinking-high", "claude-fable-5-1"),
     ("claude-fable-5[1m]", "claude-fable-5"), ("k3", "kimi-code/k3")]
)
def test_catalog_identity_resolves_longest_id_and_preserves_retirement(model, canonical):
    assert resolve_catalog_model_id(model) == canonical


@pytest.mark.parametrize("flag", ["--model {}", "--model={}", "-m {}", "--to-model {}", "--to-model={}"])
@pytest.mark.parametrize("model", ["claude-fable-5", "claude-sonnet-5-5", "unknown-model"])
def test_reviewer_invocation_cannot_hide_a_retired_pin_behind_active_metadata(flag, model):
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"][CURRENT_OPUS]["invocation"] = "dispatch.py " + flag.format(model)
    with pytest.raises(ModelCatalogError, match="invocation model does not match"):
        validate_catalog(catalog)


@pytest.mark.parametrize("invocation", [
    "dispatch.py --model claude-opus-5-6 --to-model=claude-fable-5",
    "dispatch.py -m claude-fable-5 --model=claude-opus-5-6",
    "dispatch.py --model",
    "dispatch.py --model=",
])
def test_reviewer_invocation_checks_every_model_token(invocation):
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"][CURRENT_OPUS]["invocation"] = invocation
    with pytest.raises(ModelCatalogError, match="invocation model does not match"):
        validate_catalog(catalog)


@pytest.mark.parametrize("flag", ["--model '{}'", "--model={}", "-m {}", "--to-model {}", "--to-model={}"])
def test_reviewer_invocation_accepts_matching_catalog_aliases(flag):
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"][CURRENT_OPUS]["invocation"] = "dispatch.py " + flag.format(
        f"{CURRENT_OPUS}-high"
    )
    validate_catalog(catalog)


@pytest.mark.parametrize("prefix", [
    ".venv/bin/python -m lu_machinery.dispatcher.cli dispatch",
    ".venv/bin/python -u -m lu_machinery.dispatcher.cli dispatch",
    ".venv/bin/python scripts/dispatch.py dispatch",
])
@pytest.mark.parametrize("flag", ["--model", "-m"])
@pytest.mark.parametrize("model", [CURRENT_OPUS, "claude-fable-5"])
def test_python_module_selection_is_not_a_model_pin(prefix, flag, model):
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"][CURRENT_OPUS]["invocation"] = (
        f"{prefix} --agent claude {flag} {model}"
    )
    if model == CURRENT_OPUS:
        validate_catalog(catalog)
    else:
        with pytest.raises(ModelCatalogError, match="invocation model does not match"):
            validate_catalog(catalog)


def test_reviewer_invocation_rejects_malformed_shell_quoting():
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"][CURRENT_OPUS]["invocation"] = "dispatch.py --model 'claude-opus-5-6"
    with pytest.raises(ModelCatalogError, match="invocation is malformed"):
        validate_catalog(catalog)


@pytest.mark.parametrize("model", ["grok-4.6", "unknown-model", ""])
def test_orchestrator_seat_rejects_unroutable_fallback_model(model):
    catalog = deepcopy(load_model_catalog())
    catalog["orchestrator_seats"]["claude"]["fallback_model_id"] = model
    with pytest.raises(ModelCatalogError, match="fallback_model_id"):
        validate_catalog(catalog)


def test_catalog_cli_help_explains_lookup_and_side_effects(monkeypatch, capsys):
    from lu_machinery.review.model_catalog import _main

    monkeypatch.setattr("sys.argv", ["model_catalog", "--help"])
    with pytest.raises(SystemExit) as exc:
        _main()
    assert exc.value.code == 0
    output = capsys.readouterr().out
    for text in ("--resolve-glm-model", "default", "Examples:", "no writes", "Exit codes:", "Related:"):
        assert text in output


@pytest.mark.parametrize(("model", "retired_id", "successor"), [
    ("gpt-6-sol", "gpt-6-sol", CURRENT_SOL),
    ("gpt-5.6-sol", "gpt-5.6-sol", CURRENT_SOL),
    ("claude-fable-5", "claude-fable-5", "claude-fable-5-1"),
    ("claude-fable-5[1m]", "claude-fable-5", "claude-fable-5-1"),
])
def test_catalog_cli_retired_model_prints_only_refusal(model, retired_id, successor):
    result = subprocess.run(
        [sys.executable, "-m", "lu_machinery.review.model_catalog", "--check-retired-model", model],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == (
        f"model {model!r} is retired in the model catalog ({retired_id}); use {successor}\n"
    )


@pytest.mark.parametrize("model", [CURRENT_SOL, "claude-opus-5-5", "unknown-model"])
def test_catalog_cli_non_retired_model_exits_silently(model):
    result = subprocess.run(
        [sys.executable, "-m", "lu_machinery.review.model_catalog", "--check-retired-model", model],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == 0
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize("model", [
    "claude-fable-5",
    "grok-4.6",
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-sonnet-5",
    "gemini-3.7-flash-high",
    "gemini-3.6-flash-high",
    "gemini-3.5-flash-high",
    "glm-5.2",
    "deepseek-v4-pro",
    "claude-sonnet-4.6-thinking",
    "claude-opus-4.6-thinking",
    "gpt-oss-120b",
    "deepseek-v4.1-flash",
])
@pytest.mark.parametrize("reference", ["candidate", "endpoint", "default", "escalation", "family", "substitution_source", "substitution_target"])
def test_catalog_rejects_retired_and_rule_excluded_executable_references(model, reference):
    catalog = deepcopy(load_model_catalog())
    if reference == "candidate":
        catalog["review_candidates"][CURRENT_OPUS]["model_id"] = model
    elif reference == "endpoint":
        catalog["review_scheduler"]["endpoints"]["claude"]["models"].append(model)
    elif reference == "default":
        catalog["formal_cf_defaults"]["claude"]["model_id"] = model
    elif reference == "escalation":
        catalog["formal_cf_defaults"]["claude"]["escalate_model_id"] = model
    elif reference == "family":
        catalog["formal_cf_defaults"]["claude"]["family_models"].append(model)
    elif reference == "substitution_source":
        catalog["budget_substitution_models"]["codex"][model] = CURRENT_SOL
    else:
        catalog["budget_substitution_models"]["codex"][CURRENT_SOL] = model
    with pytest.raises(ModelCatalogError):
        validate_catalog(catalog)


def test_deepseek_flash_catalog_class_is_opencode_execution_only():
    model = "deepseek-v4.1-flash"
    assert require_execution_model(model, transport="opencode") == model
    for transport in ("cursor", "codex"):
        with pytest.raises(ModelCatalogError, match="requires the opencode transport"):
            require_execution_model(model, transport=transport)

    catalog = load_model_catalog()
    for reference in ("candidate", "default", "escalation", "family", "endpoint", "substitution_source", "substitution_target"):
        changed = deepcopy(catalog)
        if reference == "candidate":
            changed["review_candidates"][CURRENT_OPUS]["model_id"] = model
        elif reference == "default":
            changed["formal_cf_defaults"]["claude"]["model_id"] = model
        elif reference == "escalation":
            changed["formal_cf_defaults"]["claude"]["escalate_model_id"] = model
        elif reference == "family":
            changed["formal_cf_defaults"]["claude"]["family_models"].append(model)
        elif reference == "endpoint":
            changed["review_scheduler"]["endpoints"]["claude"]["models"].append(model)
        elif reference == "substitution_source":
            changed["budget_substitution_models"]["codex"][model] = CURRENT_SOL
        else:
            changed["budget_substitution_models"]["codex"][CURRENT_SOL] = model
        with pytest.raises(ModelCatalogError, match=r"DeepSeek|does not admit"):
            validate_catalog(changed)


@pytest.mark.parametrize("tier", ["low", "medium", "high"])
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
def test_work_model_formal_code_review_is_refused_before_routing_or_launch(monkeypatch, tier, risk):
    """An active Gemini work model holds no review role, so it is refused any review of record.

    The refusal comes from its catalog roles, not its lifecycle, and precedes routing and launch.
    """
    from lu_machinery.agent_runtime import target_admission

    def forbidden(*args, **kwargs):
        pytest.fail("A work model's formal review must refuse before routing or provider launch")

    monkeypatch.setattr("subprocess.run", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    with pytest.raises(
        target_admission.ReviewAdmissionRefused,
        match=r"\(gemini-4-hydrogen\) holds no review, critique or approval role",
    ):
        target_admission.resolve_and_admit(
            ("agy",),
            mode="read-only",
            model=f"gemini-4-hydrogen-{tier}",
            review_dispatch=True,
            review_profile="code",
            review_risk=risk,
            review_author_model=CURRENT_SOL,
            route=forbidden,
            claude_account=HOST_ACCOUNT,
        )


@pytest.mark.parametrize(
    ("agent", "model"),
    [("claude", "claude-fable-5-2"), ("agy", "gemini-4-hydrogen-low"),
     ("agy", "gemini-4-hydrogen-medium"), ("agy", "gemini-4-hydrogen-xhigh")],
)
def test_work_only_model_is_refused_a_review_typed_dispatch_before_launch(agent, model):
    """Defect class: a model with no catalog review role admitted to a review-typed dispatch.

    Dispatch admission must refuse it before any worktree or provider starts; the verdict
    recorder's later refusal only discards a run that already happened (#9583). The same
    model stays admitted for untyped read-only work.
    """
    from lu_machinery.dispatcher import checks

    review = {
        "pr": 12935, "require_review_verdict": True, "review_profile": "infra",
        "review_author_model": CURRENT_SOL, "risk": "high",
    }
    with pytest.raises(ValueError, match="holds no review"):
        checks.check_model_admission(agent, model, "read-only", review, b"review the change")
    checks.check_model_admission(agent, model, "read-only", {}, b"implement the change")


def test_unpinned_agy_review_runs_the_formal_review_default_not_the_work_model(monkeypatch):
    """Defect class: an unpinned review-typed dispatch takes the lane's work default, which holds no review role.

    An unpinned Ukrainian-profile agy review (bridge ask and review admission) must run the lane's
    formal review default (``formal_cf_defaults.agy``); the registry work model stays refused for
    review before launch.
    """
    from lu_machinery.agent_runtime import target_admission
    from lu_machinery.agent_runtime.retired_seat_admission import REVIEW_MODE
    from lu_machinery.ai_agent_bridge._dispatch_wrappers import build_ask_review_dispatch_command
    from lu_machinery.review.model_catalog import substitution_default_model

    def forbidden(*args, **kwargs):
        pytest.fail("admission must not launch a provider")

    monkeypatch.setattr("subprocess.run", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    work = AGENTS["agy"]["default_model"]
    formal = substitution_default_model("agy")
    assert work != formal

    (asked,) = target_admission.resolve_and_admit(("agy",), mode=REVIEW_MODE, review=True)
    command = build_ask_review_dispatch_command(
        asked, "ask-review", Path("ask-review.md"), effort=None, review_profile="ukrainian",
    )
    assert command[command.index("--model") + 1] == formal
    (admitted,) = target_admission.resolve_and_admit(
        ("agy",), mode="read-only", review_dispatch=True, review_profile="ukrainian", claude_account=HOST_ACCOUNT,
    )
    assert admitted.recipient == "agy"
    assert target_admission.review_default_model(admitted.recipient) == formal

    review = {"pr": 12935, "require_review_verdict": True, "review_profile": "ukrainian"}
    checks.check_model_admission("agy", formal, "read-only", review, b"review the change")
    with pytest.raises(ValueError, match="holds no review"):
        checks.check_model_admission("agy", work, "read-only", review, b"review the change")
    checks.check_model_admission("claude", CURRENT_OPUS, "read-only", review, b"review the change")
    # The former seat holder keeps its recorded reviews (#3160) but takes no new one.
    with pytest.raises(ValueError, match="UKRAINIAN_REVIEW_SEAT_REFUSED"):
        checks.check_model_admission("claude", "claude-opus-5-5", "read-only", review, b"review the change")
    with pytest.raises(ValueError, match="is retired in the model catalog"):
        checks.check_model_admission("claude", "claude-sonnet-5-5", "read-only", review, b"review the change")
    attempt = {
        "mode": "read-only", "review_dispatch": True, "review_attempt": True,
        "review_profile": "ukrainian", "claude_account": HOST_ACCOUNT,
    }
    (opus,) = target_admission.resolve_and_admit(("claude",), model=CURRENT_OPUS, **attempt)
    assert opus.recipient == "claude"
    with pytest.raises(target_admission.ReviewAdmissionRefused, match="is retired in the model catalog"):
        target_admission.resolve_and_admit(("claude",), model="claude-sonnet-5-5", **attempt)
    aliased = {**attempt, "review_profile": "code", "task_family": "ukrainian-review"}
    with pytest.raises(target_admission.ReviewAdmissionRefused, match="is retired in the model catalog"):
        target_admission.resolve_and_admit(("claude",), model="claude-sonnet-5-5", **aliased)
    with pytest.raises(ValueError, match=r"model grok-4\.7 is closed"):
        checks.check_model_admission("cursor", "grok-4.7-high", "read-only", review, b"review the change")
    checks.check_model_admission(
        "claude", CURRENT_OPUS, "read-only",
        {"review_profile": "code", "language_lane": "False"}, b"review the change",
    )
    (ordinary_claude,) = target_admission.resolve_and_admit(
        ("claude",), model=CURRENT_OPUS,
        **{**attempt, "review_profile": "code", "language_lane": "False"},
    )
    assert ordinary_claude.model == CURRENT_OPUS



@pytest.mark.parametrize(
    ("agent", "model", "mode"),
    [("codex", "gpt-6-sol", "workspace-write"), ("codex", "gpt-6-sol", "read-only"),
     ("claude", "claude-opus-4-8", "read-only")],
)
def test_retired_model_is_refused_a_non_review_dispatch_before_launch(agent, model, mode):
    """Defect class: a retired catalog model admitted for implementation or other non-review work.

    Admission used to check retirement only on the red-team review path, so a retired model ran any
    non-review dispatch. Every role now refuses it before launch (ported from product #12946).
    """
    from lu_machinery.dispatcher import checks

    with pytest.raises(ValueError, match="is retired in the model catalog"):
        checks.check_model_admission(agent, model, mode, {}, b"implement the change")



def test_sol_defaults_and_escalations_use_high_across_catalog():
    bindings = []

    def visit(value, path):
        if isinstance(value, dict):
            for model_key, effort_key in (("model_id", "effort"), ("escalate_model_id", "escalate_effort")):
                if value.get(model_key) == CURRENT_SOL and effort_key in value:
                    assert value[effort_key] == "high", f"{path}.{effort_key}"
                    bindings.append(f"{path}.{effort_key}")
            for key, child in value.items():
                visit(child, f"{path}.{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")

    catalog = load_model_catalog()
    # The transport diagnostic is a medium-effort probe, outside the work and escalation lanes.
    routing = dict(catalog["execution_routing"])
    probe = routing.pop("codex_transport_health")
    assert (probe["model_id"], probe["effort"]) == (CURRENT_SOL, "medium")
    visit({**catalog, "execution_routing": routing}, "catalog")
    # Five bindings since Sol left formal review (#4322; advisor, autonomous fallback, escalations, codex driver).
    assert len(bindings) == 5


def test_live_claude_caller_defaults_are_active_catalog_models(monkeypatch):
    """Defect class: live Claude defaults or production fallback wrapper route to a retired model."""
    from lu_machinery.agent_runtime.adapters.acpx import CLAUDE_ACP_MODEL, CLAUDE_ACP_OPUS_MODEL
    from lu_machinery.agent_runtime.adapters.claude import ClaudeAdapter
    from lu_machinery.ai_llm import claude_call
    from lu_machinery.ai_llm.fallback import CallResult

    captured: dict[str, object] = {}

    def _capture_call(**kwargs):
        captured.update(kwargs)
        return CallResult(response_text="ok", model_used=kwargs["preferred_model"], auth_mode_used=None, elapsed_s=0.0)

    monkeypatch.setattr(claude_call, "call_agent_with_fallback", _capture_call)
    claude_call.call_claude_with_fallback("ping", task_name="default-ladder-check")

    catalog = load_model_catalog()
    live_ladder = captured["fallback_models"]
    assert isinstance(live_ladder, tuple) and live_ladder
    for model in (CLAUDE_ACP_MODEL, CLAUDE_ACP_OPUS_MODEL, ClaudeAdapter.default_model, *live_ladder):
        assert catalog["models"][model]["lifecycle"] == "active"
    assert CLAUDE_ACP_MODEL == CLAUDE_ACP_OPUS_MODEL == ClaudeAdapter.default_model == CURRENT_OPUS
    assert captured["agent_name"] == "claude"
    assert captured["preferred_model"] == CURRENT_OPUS
    assert live_ladder == (CURRENT_OPUS,)
    assert "claude-sonnet-5-5" not in live_ladder


def test_primary_cannot_follow_last_resort_even_if_quality_is_equal():
    catalog = deepcopy(load_model_catalog())
    catalog["review_candidates"]["openai_astra_reviewer"]["last_resort"] = True
    for risk in catalog["review_ladders"]:
        catalog["review_ladders"][risk] = [["openai_astra_reviewer"], [CURRENT_OPUS]]
    with pytest.raises(ModelCatalogError, match="improves quality in a later rung"):
        validate_catalog(catalog)


@pytest.mark.parametrize("risk", ["critical", "high", "medium", "low"])
def test_a_candidate_cannot_repeat_in_any_code_review_ladder(risk):
    catalog = deepcopy(load_model_catalog())
    catalog["review_ladders"][risk].append([CURRENT_OPUS])
    with pytest.raises(ModelCatalogError, match="repeats candidate"):
        validate_catalog(catalog)


def test_driver_brief_population_follows_catalog_capabilities():
    from lu_machinery.review.model_catalog import driver_brief_models

    catalog = deepcopy(load_model_catalog())
    assert driver_brief_models(catalog) == {"gpt-6-luna", "claude-haiku-5-5", "claude-sonnet-5-6"}
    catalog["models"]["claude-haiku-5-5"]["roles"].remove("bounded_implementation")
    assert driver_brief_models(catalog) == {"gpt-6-luna", "claude-sonnet-5-6"}
    catalog["models"]["claude-haiku-5-5"]["roles"].append("bounded_implementation")
    catalog["models"]["claude-haiku-5-5"]["lifecycle"] = "hold"
    assert driver_brief_models(catalog) == {"gpt-6-luna", "claude-sonnet-5-6"}


@pytest.mark.parametrize(
    ("model", "reason"),
    [
        ("gemini-4-argon-high", "is retired in the model catalog"),
        ("gemini-4-carbon-max", "is retired in the model catalog"),
        ("gemini-4-hydrogen-max", "not an AGY selector"),
        ("claude-opus-5-5-low", "not an AGY selector"),
    ],
)
def test_agy_admission_refuses_unattestable_catalog_variants(model, reason):
    """Defect class: generic catalog variants launch on AGY without an attestable selector."""
    assert canonical_model_id(model) is not None
    with pytest.raises(ValueError, match=reason):
        checks.check_model_admission("agy", model, "workspace-write", {}, b"implement the brief")
