"""Regression coverage for the dispatch refusal producer-to-query contract (#2670)."""

import contextlib
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import agy_sandbox, checks, cli, git, headroom, host_admission, providers, store, worker
from lu_machinery.dispatcher.types import Invocation, ParsedResult, StartRefusal, TaskSpec
from lu_machinery.orchestration import dispatch_admission, release_pause
from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.telemetry import emit, query
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.opsec_fixtures import TOKEN

HEAD = "a" * 40
PR = {"headRefName": "review/target", "headRefOid": HEAD, "state": "OPEN"}
REPOS = {
    "public": FleetRepo(key="public", github="example/public", local_name="public", role="public-labs"),
    "private": FleetRepo(key="private", github="example/private", local_name="private", role="private-labs"),
}
UNSAFE = f"ORIGINAL PRIVATE PROMPT /home/fixture/private.txt Authorization: Bearer {TOKEN}"
_REAL_AUTHOR_CHECK = checks.check_branch_author_families
pytestmark = pytest.mark.usefixtures("configured_roots")
# AGY copies ``providers.read_only_refusal`` at import. Imported first inside a test that replaces it, AGY kept the
# replacement for every later test of the process.
providers.load("agy")


@pytest.fixture
def batch(tmp_path, monkeypatch):
    batch = tmp_path / "batch_state"
    (batch / "tasks").mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(batch / "tasks"))
    monkeypatch.delenv(emit.TRACEPARENT_ENV, raising=False)
    monkeypatch.setattr(emit, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit, "disk_space", lambda _path: emit.DiskSpace(50 * 2**30, 100 * 2**30))
    return batch


def assert_diagnostic(batch, task, bucket, reason, stage, retryable):
    read = query.open_read(batch, query.TRUSTED_CALLER, repos=REPOS)
    trace = query.trace(read, task)["result"]
    [entry] = trace["timeline"]
    assert trace["failed_stage"] == "admission"
    assert (entry["status"], entry["never_started_reason"]) == ("failed", bucket)
    assert (entry["refusal_reason"], entry["refusal_stage"], entry["refusal_retryable"]) == (reason, stage, retryable)
    assert entry["refusal_message"]
    errors = query.errors(read, hours=1)["result"]
    assert errors["failures_total"] == 1
    assert errors["failures"][0]["refusal_reason"] == reason
    return entry


@pytest.fixture
def dispatch(batch, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, dict(key="public", github="example/public")))
    monkeypatch.setattr(git, "review_branch_start", lambda *a, **k: HEAD)
    monkeypatch.setattr(git, "worktree_plan", lambda *a, **k: (tmp_path / "checkout", "codex/refusal", HEAD))
    monkeypatch.setattr(git, "create_worktree", Mock(side_effect=AssertionError("refused dispatch built a worktree")))
    monkeypatch.setattr(worker, "start", Mock(side_effect=AssertionError("refused dispatch launched a worker")))
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *a: None)
    monkeypatch.setattr(providers, "workspace_sources_refusal", lambda *a: None)
    monkeypatch.setattr(checks, "check_resources", lambda _: None)
    monkeypatch.setattr(headroom, "check_plan", Mock())
    monkeypatch.setattr(headroom, "check_runtime", Mock())
    monkeypatch.setattr(host_admission, "check_credit", Mock())
    monkeypatch.setattr(host_admission, "precheck", Mock())
    monkeypatch.setattr(host_admission, "check", Mock(return_value=SimpleNamespace()))
    monkeypatch.setattr(checks, "check_branch_author_families", Mock(return_value=None))
    monkeypatch.setattr(recorder.GitHubAdapter, "pr_file_rows", lambda *_a: [])
    monkeypatch.setattr(recorder, "_pr", Mock(return_value=PR))
    monkeypatch.setattr(recorder, "_run_json", Mock(return_value={"headRefOid": HEAD, "statusCheckRollup": []}))

    def invoke(*args, expected=2, with_repo=True, mode="read-only"):
        repo = ["--repo", "public"] if with_repo else []
        assert cli.main(["dispatch", "--agent", "sol", "--model", current_sol(), "--mode", mode,
                         "--task-id", "refused", "--prompt", UNSAFE, *repo, *args]) == expected
        worker.start.assert_not_called()
        git.create_worktree.assert_not_called()
        assert store.read("refused", missing_ok=True) is None

    return invoke


def test_bound_attempt_refusal_reports_invalid_inputs_before_reservation(dispatch, batch, tmp_path):
    """Defect class: the bound review's input refusal is rounded into the generic review setup bucket."""
    manifest = tmp_path / "attempt.yaml"
    manifest.write_text("inputs: []\n")
    dispatch("--review-id", "fixture", "--attempt-id", "one", "--review-attempt", str(manifest),
             "--review-access", "full", "--pinned-head", HEAD)
    assert_diagnostic(batch, "refused", "review_setup_refusal", "review_attempt_options", "review_inputs", False)


@pytest.mark.parametrize(("site", "reason"), [
    ("missing-repo", "review_repo_required"),
    ("borrowed-worktree", "review_cwd_conflict"),
    ("unreadable-pr", "review_pr_unavailable"),
    ("missing-pr-branch", "review_branch_invalid"),
    ("invalid-pr-branch", "review_branch_invalid"),
    ("wrong-pr-branch", "review_branch_mismatch"),
    ("wrong-checkout-head", "review_head_mismatch"),
    ("moved-during-tier-read", "review_head_mismatch"),
    ("unreadable-tier", "review_tier_unavailable"),
])
def test_review_target_decisions_retain_their_diagnostics(dispatch, batch, tmp_path, monkeypatch, site, reason):
    """Defect class: distinct target refusals collapse into the generic review setup bucket."""
    args = ["--pr", "42"]
    if site == "borrowed-worktree":
        args += ["--cwd", str(tmp_path / "borrowed")]
    elif site == "unreadable-pr":
        recorder._pr.side_effect = recorder.RecordError(UNSAFE)
    elif site == "missing-pr-branch":
        recorder._pr.return_value = {**PR, "headRefName": None}
    elif site == "invalid-pr-branch":
        recorder._pr.return_value = {**PR, "headRefName": "invalid branch"}
    elif site == "wrong-pr-branch":
        args += ["--branch", "different"]
    elif site == "wrong-checkout-head":
        recorder._pr.return_value = {**PR, "headRefOid": "b" * 40}
    elif site == "moved-during-tier-read":
        monkeypatch.setattr(recorder, "_pr_files_and_tier", lambda *_a: ([], "low"))
        recorder._pr.side_effect = [PR, {**PR, "headRefOid": "b" * 40}]
    elif site == "unreadable-tier":
        monkeypatch.setattr(recorder, "_pr_files_and_tier", Mock(side_effect=OSError(UNSAFE)))
    dispatch(*args, with_repo=(site != "missing-repo"))
    assert_diagnostic(batch, "refused", "review_setup_refusal", reason, "review_target", False)


@pytest.mark.parametrize(("site", "reason"), [
    ("ambient", "read_only_boundary"),
    ("worker-environment", "read_only_boundary"),
    ("native", "native_boundary"),
    ("workspace-sources", "workspace_sources_boundary"),
])
def test_dispatch_boundary_refusal_identifies_the_check(dispatch, batch, monkeypatch, site, reason):
    """Defect class: a pre-start boundary refusal loses the check that refused it."""
    if site == "native":
        monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: UNSAFE)
    elif site == "workspace-sources":
        monkeypatch.setattr(providers, "workspace_sources_refusal", lambda *a: UNSAFE)
    else:
        monkeypatch.setattr(providers, "read_only_refusal", lambda _agent, env=None: (
            UNSAFE if (env is None) == (site == "ambient") else None
        ))
    dispatch(mode="workspace-write" if site == "workspace-sources" else "read-only")
    assert_diagnostic(batch, "refused", "boundary_refusal", reason, "dispatch_boundary", False)


@pytest.mark.parametrize(("site", "reason", "retryable"), [
    ("early-pause", "release_paused", True),
    ("child-cap", "turn_child_cap", True),
    ("review-child-cap", "turn_review_child_cap", True),
    ("host-preflight", "host_preflight", True),
    ("host-check", "host_capacity", True),
    ("reserve", "slot_reservation", False),
    ("late-pause", "release_paused", True),
])
def test_capacity_refusal_identifies_the_recording_path(dispatch, batch, monkeypatch, site, reason, retryable):
    """Defect class: a capacity refusal loses the decision and whether the same request may succeed later."""
    refusal = Mock(side_effect=host_admission.Refused(UNSAFE, 3))
    extra_args: tuple[str, ...] = ()
    if site == "early-pause":
        monkeypatch.setattr(release_pause, "evaluate_dispatch_admission", lambda *a, **k: (None, UNSAFE))
    elif site == "late-pause":
        monkeypatch.setattr(release_pause, "evaluate_dispatch_admission", lambda *a, **k: (None, None))
        monkeypatch.setattr(dispatch_admission, "release_pause_refusal", lambda *a: UNSAFE)

        @contextlib.contextmanager
        def reserve(task_id, *_a, **_kw):
            hold = dict(task_id=task_id, run_nonce="a" * 32, status="spawning", schema_version=2,
                        admission_hold={"admitted_at": store.now()}, started_at=store.now())
            store.replace(hold)
            try:
                yield hold
            finally:
                store.record_path(task_id).unlink()

        monkeypatch.setattr(host_admission, "reserve", reserve)
    else:
        check = {
            "child-cap": "check_turn_child_cap",
            "review-child-cap": "check_turn_child_cap",
            "host-preflight": "precheck",
            "host-check": "check",
            "reserve": "reserve",
        }[site]
        if site == "review-child-cap":
            extra_args = ("--review-profile", "code")
        monkeypatch.setattr(host_admission, check, refusal)
    dispatch(*extra_args, expected=3)
    assert_diagnostic(batch, "refused", "admission_capacity", reason, "dispatch_capacity", retryable)


@pytest.mark.parametrize(("site", "reason", "stage", "retryable"), [
    ("explicit-family", "review_independence", "review_eligibility", False),
    ("branch-authorship", "review_authorship_unavailable", "review_authorship", False),
    ("subject", "review_subject_excluded", "review_eligibility", False),
    ("ci-unavailable", "review_ci_unavailable", "review_ci", True),
    ("ci-wrong-head", "review_ci_unverifiable", "review_ci", False),
    ("ci-failed", "review_ci_failed", "review_ci", False),
    ("ci-incoherent", "review_ci_incoherent", "review_ci", True),
    ("budget-lock", "review_budget_lock", "review_budget", False),
    ("budget-read", "review_budget_unavailable", "review_budget", False),
])
def test_review_checks_report_the_refusing_decision(dispatch, batch, monkeypatch, site, reason, stage, retryable):
    """Defect class: review policy or prerequisite failures lose their typed reasons between the check and query."""
    args = ["--pr", "42", "--review-profile", "infra"]
    if site == "explicit-family":
        args += ["--review-author-model", current_sol()]
    elif site == "branch-authorship":
        monkeypatch.setattr(checks, "check_branch_author_families", _REAL_AUTHOR_CHECK)
        monkeypatch.setattr(recorder, "default_branch_review_base", Mock(side_effect=recorder.RecordError(UNSAFE)))
    elif site == "subject":
        args += ["--subject-family", "openai"]
    elif site == "ci-unavailable":
        recorder._run_json.side_effect = recorder.RecordError(UNSAFE)
    elif site == "ci-wrong-head":
        recorder._run_json.return_value = {"headRefOid": "b" * 40, "statusCheckRollup": []}
    elif site == "ci-failed":
        recorder._run_json.return_value["statusCheckRollup"] = [
            {"__typename": "CheckRun", "name": "CI Gate", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
    elif site == "ci-incoherent":
        recorder._run_json.return_value["statusCheckRollup"] = [
            {"__typename": "CheckRun", "name": "CI Gate", "status": "IN_PROGRESS", "conclusion": ""},
            {"__typename": "CheckRun", "name": "Fleet security / Fleet security gate", "status": "IN_PROGRESS",
             "conclusion": "SUCCESS", "startedAt": "2026-12-07T15:47:13Z", "completedAt": "2026-12-07T15:47:16Z"},
        ]
    elif site == "budget-lock":
        monkeypatch.setattr(git, "review_budget_lock", Mock(side_effect=PermissionError(UNSAFE)))
    elif site == "budget-read":
        monkeypatch.setattr(recorder, "dispatch_budget_check", Mock(side_effect=recorder.RecordError(UNSAFE)))
    dispatch(*args)
    assert_diagnostic(batch, "refused", "review_setup_refusal", reason, stage, retryable)


@pytest.mark.parametrize(("site", "reason"), [
    ("default-read-only", "worker_read_only_boundary"),
    ("labelled-claude", "worker_read_only_boundary"),
    ("launcher-construction", "worker_filesystem_boundary"),
    ("launcher-receipt", "worker_filesystem_boundary"),
    ("agy-receipt", "worker_agy_boundary"),
])
def test_supervisor_reports_boundary_refusal_through_settlement(batch, tmp_path, monkeypatch, site, reason):
    """Defect class: the worker knows its refusing boundary but drops the reason in settlement."""
    from lu_machinery.dispatcher import write_boundary

    agent, model, account = {
        "labelled-claude": ("claude", "claude-opus-5-5", "b"),
        "agy-receipt": ("agy", "gemini-4-neon-high", None),
    }.get(site, ("codex", current_sol(), None))
    exit_code = agy_sandbox.REFUSED if agent == "agy" else write_boundary.REFUSED
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    tasks = batch / "tasks"
    (tasks / "logs").mkdir()
    prompt_file = tmp_path / "input.txt"
    prompt_file.write_text(UNSAFE)
    spec = TaskSpec("refused", agent, model, "high", "read-only", workspace, prompt_file,
                    tasks / "refused.result", claude_account=account)
    record = store.new_record(spec, {"key": "public", "github": "example/public"}, "main", HEAD,
                              {"research_owned_path": []})
    record["prompt_file"] = str(tasks / "refused.prompt")
    path = store.create(record, UNSAFE.encode())

    monkeypatch.setattr(worker, "_allowance", Mock(return_value=None))
    monkeypatch.setattr(worker, "_reap_settled", Mock())
    monkeypatch.setattr(worker, "ensure_scratch_root", lambda: tmp_path)
    monkeypatch.setattr(worker, "_prepare_codex_scratch", Mock())
    monkeypatch.setattr(worker, "_admit_invocation", lambda _spec, invocation, _record: invocation)
    monkeypatch.setattr(worker, "_build_invocation", lambda *_a, **_kw: Invocation(
        [sys.executable, "-c", f"raise SystemExit({exit_code})"], None, {}, None,
    ))
    monkeypatch.setattr(git, "pin_settlement_registry", Mock())
    monkeypatch.setattr(git, "snapshot_delivery", Mock(return_value={}))
    monkeypatch.setattr(headroom, "check_plan", Mock())
    monkeypatch.setattr(headroom, "check_runtime", Mock())
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a: (
        UNSAFE if site in {"default-read-only", "labelled-claude"} else None
    ))
    monkeypatch.setattr(providers.load(agent), "parse", Mock(return_value=ParsedResult(None, None, UNSAFE)))
    if site == "launcher-construction":
        monkeypatch.setattr(worker, "_boundary_invocation", Mock(side_effect=ValueError(UNSAFE)))
    else:
        monkeypatch.setattr(worker, "_boundary_invocation", lambda _spec, invocation, _task: invocation)
    monkeypatch.setattr(write_boundary, "verify", lambda *_a: (
        {"status": "refused"}, f"write_boundary_refused: {UNSAFE}",
    ))
    monkeypatch.setattr(agy_sandbox, "verify", lambda *_a: ({"status": "refused"}, None, UNSAFE))

    worker.supervise(path, {}, 10)
    settled = store.read("refused")
    assert settled["never_started_reason"] == "boundary_refusal", settled["error"]
    assert_diagnostic(batch, "refused", "boundary_refusal", reason, "worker_boundary", False)


@pytest.mark.parametrize("repo", ["public", "private"])
def test_exported_refusals_do_not_copy_diagnostics_or_accept_spoofed_fields(batch, repo):
    """Defect class: unsafe record input reaches JSONL or the derived trace and errors."""
    store.record_admission_refusal("refused", "codex", {"repo": repo, "prompt": UNSAFE}, StartRefusal.REVIEW_SETUP,
                                  detail=UNSAFE, refusal_reason=store.RefusalReason.REVIEW_CI_UNAVAILABLE)
    [receipt] = store.list_tasks()
    assert UNSAFE in receipt["error"]
    entry = assert_diagnostic(batch, "refused", "review_setup_refusal", "review_ci_unavailable", "review_ci", True)
    stream = batch / "telemetry" / "events" / repo
    [segment] = stream.glob("*.jsonl")
    assert entry["refusal_message"] == "Wait for required check data to become readable."
    for marker in ("ORIGINAL PRIVATE PROMPT", "/home/fixture/private.txt", TOKEN):
        assert marker not in segment.read_text()
        assert marker not in str(entry)

    record = {"task_id": "spoof", "run_nonce": "a" * 32, "repo": repo, "status": "failed",
              "never_started_reason": "review_setup_refusal", "error": UNSAFE}
    for value in (UNSAFE, {"nested": UNSAFE}, "disk_pressure"):
        event = emit.settlement_event({**record, "refusal_reason": value,
                                       "refusal_stage": UNSAFE, "refusal_retryable": True}, repos=REPOS)
        assert emit.validate_event(event) is None
        assert not set(emit.REFUSAL_FIELDS) & event.keys()
        assert emit.validate_event({**event, "refusal_reason": value}) == "bad_refusal_diagnostic"


def test_legacy_and_typed_rows_keep_the_same_failure_totals(batch):
    """Defect class: refusal subreason changes the existing admission failure bucket or double counts a run."""
    store.record_admission_refusal("legacy", "codex", {"repo": "public"}, StartRefusal.REVIEW_SETUP, detail=UNSAFE)
    store.record_admission_refusal("typed", "codex", {"repo": "public"}, StartRefusal.REVIEW_SETUP,
                                  refusal_reason=store.RefusalReason.REVIEW_HEAD_MISMATCH)
    read = query.open_read(batch, query.PUBLIC_CALLER, repos=REPOS)
    result = query.errors(read, hours=1)["result"]
    assert result["failures_total"] == 2
    assert result["failures_by_code"] == {"admission:review_setup_refusal": 2}
    [legacy] = query.trace(read, "legacy")["result"]["timeline"]
    assert not set(emit.REFUSAL_FIELDS) & legacy.keys()
    assert "refusal_message" not in legacy
