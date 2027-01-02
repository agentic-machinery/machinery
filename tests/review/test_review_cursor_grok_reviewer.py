"""The xAI review seat: admission, independence and attestation.

#9769 admitted Grok 4.7 through Cursor; operator order GROK-CANCEL-1110 (2026-11-10) retired every
Grok model and C-5307 restored the explicit review pin. #2133 (operator 2026-12-05) moves the seat to
xAI's own grok CLI. These cases run with the catalog's one Grok review switch on (``grok_review_on``);
``tests/review/test_model_catalog.py`` holds the switched-off cases.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest

from lu_machinery.review import closeout_cli
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.model_catalog import ModelCatalogError, load_model_catalog, validate_catalog
from lu_machinery.review.reviewer_resolver import (
    REVIEW_CANDIDATES,
    ResolverInputs,
    evaluate_candidate,
    resolve_reviewer,
)
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.review.record_support import APPROVAL_REPLY

CURRENT_SOL = current_sol()





GROK_SEAT = "grok-4.7-native"
GROK_SEATS = (GROK_SEAT,)
RISKS = ("critical", "high", "medium", "low")
AUTHORS = ("claude-opus-5-6", CURRENT_SOL, "grok-4.7", "cursor:auto")
SOL_STATES = {"healthy": None, "unavailable": {"codex": "unhealthy"}}


@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("risk", RISKS)
@pytest.mark.parametrize("author", ["claude-opus-5-6", CURRENT_SOL, "grok-4.7", "cursor:grok-4.7-high", "composer-2.5",
                                    "cursor:auto"])
@pytest.mark.parametrize("health", ["healthy", "grok_dark"])
def test_denominator_admission_and_independence(profile, risk, author, health):
    snapshot = {"grok": "unhealthy"} if health == "grok_dark" else {}
    inputs = ResolverInputs(author_model=author, risk=risk, review_profile=profile, routing_snapshot=snapshot, claude_account=HOST_ACCOUNT)
    resolution = resolve_reviewer(inputs)
    assert resolution.selected is not None
    if author == "grok-4.7":
        assert resolution.selected.family not in {"xai", "moonshot"}
    if author == "cursor:auto":
        assert resolution.selected.family != "cursor"
        assert resolution.selected.route != "cursor"
    if author == CURRENT_SOL:
        assert resolution.selected.family != "openai"
    assert GROK_SEAT in REVIEW_CANDIDATES
    grok_trace = [item for item in resolution.trace if item.name == GROK_SEAT]
    assert len(grok_trace) == 1
    # Grok-written work, through any CLI, never gets Grok (#2133). Composer (Moonshot) and Cursor Auto authors are
    # their own families, as they already are for Sol and Opus; only the Cursor transport shared their harness.
    if author in {"grok-4.7", "cursor:grok-4.7-high"} or health == "grok_dark":
        assert grok_trace[0].status == "excluded"
    else:
        assert grok_trace[0].status in {"eligible", "selected"}


@pytest.mark.parametrize("risk", RISKS)
def test_grok_fills_in_when_opus_and_neon_are_unavailable(risk):
    snapshot = {"claude": "unhealthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy"}
    result = resolve_reviewer(ResolverInputs(author_model=CURRENT_SOL, risk=risk, routing_snapshot=snapshot, claude_account=HOST_ACCOUNT))
    assert result.selected is not None and result.selected.name == GROK_SEAT
    all_down = resolve_reviewer(
        ResolverInputs(
            author_model=CURRENT_SOL,
            risk=risk,
            routing_snapshot={**snapshot, "grok": "unhealthy"},
            claude_account=HOST_ACCOUNT,
        )
    )
    assert all_down.selected is None


@pytest.mark.parametrize("risk", RISKS)
@pytest.mark.parametrize("subject", [{"subject_seats": ("grok",)}, {"subject_seats": ("cursor",)}, {"subject_families": ("xai",)}])
def test_grok_refuses_subject_seats_and_families(risk, subject):
    inputs = ResolverInputs(author_model=CURRENT_SOL, risk=risk, **subject, claude_account=HOST_ACCOUNT)
    result = resolve_reviewer(inputs)
    assert result.selected.family != "xai"
    grok = next(item for item in result.trace if item.name == GROK_SEAT)
    assert grok.status == "excluded"
    assert "subject exclusion" in grok.reason


@pytest.mark.parametrize("path", ["lu_machinery/agent_runtime/adapters/grok_build.py",
                                  "lu_machinery/dispatcher/providers/grok.py"])
def test_grok_never_reviews_its_own_adapter(path):
    for risk in ("high", "critical"):
        result = resolve_reviewer(ResolverInputs(
            author_model=CURRENT_SOL, risk=risk, owned_paths=(path,), claude_account=HOST_ACCOUNT,
        ))
        assert result.resolved_risk == "critical"
        assert result.selected.name == "gemini-4-neon-high"
        grok = next(item for item in result.trace if item.name == GROK_SEAT)
        assert grok.status == "excluded"
        assert "subject exclusion" in grok.reason


@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("risk", RISKS)
@pytest.mark.parametrize("name", GROK_SEATS)
def test_explicit_grok_pin_is_admitted_at_every_risk(profile, risk, name):
    inputs = ResolverInputs(author_model=CURRENT_SOL, risk=risk, review_profile=profile,
                            routing_snapshot={"grok": "healthy"}, claude_account=HOST_ACCOUNT)
    pinned = resolve_reviewer(replace(inputs, pinned_candidate=name, pressure_override_reason="admission probe"))
    assert pinned.selected is not None and pinned.selected.name == name
    assert name in REVIEW_CANDIDATES


def test_closeout_cli_fails_closed_without_a_grok_fallback(tmp_path, capsys):
    snapshot = tmp_path / "routing.json"
    snapshot.write_text(json.dumps({"claude": "unhealthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy"}))
    state = tmp_path / "state.json"
    def resolve(risk):
        code = closeout_cli.main(["--state-file", str(state), "resolve-reviewer", "--author-model", CURRENT_SOL, "--review-profile", "code", "--owned-path", "site/src/app.ts", "--risk", risk, "--routing-snapshot-file", str(snapshot)])
        return code, json.loads(capsys.readouterr().out)

    for risk in ("high", "critical"):
        code, payload = resolve(risk)
        assert code == 0
        assert payload["selected"]["name"] == GROK_SEAT
    snapshot.write_text(json.dumps({"claude": "unhealthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy", "grok": "unhealthy"}))
    code_down, payload_down = resolve("critical")
    assert code_down == 1
    assert payload_down["selected"] is None


def _catalog():
    return copy.deepcopy(load_model_catalog())


@pytest.mark.parametrize("risk", RISKS)
def test_catalog_keeps_the_closed_grok_seat_off_every_ladder(risk):
    """Defect class: a closed Grok seat returns to a review ladder, or its old verdicts lose their seat."""
    catalog = load_model_catalog()
    ladder = catalog["review_ladders"][risk]
    assert ladder == [
        ["gemini-4-neon-high", "gemini-4-neon-high-b"],
        ["xai-grok5-native"],
        ["openai_astra_reviewer_b", "openai_astra_reviewer"],
        ["claude-opus-5-6"],
    ]
    assert not [name for rung in ladder for name in rung if name in GROK_SEATS]
    assert list(catalog["models"]["grok-4.7"]["modes"]) == []
    for name in GROK_SEATS:
        candidate = catalog["review_candidates"][name]
        assert (candidate["route"], candidate["transport"]) == ("grok", "native_grok")
        assert candidate["invocation"].endswith("--agent grok --model grok-4.7 --effort high")
    assert not any(candidate["route"] == "cursor" for candidate in catalog["review_candidates"].values())
    grok = catalog["models"]["grok-4.7"]
    assert (grok["lifecycle"], grok["transports"], grok["roles"]) == (
        "active", ["native_grok", "cursor"], ["coding", "standard_review", "critical_review"],
    )
    validate_catalog(_catalog())


@pytest.mark.parametrize("model", ["composer-2.5", "kimi-code/k3", "gemini-3.8-flash-high"])
def test_catalog_refuses_a_cursor_review_pin_outside_policy(model):
    catalog = _catalog()
    catalog["review_scheduler"]["endpoints"]["cursor"]["formal_review_eligible"] = True
    catalog["review_scheduler"]["endpoints"]["cursor"]["models"].append(model)
    with pytest.raises(ModelCatalogError, match=r"review_scheduler\.endpoints\.cursor"):
        validate_catalog(catalog)


def test_catalog_refuses_a_grok_route_role_missing_from_the_model():
    catalog = _catalog()
    catalog["review_candidates"][GROK_SEAT] = {
        "model_id": "grok-4.7", "route": "grok", "transport": "native_grok",
        "invocation": ".venv/bin/python scripts/dispatch.py dispatch --agent grok --model grok-4.7 --effort high",
        "review_profiles": ["code", "infra"], "capabilities": ["code_review"], "suitability_roles": ["security_review"],
    }
    with pytest.raises(ModelCatalogError, match="suitability_roles must be held by its model"):
        validate_catalog(catalog)


# --- runtime attestation on the verdict receipt ------------------------------


@pytest.fixture
def _publishing(synthetic_opsec, publisher_transport, monkeypatch):
    monkeypatch.setenv("GH_REPO", "unit/public")
    # Receipt identity tests leave path matching to the recorder's own tests.
    monkeypatch.setattr(recorder, "absolute_path_spans", lambda text: [])


def _pr_review_facts(families):
    """The recorder's complete-authorship entry point (#9739), for a PR these families authored."""

    def facts(repository, pr_number, *, head_sha, **_kwargs):
        return recorder.BranchReviewFacts(
            repository=repository,
            base_tip_sha="b" * 40,
            head_sha=head_sha,
            merge_base_sha="b" * 40,
            commits=tuple(recorder.CommitAttribution(None, family, "trailer-model") for family in sorted(families)),
            existing_families=frozenset(families),
            incoming_writer=None,
            incoming_family=None,
            changed_paths=(),
            owned_paths=(),
            subject_seats=frozenset(),
            subject_families=frozenset(),
            subject_evidence=(),
        )

    return facts


def _record(monkeypatch, tmp_path, *, resolved_model, families=frozenset({"anthropic"}), **extra):
    from tests.agent_runtime.test_authoring_review_feasibility import REPOSITORY, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(recorder, "_repo_root", lambda: repo.root)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    task = {
        "repository": REPOSITORY,
        "worktree_branch": "feature",
        "worktree_base_sha": repo.sha("HEAD"),
        "agent": "grok",
        "model": resolved_model,
        "resolved_model": resolved_model,
        "resolved_model_known": True,
        "resolved_model_source": "grok-model-usage",
        "started_at": "2026-10-02T12:00:00.000001+00:00",
        "status": "done",
        **extra,
    }
    (tasks / "review-one.json").write_text(json.dumps(task))
    # A critical review approves only with the security sign-off line (``record_cf_verdict.SECURITY_ATTESTATION``).
    signed = json.loads(APPROVAL_REPLY)
    signed["overall"]["explanation"] = "SECURITY_VERDICT: PASS\n" + signed["overall"]["explanation"]
    (tasks / "review-one.result").write_text(json.dumps(signed) if extra.get("review_risk") == "critical" else APPROVAL_REPLY)
    comments: list[dict] = []

    def fake_json(args, *, input_text=None):
        from lu_machinery.publish.github import Request

        if isinstance(args, Request) and args.verb == "issue-comment-json":
            item = {
                "id": 1,
                "body": args.fields["body"],
                "user": {"login": "fleet"},
                "author_association": "MEMBER",
                "created_at": "2026-10-02T13:00:00Z",
                "updated_at": "2026-10-02T13:00:00Z",
            }
            comments.append(item)
            return item
        if isinstance(args, Request) and args.verb == "read-comment":
            return comments[-1]
        if args[:3] == ["gh", "pr", "view"]:
            return {"number": 42, "headRefOid": task["worktree_base_sha"], "headRefName": task["worktree_branch"], "state": "OPEN"}
        raise AssertionError(args)

    monkeypatch.setattr(recorder, "_run_json", fake_json)
    monkeypatch.setattr(recorder, "pr_review_facts", _pr_review_facts(families))
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, repository, number: list(comments))
    monkeypatch.setattr(recorder, "post_commit_status", lambda **kwargs: None)
    return recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks"), comments


@pytest.mark.usefixtures("_publishing")
def test_runtime_reported_grok_receipt_is_accepted_at_critical(monkeypatch, tmp_path):
    result, comments = _record(monkeypatch, tmp_path, resolved_model="grok-4.7-build", review_risk="critical")
    assert result["comment"] == "posted"
    assert "model=grok-4.7 family=xai" in comments[0]["body"]


@pytest.mark.usefixtures("_publishing")
@pytest.mark.parametrize(
    "resolved_model",
    ["Grok 4.7 256K High", "Grok 4.7 256K High Fast", "Grok 4.7 256K Medium", "Grok 4.7 High", "Grok 4.6",
     "GroK 4.7 256K High"],
)
def test_a_cursor_grok_receipt_is_refused_once_the_seat_is_native(monkeypatch, tmp_path, resolved_model):
    """Defect class (#2133): a Cursor-run Grok verdict, even the formerly pinned High variant, still counts."""
    with pytest.raises(recorder.RecordError, match="reviewer model unknown"):
        _record(monkeypatch, tmp_path, resolved_model=resolved_model, review_risk="critical", agent="cursor",
                model="grok-4.7-high", resolved_model_source="cursor-stream-json")


@pytest.mark.usefixtures("_publishing")
def test_a_grok_verdict_on_a_grok_authored_change_is_refused(monkeypatch, tmp_path):
    with pytest.raises(recorder.RecordError, match=r"reviewer model unknown|reviewer family equals an author family"):
        _record(monkeypatch, tmp_path, resolved_model="grok-4.7-build", families=frozenset({"xai"}))


# --- second review round (#9488): fail closed on every ineligible identity -----


@pytest.mark.usefixtures("_publishing")
@pytest.mark.parametrize(
    "resolved_model",
    [
        "grok-4.7-high-fast",  # the reviewer's reproduction: attested, but not the pinned variant
        "grok-4.6",
        "grok-4.5",
        "xai",
        "grok-4.7",  # a bare slug names no variant; Cursor runs it as High Fast
        "grok-4.7-high",  # the dispatch slug is not the runtime's report
        "composer-2.5",
        "Composer 2.5",
        "claude-opus-5-6",  # Cursor-routed Claude is not a pinned formal seat
    ],
)
def test_a_runtime_attested_cursor_identity_the_resolver_never_selects_is_refused(
    monkeypatch, tmp_path, resolved_model
):
    with pytest.raises(recorder.RecordError, match="reviewer model unknown"):
        _record(monkeypatch, tmp_path, resolved_model=resolved_model, agent="cursor",
                resolved_model_source="cursor-stream-json")


@pytest.mark.usefixtures("_publishing")
@pytest.mark.parametrize(
    "agent,model,extra",
    [
        # The reviewer's reproduction: main refuses this native display name.
        ("grok", "Grok 4.7 256K High", {"resolved_model_known": False, "resolved_model_source": "unattested-harness"}),
        ("grok", "grok-4.7", {}),
        ("grok", "grok-4.7-high", {}),
        ("claude", "grok-4.7", {}),
        ("kimi", "kimi-code/k3", {}),
        ("kimi", "composer-2.5", {}),
    ],
)
def test_a_grok_or_kimi_verdict_through_any_other_harness_is_refused(monkeypatch, tmp_path, agent, model, extra):
    with pytest.raises(recorder.RecordError, match=r"reviewer model unknown|native Grok reviewer model unattested"):
        _record(monkeypatch, tmp_path, resolved_model=model, agent=agent, **extra)


@pytest.mark.usefixtures("_publishing")
@pytest.mark.parametrize("model,family,effort", [("gpt-6.3-astra", "openai", "medium"), ("claude-opus-5-6", "anthropic", "high")])
def test_native_primary_reviewers_are_still_recorded(monkeypatch, tmp_path, model, family, effort):
    agent = "codex" if family == "openai" else "claude"
    result, comments = _record(monkeypatch, tmp_path, resolved_model=model, agent=agent, effort=effort, families=frozenset({"xai"}))
    assert result["comment"] == "posted"
    assert f"model={model} family={family}" in comments[0]["body"]


def _all_catalog_roles() -> list[str]:
    return sorted({role for model in load_model_catalog()["models"].values() for role in model.get("roles", [])})


@pytest.mark.parametrize("role", _all_catalog_roles())
def test_requested_roles_preserve_author_independence_at_critical(role):
    for author in ("grok-4.7", "cursor:grok-4.7-high"):
        for name in GROK_SEATS:
            result = resolve_reviewer(ResolverInputs(author_model=author, risk="critical", requested_role=role, pinned_candidate=name, pressure_override_reason="self-review probe", claude_account=HOST_ACCOUNT))
            assert result.selected is None
            assert all(entry.status == "excluded" for entry in result.trace if entry.name == name)


@pytest.mark.parametrize("role", _all_catalog_roles())
def test_a_requested_role_only_narrows_the_profile_risk_qualified_set(role):
    """Whatever a role selects must be eligible with no role requested (never widened)."""
    for author in AUTHORS:
        for profile in ("code", "infra"):
            for risk in RISKS:
                for sol in SOL_STATES.values():
                    base = ResolverInputs(
                        author_model=author, review_profile=profile, domain=profile, risk=risk, routing_snapshot=sol, claude_account=HOST_ACCOUNT
                    )
                    selected = resolve_reviewer(replace(base, requested_role=role)).selected
                    if selected is None:
                        continue
                    assert role in REVIEW_CANDIDATES[selected.name].model_roles
                    unnarrowed = evaluate_candidate(REVIEW_CANDIDATES[selected.name], base)
                    assert unnarrowed.status == "eligible", (author, profile, risk, role, selected.name)


pytestmark = pytest.mark.usefixtures("configured_roots", "grok_review_on")


@pytest.mark.usefixtures("neon_code_review_on")
@pytest.mark.parametrize("seat, lane, other_rows", [
    (GROK_SEAT, "grok", {}),
    ("gemini-4-neon-high", "gemini", {"agy": {"health": {"healthy": True, "formal_review_healthy": True}}}),
])
def test_resolver_skips_cursor_seat_with_formal_review_failure_streak(seat, lane, other_rows):
    """Formal-review failures exclude a reviewer even when general lane health is green."""
    inputs = ResolverInputs(
        author_model=CURRENT_SOL, risk="high", claude_account=HOST_ACCOUNT,
        routing_snapshot={"agents": {**other_rows, lane: {"health": {"healthy": True, "formal_review_healthy": False}}}},
    )
    result = resolve_reviewer(inputs)
    candidate = next(item for item in result.trace if item.name == seat)
    assert candidate.status == "excluded"
    assert candidate.reason == "formal_review_failure_streak"
    assert result.selected is not None
    assert result.selected.name != seat

    if lane == "gemini":
        agy_unhealthy = {"health": {"healthy": True, "formal_review_healthy": False}}
        gemini_unknown = {"health": {"healthy": True}}
        unknown = replace(inputs, routing_snapshot={"agents": {"agy": agy_unhealthy, lane: gemini_unknown}})
        assert evaluate_candidate(REVIEW_CANDIDATES[seat], unknown).status == "eligible"
