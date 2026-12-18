"""Permanent gemini→agy retirement alias tests (operator 2026-08-18).

The gemini CLI is not supported and will not be installed. `--agent gemini`
must resolve to the AGY adapter unconditionally, before Popen — not only
when the gemini budget lane happens to read hot/near_cap/deficit. Covers:
- ``agent_identity.RETIRED_AGENT_ALIASES`` / ``resolve_retired_agent_alias``
- ``capacity_pick`` never recommends gemini as a pick
- the substitution is documented in the dispatch_fallbacks yaml

The dispatch-level proof (worker command line never carries `--agent gemini`,
task state records the substitution) lives in
tests/test_delegate.py::test_dispatch_gemini_resolves_to_agy_before_popen_and_never_execs_gemini.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.agent_runtime.product_roots import agent_runtime_roots  # noqa: F401
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"


@pytest.fixture(autouse=True)
def _scripts_on_path():
    if str(_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS))


def test_resolve_retired_agent_alias_maps_gemini_to_agy():
    from lu_machinery.agent_runtime.agent_identity import (
        RETIRED_AGENT_ALIASES,
        resolve_retired_agent_alias,
    )

    assert RETIRED_AGENT_ALIASES["gemini"] == "agy"
    assert resolve_retired_agent_alias("gemini") == "agy"
    assert resolve_retired_agent_alias("GEMINI") == "agy"
    assert resolve_retired_agent_alias("  gemini  ") == "agy"


def test_resolve_retired_agent_alias_passthrough_for_live_agents():
    from lu_machinery.agent_runtime.agent_identity import resolve_retired_agent_alias

    assert resolve_retired_agent_alias("agy") is None
    assert resolve_retired_agent_alias("codex") is None
    assert resolve_retired_agent_alias("claude") is None
    assert resolve_retired_agent_alias(None) is None
    assert resolve_retired_agent_alias("") is None


def test_capacity_pick_never_recommends_gemini_as_pick():
    from lu_machinery.fleet import capacity_pick

    budget = {
        "generated_at": "2026-08-18T00:00:00Z",
        "agents": {
            # CodexBar reads gemini as ~99% remaining / cool — the exact
            # trap the operator flagged: a healthy quota reading is not
            # proof the CLI binary still exists.
            "gemini": {"status": "cool", "burn_pct_7d": 1.0, "remaining_pct": 99.0},
            "agy": {"status": "cool", "burn_pct_7d": 15.0, "remaining_pct": 85.0},
            "codex": {"status": "cool", "burn_pct_7d": 20.0, "remaining_pct": 80.0},
        },
        "in_flight": {},
        "recommendation": {
            "primary_agent_for_code": "gemini",
            "rationale": "stale upstream recommendation off a cool CodexBar reading",
            "warnings": [],
        },
        "diagnostics": {"records_loaded": 4, "stale": False},
    }

    report = capacity_pick.build_report(budget)
    rows = {r["lane"]: r for r in report["rows"]}

    assert rows["gemini"]["avoid"] is True
    assert "retired→agy" in rows["gemini"]["notes"]
    picks = report["pick_order"]
    assert next(p for p in picks if p["lane"] == "gemini")["pick"] == "AVOID"

    # Upstream still said gemini; capacity_pick must rewrite the recommendation.
    assert report["recommendation"]["primary_agent_for_code"] == "agy"
    assert any("retired CLI" in w for w in report["recommendation"]["warnings"])


_HELIUM_SLUGS_AND_LABELS = (
    ("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
    ("gemini-helium-high", "Gemini Helium (High)"),
    ("gemini-helium-medium", "Gemini Helium (Medium)"),
    ("gemini-helium-low", "Gemini Helium (Low)"),
)


@pytest.mark.usefixtures("agent_runtime_roots")
@pytest.mark.parametrize(("slug", "label"), _HELIUM_SLUGS_AND_LABELS)
def test_agy_adapter_resolves_helium_selectors_display_labels_and_invocations(tmp_path, monkeypatch, slug, label):
    """Defect class (C-12101): AGY adapter or dispatcher provider rejecting explicit gemini-helium
    slugs/display labels, emitting the wrong --model flag in read-only or workspace-write mode,
    or losing the read-only boundary guard off the review route."""
    import json

    from lu_machinery.agent_runtime.adapters import agy
    from lu_machinery.dispatcher.providers import agy as agy_provider
    from lu_machinery.dispatcher.types import TaskSpec

    adapter = agy.AgyAdapter()
    assert agy.AgyAdapter.resolve_model_slug(slug) == slug
    assert agy.AgyAdapter.resolve_model_slug(label) == slug
    assert agy.AgyAdapter.resolve_runtime_identity_slug(slug) == slug
    assert agy.AgyAdapter.resolve_runtime_identity_slug(label) == slug
    assert adapter._resolve_model_flag(slug) == slug
    assert adapter._resolve_model_flag(label) == slug

    assert slug in agy_provider._agy_model_ids()
    assert agy_provider.transport_model(slug) == slug
    assert agy_provider.transport_model("gemini-helium") == "gemini-helium-medium"
    assert agy_provider.identity_failure(slug, slug) is None

    monkeypatch.setattr(agy, "require_hook_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(agy, "_require_background_wait_support", lambda *args: None)
    monkeypatch.setattr(agy, "_build_log_path", lambda *args: tmp_path / "agy.log")

    # Workspace-write invocation emits the canonical slug for both slug and display label inputs.
    for selector in (slug, label):
        write_plan = adapter.build_invocation(
            prompt="check",
            mode="workspace-write",
            cwd=tmp_path,
            model=selector,
            task_id="helium-write",
            session_id=None,
            tool_config=None,
            effort="high",
        )
        assert write_plan.cmd[write_plan.cmd.index("--model") + 1] == slug

    # Read-only off the review route still fails closed; review-route read-only emits the canonical slug.
    with pytest.raises(ValueError, match="agy_read_only_boundary_required"):
        adapter.build_invocation(
            prompt="check",
            mode="read-only",
            cwd=tmp_path,
            model=slug,
            task_id="helium-ro-unbounded",
            session_id=None,
            tool_config=None,
            effort="high",
        )

    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    ro_plan = adapter.build_invocation(
        prompt="check",
        mode="read-only",
        cwd=tmp_path,
        model=label,
        task_id="helium-ro",
        session_id=None,
        tool_config={"review_profile": "code", "agy_home_override": str(home)},
        effort="high",
    )
    assert ro_plan.cmd[ro_plan.cmd.index("--model") + 1] == slug
    assert "--sandbox" in ro_plan.cmd

    # Dispatcher AGY provider builds both workspace-write and sandboxed read-only invocations with the exact slug.
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("trial prompt\n", encoding="utf-8")
    final_file = tmp_path / "final.txt"
    monkeypatch.setattr(agy_provider, "workspace_sources_refusal", lambda *a, **k: None)
    monkeypatch.setattr(agy_provider, "has_ambient_sources_config", lambda *a, **k: False)
    monkeypatch.setattr(agy_provider, "_workspace_sources_settings", lambda **k: None)
    monkeypatch.setattr(agy_provider, "read_only_refusal", lambda *a, **k: None)
    monkeypatch.setattr(agy_provider.agy_sandbox, "launcher", lambda _spec, argv: ["bwrap-stub", *argv])

    write_spec = TaskSpec("helium-w", "agy", slug, "high", "workspace-write", tmp_path, prompt_file, final_file, {})
    write_inv = agy_provider.build(write_spec, {"HOME": str(home)})
    assert write_inv.argv[write_inv.argv.index("--model") + 1] == slug

    ro_spec = TaskSpec("helium-r", "agy", slug, "high", "read-only", tmp_path, prompt_file, final_file, {})
    ro_inv = agy_provider.build(ro_spec, {"HOME": str(home)})
    assert ro_inv.argv[ro_inv.argv.index("--model") + 1] == slug
    assert ro_inv.argv[0] == "bwrap-stub"

    # Stream init event with the Helium slug is recognized by the dispatcher provider.
    init_event = json.loads(json.dumps({"event": "init", "init": {"model": slug}}))
    assert agy_provider._init_models(init_event) == (slug,)


@pytest.mark.parametrize("slug", [pair[0] for pair in _HELIUM_SLUGS_AND_LABELS])
def test_agy_adapter_attests_helium_provider_init_identity(tmp_path, slug):
    """Defect class (C-12101 / #601): AgyAdapter._stream_result skipping provider-init identity
    verification for gemini-helium selectors and accepting missing or substituted models."""
    import json

    from lu_machinery.agent_runtime.adapters import agy
    from lu_machinery.agent_runtime.adapters.base import InvocationPlan

    plan = InvocationPlan(
        cmd=["agy", "--output-format", "stream-json", "--model", slug],
        cwd=tmp_path,
        stdin_payload="",
        output_file=None,
        env_overrides={},
        env_unsets=(),
        liveness_paths=(),
        metadata={"entire_fleet": {"requested_model": slug, "actual_model": slug}},
    )
    success_result = {"event": "result", "result": {"status": "SUCCESS", "conversation_id": "conv-1", "response": "OK"}}

    matching_stdout = "\n".join(json.dumps(e) for e in ({"event": "init", "init": {"model": slug}}, success_result))
    identity: dict = {}
    parsed, problem = agy._stream_result(matching_stdout, plan=plan, model_identity=identity)
    assert problem is None and parsed is not None
    assert identity["actual_model"] == slug
    assert identity["actual_model_known"] is True
    assert identity["substituted"] is False

    mismatch_stdout = "\n".join(
        json.dumps(e) for e in ({"event": "init", "init": {"model": "gemini-4-neon-high"}}, success_result)
    )
    _, mismatch_problem = agy._stream_result(mismatch_stdout, plan=plan, model_identity={})
    assert mismatch_problem == "agy_model_event_mismatch"

    missing_stdout = json.dumps(success_result)
    _, missing_problem = agy._stream_result(missing_stdout, plan=plan, model_identity={})
    assert missing_problem == "agy_model_identity_missing"
