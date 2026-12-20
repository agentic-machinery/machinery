"""#9275 envelope integrity and #10919 driver-brief admission and replay.

Outside #10919 recon/classification and bounded implementation, every ``gpt-6-luna``
dispatch needs an envelope issued by a finished ``gpt-6.1-sol`` advisory task and
bound to this dispatch's arguments. Gemini 3.8 Flash High does not (#12291).
"""

from __future__ import annotations

import pytest
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.agent_runtime import bounded_advisory
import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from lu_machinery.agent_runtime import mechanical_admission as admission
from lu_machinery.agent_runtime.adapters import claude
from lu_machinery.agent_runtime.target_admission import resolve_and_admit
from lu_machinery.review.model_catalog import ModelCatalogError
from lu_machinery.review.model_catalog import activity_role_refusal
from lu_machinery.review.model_catalog import load_model_catalog
from lu_machinery.review.model_catalog import resolve_role
from lu_machinery.review.model_catalog import validate_catalog
from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES
from lu_machinery.review.reviewer_resolver import ResolverInputs
from lu_machinery.review.reviewer_resolver import resolve_reviewer
from tests.claude_route_accounts import HOST_ACCOUNT as HOST_ACCOUNT
from tests.helpers.product_tree import configured_roots as configured_roots

# Delivery is proven against the driver-bound destination, never the worker's
# tracking refs (#10931); workers built by _bounded_worktree push to its origin.git.

# Lease directory names are the task ids. One module-wide id shares a lease
# across xdist workers (#9927). Each case gets its own worker id and advisor id.


# --- M1 -------------------------------------------------------------------


# --- M2 -------------------------------------------------------------------


# --- M3 -------------------------------------------------------------------


# --- M4 -------------------------------------------------------------------


# --- M5 -------------------------------------------------------------------


# --- M6 -------------------------------------------------------------------


# --- M7 -------------------------------------------------------------------


# --- M8 -------------------------------------------------------------------


# --- M9 -------------------------------------------------------------------


# --- M11 / M18: admitted Gemini Flash dispatches ---------------------------


# --- M13 / M14 --------------------------------------------------------------


# --- The advisor side --------------------------------------------------------


# --- M12 / M13 at finalize: the envelope ceilings ------------------------------


# The launch a worker admitted by ``_admitted_worker`` runs: what ``_start_worker`` passes.
_BOUND_LAUNCH_ARGS = (
    "effort", "hard_timeout", "silence_timeout", "initial_response_timeout", "max_budget_usd", "provider",
    "finalize_open_pr",
)  # fmt: skip


# --- Pure helpers --------------------------------------------------------------


def test_numstat_parser_and_test_path_classifier():
    entries = bounded_advisory.parse_numstat_z("3\t1\tsrc/a.py\x00-\t-\timg.png\x0010\t0\ttests/test_a.py\x00")
    assert entries == [(3, 1, "src/a.py"), (None, None, "img.png"), (10, 0, "tests/test_a.py")]
    verdict = bounded_advisory.ceiling_verdict(entries, max_changed_files=3, max_non_test_loc=4)
    assert (verdict["changed_files"], verdict["non_test_loc"], verdict["exceeded"]) == (3, 4, [])
    assert bounded_advisory.is_test_path("scripts/x/test_y.py")
    assert bounded_advisory.is_test_path("pkg/conftest.py")
    assert bounded_advisory.is_test_path("site/foo_test.ts")
    assert not bounded_advisory.is_test_path("scripts/testing_helpers.py")
    with pytest.raises(ValueError):
        bounded_advisory.parse_numstat_z("garbage\x00")


# --- M6: the binding covers the prompt text, not only the prompt path -------------


# --- Round 2 (review of record): B1 the worker backstop -------------------------


# --- Round 2: B2 classification of normalized owned paths ------------------------


# --- Round 2: B3 the finish-time seal --------------------------------------------


# --- Round 3: B3 the content-exemption completion gate ---------------------------


# --- Round 5: success only after every completion gate has durably passed ----------
#
# Fault injection for both gates, each with a passing, a failing and an
# unmeasurable tree. An interrupt (the worker's SIGTERM handler raises
# KeyboardInterrupt) lands during the measurement, between the measurement and
# its recording, or at the terminal write; the persisted record is what counts.

# An earlier run's passing measurement: it must never stand as this run's evidence.


# #9275 r7: one definition of the completion gates a record calls for, shared by
# the worker's terminal settle and the ask-* review wrapper.


# #10919: the driver brief is a second admission source, with the same replay boundary.


HAIKU = "claude-haiku-5-5"


ROOT = Path(__file__).resolve().parents[2]


class Tree:
    def __init__(self, files=None):
        self.files = files if files is not None else {"package-lock.json": b'{"lockfileVersion": 3}'}

    def owned_files(self, path):
        return False, self.files


def scope(**overrides):
    return {"mode": "read-only", "task_family": "routine_mechanical",
            "paths": ("package-lock.json",), "trees": (Tree(),), **overrides}


@pytest.mark.usefixtures('configured_roots')
def test_mechanical_and_recon_roles_resolve_to_their_one_worker():
    assert [row.model_id for row in resolve_role("routine_mechanical", purpose="inspect").candidates] == [HAIKU]
    assert [row.model_id for row in resolve_role("readonly_recon", purpose="inspect").candidates] == ["gpt-6-luna"]
    policy = load_model_catalog()["execution_routing"]["sol_advised_bounded"]
    assert policy["preferred_worker"]["model_id"] != HAIKU


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("entrypoint", ["file", "module"])
def test_standalone_catalog_resolves_haiku_without_runtime_package(tmp_path, entrypoint):
    review = tmp_path / "lu_machinery/review"
    review.mkdir(parents=True)
    for name in ("model_catalog.py", "role_resolution.py", "family_exclusions.py", "ukrainian_seats.py", "__init__.py"):
        shutil.copyfile(machinery_path("review") / name, review / name)
    config = tmp_path / "lu_machinery/config"
    config.mkdir()
    shutil.copyfile(machinery_path("config/model_catalog.yaml"), config / "model_catalog.yaml")
    command = [str(review / "model_catalog.py")] if entrypoint == "file" else ["-m", "lu_machinery.review.model_catalog"]
    result = subprocess.run(
        [sys.executable, *command, "--resolve-role", "mechanical_classification"],
        cwd=tmp_path, env={"PATH": os.defpath}, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["candidates"][0]["model_id"] == HAIKU


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("overrides,reason", [
    ({"task_family": None}, "catalog-eligible"),
    ({"task_family": "bounded_implementation"}, "catalog-eligible"),
    ({"task_role": "driver"}, "driver"),
    ({"task_role": "orchestration"}, "driver"),
    ({"task_role": "design"}, "design"),
    ({"task_role": "advisor"}, "advisory"),
    ({"task_role": "approval"}, "approval"),
    ({"task_role": "ukrainian_authoring"}, "content"),
    ({"language_lane": True}, "Ukrainian"),
    ({"task_prompt": "Напиши текст"}, "task prompt"),
    ({"research_track": "l2-uk-en/a1"}, "Ukrainian"),
    ({"review": True}, "review"),
    ({"mode": "danger"}, "only routine"),
    ({"mode": "workspace-write", "task_family": "readonly_recon"}, "catalog-eligible"),
    ({"mode": "workspace-write", "task_family": "mechanical_classification"}, "read-only"),
    ({"paths": ()}, "narrow owned"),
    ({"paths": ("../package-lock.json",)}, "traversal"),
    ({"paths": ("curriculum/a1/item.md",)}, "Ukrainian"),
    ({"trees": ()}, "available"),
    ({"trees": (Tree({"safe.txt": "Україна".encode()}),)}, "Cyrillic"),
    ({"trees": (Tree({"safe.txt": b'\xff'}),)}, "UTF-8"),
    ({"trees": (Tree({"start-hidden.sh": b'#!/bin/sh'}),)}, "security-sensitive"),
    ({"trees": (Tree({"wiki/item.md": b'English scaffold'}),)}, "Ukrainian"),
])
def test_excluded_work_refuses_before_routing(overrides, reason):
    def never_route(_request):
        pytest.fail("ineligible original model reached route resolution")
    with pytest.raises(admission.MechanicalAdmissionRefused, match=reason):
        resolve_and_admit(("claude",), model=HAIKU, route=never_route, **scope(**overrides), claude_account=HOST_ACCOUNT)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("path", [
    "start-claude-driver.sh", "scripts/hooks/guard.py", "scripts/guardrails/check.py",
    "scripts/ocr/_credentials.py", "scripts/delegate.py",
    "scripts/orchestration/dispatch_admission.py", "scripts/agent_runtime/sandbox.py",
    "agents_extensions/codex/config.toml", "scripts/agent_runtime/permissions.py",
])
def test_every_security_path_class_is_refused(path):
    with pytest.raises(admission.MechanicalAdmissionRefused, match="security-sensitive"):
        admission.refuse_mechanical_task((HAIKU,), **scope(paths=(path,)))


@pytest.mark.usefixtures('configured_roots')
def test_resolved_substitution_cannot_bypass_gate():
    with pytest.raises(admission.MechanicalAdmissionRefused, match="catalog-eligible"):
        resolve_and_admit(("claude",), mode="read-only", model="claude-opus-5-5",
                          route=lambda request: ("claude", HAIKU, "test"))


@pytest.mark.usefixtures('configured_roots')
def test_prompt_and_content_read_errors_fail_closed(tmp_path):
    prompt = tmp_path / "task.md"
    prompt.write_text("Україна")
    with pytest.raises(admission.MechanicalAdmissionRefused, match="task input"):
        admission.refuse_mechanical_task((HAIKU,), **scope(prompt_file=str(prompt)))
    def unavailable():
        raise OSError("private diagnostic must not escape")
    with pytest.raises(admission.MechanicalAdmissionRefused, match=r"unavailable at tree resolution \(OSError\)"):
        admission.refuse_mechanical_task((HAIKU,), **scope(trees=unavailable))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("stage", ["prompt file", "tree resolution", "owned content"])
@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError, subprocess.SubprocessError])
def test_input_failure_names_stage_and_class_without_exception_text(monkeypatch, stage, error):
    def unavailable(*args):
        raise error("private/path/secret and Україна")

    overrides = {}
    if stage == "prompt file":
        monkeypatch.setattr(Path, "read_bytes", unavailable)
        overrides["prompt_file"] = "private/path/task.md"
    elif stage == "tree resolution":
        overrides["trees"] = unavailable
    else:
        tree = Tree()
        monkeypatch.setattr(tree, "owned_files", unavailable)
        overrides["trees"] = (tree,)
    with pytest.raises(admission.MechanicalAdmissionRefused) as refused:
        admission.refuse_mechanical_task((HAIKU,), **scope(**overrides))
    assert str(refused.value) == (
        f"MECHANICAL_TASK_REFUSED: task input unavailable at {stage} ({error.__name__}) (#9996)"
    )


@pytest.mark.usefixtures('configured_roots')
def test_missing_prompt_file_names_stage_without_path(tmp_path):
    with pytest.raises(admission.MechanicalAdmissionRefused) as refused:
        admission.refuse_mechanical_task((HAIKU,), **scope(prompt_file=str(tmp_path / "missing.md")))
    assert str(refused.value) == (
        "MECHANICAL_TASK_REFUSED: task input unavailable at prompt file (FileNotFoundError) (#9996)"
    )


@pytest.mark.usefixtures('configured_roots')
def test_unencodable_task_prompt_names_stage_without_content():
    with pytest.raises(admission.MechanicalAdmissionRefused) as refused:
        admission.refuse_mechanical_task((HAIKU,), **scope(task_prompt="private/path/\ud800"))
    assert str(refused.value) == (
        "MECHANICAL_TASK_REFUSED: task input unavailable at task prompt (UnicodeEncodeError) (#9996)"
    )


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("activity", ["review", "consult"])
def test_formal_review_and_advice_roles_refused(activity):
    assert activity_role_refusal(HAIKU, activity)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("profile", ["code", "infra", "ukrainian"])
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
def test_reviewer_resolver_never_selects_haiku(profile, risk):
    result = resolve_reviewer(ResolverInputs(author_model="gpt-6.1-sol", risk=risk,
                                            review_profile=profile, pinned_candidate=HAIKU, claude_account=HOST_ACCOUNT))
    assert result.selected is None
    assert all(row.model_id != HAIKU for row in result.trace)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("formal", [True, False])
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
def test_custom_review_metadata_cannot_grant_haiku_authority(formal, risk):
    candidate = replace(REVIEW_CANDIDATES["claude-opus-5-5"], concrete_model=HAIKU,
                        invocation=f"dispatch --agent claude --model {HAIKU}",
                        model_roles=frozenset({"routine_review", "critical_review"}))
    result = resolve_reviewer(ResolverInputs(author_model="gpt-6.1-sol", risk=risk,
                                            formal_review=formal, claude_account=HOST_ACCOUNT), ladder=((candidate,),))
    assert result.selected is None
    assert result.trace and all(
        "mechanical-only" in row.reason or "formal review at high risk" in row.reason
        for row in result.trace
    )


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("role", ["orchestration", "architecture", "critical_review", "ukrainian_review"])
def test_catalog_cannot_grant_excluded_roles(role):
    catalog = deepcopy(load_model_catalog())
    catalog["models"][HAIKU]["roles"].append(role)
    with pytest.raises(ModelCatalogError, match="mechanical-only"):
        validate_catalog(catalog)


@pytest.mark.usefixtures('configured_roots')
def test_catalog_driver_and_launcher_refuse_haiku():
    catalog = deepcopy(load_model_catalog())
    catalog["orchestrator_seats"]["claude"]["model_id"] = HAIKU
    with pytest.raises(ModelCatalogError, match="driver"):
        validate_catalog(catalog)
    proc = subprocess.run([sys.executable, "-m", "lu_machinery.review.model_catalog", "--check-retired-model", HAIKU],
                          cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 2
    assert "driver/interactive seats" in proc.stderr


@pytest.mark.usefixtures('configured_roots')
def test_adapter_accepts_typed_haiku_and_refuses_untyped_without_provider(monkeypatch, tmp_path):
    monkeypatch.setattr(admission, "worktree_trees", lambda cwd: [Tree()])
    monkeypatch.setattr(claude, "_ensure_supported_claude_cli_version", lambda prefix: (2, 1, 293))
    kwargs = dict(prompt="Inspect the lockfile", mode="read-only", cwd=tmp_path, model=HAIKU,
                  task_id=None, session_id=None)
    with pytest.raises(admission.MechanicalAdmissionRefused, match="catalog-eligible"):
        claude.ClaudeAdapter().build_invocation(**kwargs, tool_config=None)
    plan = claude.ClaudeAdapter().build_invocation(**kwargs, tool_config={
        "cmd_prefix": ["stub-claude"], "reviewer_tools": True, "allowed_tools": ["Read", "Grep"], "mechanical_task": {
            "family": "routine_mechanical", "paths": ["package-lock.json"]}})
    assert plan.cmd[plan.cmd.index("--model") + 1] == HAIKU
    if plan.output_file:
        plan.output_file.unlink(missing_ok=True)
    kwargs["prompt"] = "Напиши текст"
    with pytest.raises(admission.MechanicalAdmissionRefused, match="task prompt"):
        claude.ClaudeAdapter().build_invocation(**kwargs, tool_config={
            "mechanical_task": {"family": "routine_mechanical", "paths": ["package-lock.json"]}})


@pytest.mark.usefixtures('configured_roots')
def test_unconstrained_models_and_routine_writes_preserve_admission():
    admission.refuse_mechanical_task((None,), mode="danger")
    admission.refuse_mechanical_task(("claude-sonnet-5-5",), mode="workspace-write")
    admission.refuse_mechanical_task((HAIKU,), **scope(mode="workspace-write", task_role="implementation"))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("field,value", [("roles", None), ("roles", [{"invalid": True}])])
def test_malformed_catalog_fields_keep_typed_validation(field, value):
    catalog = deepcopy(load_model_catalog())
    catalog["models"][HAIKU][field] = value
    with pytest.raises(ModelCatalogError, match=field):
        validate_catalog(catalog)


@pytest.mark.usefixtures('configured_roots')
def test_only_exact_canonical_core_is_exempt_from_prompt_content_check(monkeypatch, tmp_path):
    from lu_machinery.lib.rules_core import core_block

    prompt = core_block("core") + "\nInspect the lockfile."
    admission.refuse_mechanical_task((HAIKU,), **scope(task_prompt=prompt))
    forged = '<rules-core>Напиши текст</rules-core>'
    with pytest.raises(admission.MechanicalAdmissionRefused, match="task prompt"):
        admission.refuse_mechanical_task((HAIKU,), **scope(task_prompt=forged))
    monkeypatch.setattr(admission, "worktree_trees", lambda cwd: [Tree()])
    with pytest.raises(admission.MechanicalAdmissionRefused, match="task prompt"):
        admission.refuse_mechanical_execution(
            HAIKU, mode="read-only", cwd=tmp_path, prompt=core_block("core") + "Напиши текст",
            tool_config={"mechanical_task": {"family": "routine_mechanical", "paths": ["package-lock.json"]}})


@pytest.mark.usefixtures('configured_roots')
def test_bounded_implementation_role_preserves_target_gates():
    model = "gpt-6-luna"
    admission.refuse_mechanical_task((model,), **scope(
        task_family="bounded_implementation", task_role="implementation", mode="workspace-write"))
    for role in ("driver", "design", "approval", "advisory", "orchestration", "review"):
        with pytest.raises(admission.MechanicalAdmissionRefused):
            resolve_and_admit(("codex",), model=model,
                              **scope(task_family="bounded_implementation", task_role=role), claude_account=HOST_ACCOUNT)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("role", ["diagnosis", "quality", "investigation"])
def test_luna_free_form_envelope_roles_remain_available(role):
    admission.refuse_mechanical_task(("gpt-6-luna",), mode="read-only", task_role=role)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("role", ["driver", "security_code", "ukrainian_authoring", "formal-review", "design_approval",
                                  "consult", "consultation", "advice", "adviser"])
def test_luna_free_form_roles_do_not_authorize_excluded_activity_classes(role):
    with pytest.raises(admission.MechanicalAdmissionRefused):
        admission.refuse_mechanical_task(("gpt-6-luna",), mode="read-only", task_role=role)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("family,role", [("readonly_recon", "recon"), ("mechanical_classification", "classification")])
def test_luna_direct_readonly_scope_rechecks_content(family, role):
    admission.refuse_mechanical_task(("gpt-6-luna",), **scope(
        task_family=family, task_role=role, driver_brief=True))
    if family == "readonly_recon":
        admission.refuse_mechanical_task(("gpt-6-luna",), **scope(
            task_family=family, task_role=role, driver_brief=True,
            paths=("Ж.txt",), research_track="l2-uk-en/a1",
            trees=(Tree({"Ж.txt": "Ж".encode()}),)))
    else:
        with pytest.raises(admission.MechanicalAdmissionRefused, match="Cyrillic"):
            admission.refuse_mechanical_task(("gpt-6-luna",), **scope(
                task_family=family, task_role=role, driver_brief=True,
                trees=(Tree({"safe.txt": "Україна".encode()}),)))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("family,role,mode", [
    ("bounded_implementation", "implementation", "workspace-write"),
    ("readonly_recon", "recon", "read-only"),
])
def test_haiku_takes_helper_work_only(family, role, mode, direct):
    """Defect class (#2643): Haiku is admitted to generic implementation or open-ended recon."""
    with pytest.raises(admission.MechanicalAdmissionRefused,
                       match="research-task-family: mechanical_classification or routine_mechanical"):
        admission.refuse_mechanical_task((HAIKU,), **scope(
            task_family=family, task_role=role, mode=mode, driver_brief=direct))
    for allowed, allowed_mode in (("routine_mechanical", "workspace-write"), ("mechanical_classification", "read-only")):
        admission.refuse_mechanical_task((HAIKU,), **scope(task_family=allowed, mode=allowed_mode))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("direct", [False, True])
def test_bounded_routes_keep_distinct_content_rules_and_shared_security_floor(direct):
    model = "gpt-6-luna"
    inputs = scope(task_family="bounded_implementation", task_role="implementation",
                   mode="workspace-write", driver_brief=direct,
                   paths=("tests/code.py",), trees=(Tree({"tests/code.py": "TEXT = 'Україна'".encode()}),))
    if not direct:
        admission.refuse_mechanical_task((model,), **inputs)
    else:
        with pytest.raises(admission.MechanicalAdmissionRefused, match="Cyrillic"):
            admission.refuse_mechanical_task((model,), **inputs)
    inputs["trees"] = (Tree({"scripts/agent_runtime/new_gate.py": b"# security"}),)
    with pytest.raises(admission.MechanicalAdmissionRefused, match="security-sensitive"):
        admission.refuse_mechanical_task((model,), **inputs)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("family", ["bounded_implementation", "routine_mechanical", "readonly_recon", "mechanical_classification"])
def test_haiku_adapter_refuses_danger_even_with_advisory_claims(monkeypatch, tmp_path, family):
    monkeypatch.setattr(admission, "worktree_trees", lambda cwd: [Tree()])
    with pytest.raises(admission.MechanicalAdmissionRefused, match=r"only routine|catalog-eligible"):
        claude.ClaudeAdapter().build_invocation(
            prompt="Inspect the code", mode="danger", cwd=tmp_path, model=HAIKU, task_id=None, session_id=None,
            tool_config={"advisory_envelope": {"advisor_model": "gpt-6.1-sol"},
                         "mechanical_task": {"family": family, "role": "implementation", "paths": ["package-lock.json"]}},
        )
