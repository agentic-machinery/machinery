"""Tests for scripts/review/closeout_cli.py — the state-file-backed CLI that
wires target resolution, scope baseline, findings, and reviewer resolution
together for the local-code-review skill."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from tests.helpers import current_sol

CURRENT_SOL = current_sol()

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lu_machinery.common.git_context import sanitized_git_env
from tests.agent_runtime.attempt_boundary_support import (
    CLAUDE_AMBIENT_AUTH,
    _mock_selected_account_runtime,
    _private_json,
)
from tests.helpers.python import project_python
from tests.review.conftest import (
    grok_review_on,  # noqa: F401  (the catalog with its one Grok review switch on)
    neon_code_review_on,  # noqa: F401  (Neon's code/infra review outside the #2356 pause)
)


@pytest.fixture(autouse=True)
def isolated_live_snapshot(monkeypatch):
    from lu_machinery.fleet import credit_lane

    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **_kwargs: None)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # sanitized_git_env() strips GIT_DIR/GIT_WORK_TREE/etc — without it, running
    # this suite from inside a `git commit` pre-commit hook leaks the OUTER
    # repo's git env into these calls and silently operates on the wrong repo.
    return subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True, env=sanitized_git_env(), timeout=30
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "trunk")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _run_cli(state_file: Path, *args: str, real_process: bool = False) -> subprocess.CompletedProcess[str]:
    project_root = Path(__file__).resolve().parents[2]
    command = [str(project_python()), "-m", "lu_machinery.review.closeout_cli", "--state-file", str(state_file), *args]
    if real_process:
        if args[0] == "resolve-reviewer" and "--routing-snapshot-file" not in args:
            pytest.fail("real-process reviewer tests must inject --routing-snapshot-file")
        return subprocess.run(command, cwd=str(project_root), capture_output=True, text=True, timeout=30)

    # Every command still enters the CLI parser and checks its own result and
    # state file. Keep a real process case below for the launch boundary.
    from lu_machinery.review import closeout_cli

    stdout, stderr = io.StringIO(), io.StringIO()
    with chdir(project_root), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            returncode = closeout_cli.main(["--state-file", str(state_file), *args])
        except SystemExit as exc:
            returncode = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    return subprocess.CompletedProcess(command, returncode, stdout.getvalue(), stderr.getvalue())


def test_full_flow_target_freeze_expansion_cycle_reviewer_findings(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    state_file = tmp_path / "state.json"

    target_proc = _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo))
    assert target_proc.returncode == 0, target_proc.stderr
    target_payload = json.loads(target_proc.stdout)
    assert target_payload["changed_paths"] == ["feature.py"]

    freeze_proc = _run_cli(
        state_file,
        "freeze",
        "--issue",
        "#5283",
        "--intended-behavior",
        "add feature",
        "--non-goals",
        "no refactors",
        "--owner-boundary",
        "repo root",
        "--review-profile",
        "infra",
        "--risk",
        "low",
    )
    assert freeze_proc.returncode == 0, freeze_proc.stderr
    assert "#5283" in freeze_proc.stdout

    # No further local changes yet — expansion breaker must not trigger.
    expansion_proc = _run_cli(state_file, "check-expansion", "--repo-root", str(repo))
    assert json.loads(expansion_proc.stdout)["triggered"] is False

    # Simulate review-triggered scope creep: many more files than 2x baseline.
    for i in range(5):
        (repo / f"extra{i}.py").write_text("x = 1\n" * 20, encoding="utf-8")
    expansion_proc2 = _run_cli(state_file, "check-expansion", "--repo-root", str(repo))
    result2 = json.loads(expansion_proc2.stdout)
    assert result2["triggered"] is True

    cycle_proc = _run_cli(state_file, "record-cycle", "--outstanding-count", "5")
    assert json.loads(cycle_proc.stdout)["triggered"] is False
    _run_cli(state_file, "record-cycle", "--outstanding-count", "5")
    cycle_proc3 = _run_cli(state_file, "record-cycle", "--outstanding-count", "5")
    assert json.loads(cycle_proc3.stdout)["triggered"] is True

    reviewer_proc = _run_cli(state_file, "resolve-reviewer", "--author-model", "claude")
    assert reviewer_proc.returncode == 0, reviewer_proc.stderr
    resolution = json.loads(reviewer_proc.stdout)
    # Non-Google authors resolve to Gemini 4 Neon first (#4322).
    assert resolution["selected"]["name"] == "gemini-4-neon-high"
    assert resolution["selected"]["concrete_model"] == "gemini-4-neon"
    assert resolution["selected"]["route"] == "agy"
    assert resolution["policy_version"] == "deterministic-formal-routing.v2"
    assert resolution["resolved_risk"] == "medium"

    raise_proc = _run_cli(
        state_file, "finding", "raise", "--id", "F1", "--summary", "issue", "--source", "reviewer:grok"
    )
    assert raise_proc.returncode == 0, raise_proc.stderr
    apply_before_adjudicate = _run_cli(state_file, "finding", "apply", "--id", "F1")
    assert apply_before_adjudicate.returncode != 0

    adjudicate_proc = _run_cli(
        state_file,
        "finding",
        "adjudicate",
        "--id",
        "F1",
        "--disposition",
        "in_scope_blocker",
        "--rationale",
        "real bug",
    )
    assert adjudicate_proc.returncode == 0, adjudicate_proc.stderr
    apply_proc = _run_cli(state_file, "finding", "apply", "--id", "F1")
    assert apply_proc.returncode == 0, apply_proc.stderr

    report_proc = _run_cli(state_file, "finding", "report")
    assert "F1" in report_proc.stdout
    assert "applied" in report_proc.stdout

    # State persisted across every invocation via one JSON file.
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["baseline"]["issue_ref"] == "#5283"
    assert state["cycle_outstanding_counts"] == [5, 5, 5]
    assert len(state["findings"]) == 3  # raised, adjudicated, applied


def test_resolve_reviewer_persists_resolution_to_state_file(tmp_path):
    """resolve-reviewer must write a durable receipt to --state-file, not
    just print JSON to stdout — drivers read the resolution back from disk."""
    state_file = tmp_path / "state.json"
    assert not state_file.exists()
    snapshot_file = tmp_path / "routing-snapshot.json"
    snapshot_file.write_text(json.dumps({"codex": "healthy", "claude": "healthy"}), encoding="utf-8")

    proc = _run_cli(
        state_file,
        "resolve-reviewer",
        "--author-model",
        "claude",
        "--owned-path",
        "ordinary.py",
        "--routing-snapshot-file",
        str(snapshot_file),
        real_process=True,
    )
    assert proc.returncode == 0, proc.stderr

    assert state_file.exists()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    resolution = state["resolved_reviewer"]
    selected = resolution["selected"]
    assert selected["concrete_model"] == "gemini-4-neon"
    assert selected["family"] == "google"
    assert selected["route"] == "agy"
    assert resolution["policy_version"] == "deterministic-formal-routing.v2"
    # On-disk receipt matches the stdout payload exactly.
    assert resolution == json.loads(proc.stdout)


@pytest.mark.parametrize("profile", ["code", "Code", " CODE ", "infra", "InFrA"])
@pytest.mark.parametrize("existing_state", [False, True])
def test_reviewer_without_target_or_owned_path_refuses_with_typed_reason(tmp_path, profile, existing_state):
    state = tmp_path / "state.json"
    if existing_state:
        state.write_text("{}", encoding="utf-8")
    proc = _run_cli(
        state, "resolve-reviewer", "--author-model", CURRENT_SOL, "--risk", "low", "--review-profile", profile
    )
    assert proc.returncode == 1
    assert json.loads(proc.stderr) == {
        "error": "review_target_required: resolve the target first or supply --owned-path"
    }
    if existing_state:
        assert state.read_text(encoding="utf-8") == "{}"
    else:
        assert not state.exists()


@pytest.mark.parametrize("profile", ["code", "Code", " CODE ", "infra", "InFrA"])
@pytest.mark.parametrize("owned_path,risk", [("ordinary.py", "low"), ("lu_machinery/dispatch.py", "critical")])
def test_reviewer_with_owned_path_preserves_security_floor(tmp_path, profile, owned_path, risk):
    state = tmp_path / "state.json"
    proc = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model",
        "claude-opus-5-6",
        "--risk",
        "low",
        "--review-profile",
        profile,
        "--owned-path",
        owned_path,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["resolved_risk"] == risk
    assert payload["selected"]["concrete_model"] == "gemini-4-neon"
    assert json.loads(state.read_text(encoding="utf-8"))["resolved_reviewer"] == payload


@pytest.mark.parametrize("field", ["base_sha", "head_sha"])
def test_state_file_sha_validation_precedes_git(tmp_path, monkeypatch, field):
    repo = _init_repo(tmp_path)
    state = tmp_path / "state.json"
    assert _run_cli(state, "target", "--mode", "commit", "--commit", "HEAD", "--repo-root", str(repo)).returncode != 0
    # A commit target needs a parent; use a local target's canonical structure.
    assert _run_cli(state, "target", "--mode", "local", "--repo-root", str(repo)).returncode == 0
    record = json.loads(state.read_text())
    record["target"][field] = "--not-a-sha"
    state.write_text(json.dumps(record))

    def unexpected(*_args):
        pytest.fail("invalid state-file SHA must refuse before git")

    monkeypatch.setattr("lu_machinery.review.closeout_cli.git_changed_paths", unexpected)
    proc = _run_cli(state, "resolve-reviewer", "--author-model", CURRENT_SOL)
    assert proc.returncode == 1
    assert json.loads(proc.stderr)["error"] == "target_sha_invalid"


def test_resolve_reviewer_persists_fail_closed_resolution(tmp_path):
    state_file = tmp_path / "state.json"
    proc = _run_cli(state_file, "resolve-reviewer", "--author-model", "unknown-seat", "--owned-path", "ordinary.py")
    assert proc.returncode != 0

    state = json.loads(state_file.read_text(encoding="utf-8"))
    resolution = state["resolved_reviewer"]
    assert resolution["selected"] is None
    assert resolution["fail_closed_reason"] is not None


def test_resolve_reviewer_cli_selects_single_reviewer_outside_union_for_cursor_auto(tmp_path):
    state_file = tmp_path / "state.json"
    proc = _run_cli(
        state_file,
        "resolve-reviewer",
        "--author-model",
        "cursor-auto",
        "--owned-path",
        "ordinary.py",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["fail_closed_reason"] is None
    assert payload["selected"] is not None
    assert payload["selected"]["family"] not in {"xai", "moonshot"}
    assert payload["quorum"] == []


@pytest.mark.usefixtures("grok_review_on")
@pytest.mark.usefixtures("neon_code_review_on")
def test_resolve_reviewer_cli_excludes_fresh_zero_allowance_on_non_claude_lane(tmp_path):
    """A fresh zero allowance on AGY must exclude the seat before reviewer ranking."""
    path = tmp_path / "routing.json"
    path.write_text(json.dumps({
        "diagnostics": {"stale": False},
        "agents": {
            "agy": {"remaining_pct": 0, "freshness": "fresh", "age_s": 30},
            "grok": {"remaining_pct": 80, "freshness": "fresh", "age_s": 30},
        },
        "codex_accounts": {"codex:a": {"eligible": False}, "codex:b": {"eligible": False}},
    }), encoding="utf-8")
    proc = _run_cli(
        tmp_path / "state.json", "resolve-reviewer",
        "--author-model", "claude-sonnet-5-5",
        "--review-profile", "code", "--risk", "medium", "--owned-path", "ordinary.py",
        "--routing-snapshot-file", str(path),
    )

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    neon = next(row for row in payload["trace"] if row["name"] == "gemini-4-neon-high")
    assert neon["status"] == "excluded"
    assert neon["reason"] == neon["capacity"]["hard_reason"] == "Review allowance exhausted (0% remaining)"
    assert payload["selected"]["name"] == "grok-4.7-native"


@pytest.mark.usefixtures("grok_review_on")
@pytest.mark.parametrize("adapter", ["lu_machinery/agent_runtime/adapters/grok_build.py",
                                     "lu_machinery/dispatcher/providers/grok.py"])
@pytest.mark.parametrize("risk", ["medium", "high"])
def test_resolve_reviewer_cli_excludes_grok_for_grok_adapter_path(tmp_path, risk, adapter):
    state_file = tmp_path / "state.json"
    proc = _run_cli(
        state_file,
        "resolve-reviewer",
        "--author-model",
        f"codex:{CURRENT_SOL}",
        "--domain",
        "infra",
        "--risk",
        risk,
        "--owned-path",
        adapter,
        "--routing-snapshot-file",
        str(_write_claude_unhealthy_snapshot(tmp_path)),
    )
    payload = json.loads(proc.stdout)
    assert payload["resolved_risk"] == "critical"
    grok_entries = [entry for entry in payload["trace"] if entry["family"] == "xai"]
    grok = next(entry for entry in grok_entries if entry["name"] == "grok-4.7-native")
    assert grok["status"] == "excluded"
    assert "subject exclusion" in grok["reason"]
    assert "subject seat grok" in grok["reason"]
    assert all(entry["status"] == "excluded" for entry in grok_entries)
    assert payload["selected"] is None or payload["selected"]["family"] != "xai"
    selected = payload["selected"]
    assert selected is None or selected["family"] not in {"openai", "xai"}
    assert proc.returncode == (1 if selected is None else 0)


def _write_claude_unhealthy_snapshot(tmp_path: Path) -> Path:
    path = tmp_path / "routing.json"
    path.write_text(json.dumps({"claude": "unhealthy"}), encoding="utf-8")
    return path


def test_resolve_reviewer_cli_help_documents_subject_seat():
    proc = _run_cli(Path("/tmp/unused-closeout-state.json"), "resolve-reviewer", "--help")
    assert proc.returncode == 0, proc.stderr
    help_text = proc.stdout
    assert "--subject-seat" in help_text
    assert "--subject-family" in help_text
    assert "--owned-path" in help_text
    assert "--claude-account" in help_text
    assert "--claude-account b" in help_text
    assert "Default: none" in help_text
    assert "grok_build.py" in help_text
    assert "Outputs:" in help_text
    assert "Exit codes:" in help_text
    assert "Related:" in help_text
    assert "refusing to guess" in help_text or "fails closed" in help_text


def test_resolve_reviewer_seats_an_explicit_api_key_without_a_plan_meter(tmp_path, monkeypatch):
    """The review resolver refused a spend-capped label as MODEL_HEADROOM_USAGE_UNKNOWN."""
    from lu_machinery.agent_runtime import model_pause

    monkeypatch.setenv("HOME", str(tmp_path))
    for key in (*CLAUDE_AMBIENT_AUTH, "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    _mock_selected_account_runtime(tmp_path, monkeypatch)
    config_dir = tmp_path / "claude-config"
    config_dir.mkdir(mode=0o700)
    _private_json(config_dir / "settings.json", {"apiKeyHelper": "fixture-helper-command"})
    binding = tmp_path / "claude_accounts.json"
    entry = {"config_dir": str(config_dir)}
    _private_json(binding, {"schema_version": 1, "accounts": {"kk": entry}})
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(binding))
    policy_path = tmp_path / "model-pause.json"
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 90}]}
    _private_json(policy_path, policy)
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy_path))
    monkeypatch.setattr(model_pause, "routing_budget_used_pct", lambda _lane, *, account: None)
    snapshot = tmp_path / "routing.json"
    snapshot.write_text(json.dumps({"claude": "healthy", "agy": "unhealthy", "agy:gemini:b": "unhealthy", "grok": "unhealthy"}))
    state_file = tmp_path / "state.json"
    args = ("resolve-reviewer", "--author-model", CURRENT_SOL, "--review-profile", "infra", "--risk", "critical",
            "--owned-path", "feature.py", "--routing-snapshot-file", str(snapshot))

    subscription = _run_cli(state_file, *args, "--claude-account", "a")
    assert subscription.returncode == 1, subscription.stdout
    claude = next(seat for seat in json.loads(subscription.stdout)["trace"] if seat["route"] == "claude")
    assert claude["reason"].startswith("MODEL_HEADROOM_USAGE_UNKNOWN")

    api_key = _run_cli(state_file, *args, "--claude-account", "kk")
    receipt = json.loads(api_key.stdout)
    claude = next(seat for seat in receipt["trace"] if seat["route"] == "claude")
    assert api_key.returncode == 0, claude["reason"]
    assert receipt["selected"]["route"] == "claude"
    assert receipt["claude_account"] == {"label": "kk", "source": "explicit", "route": "api-key", "meter": None}
    assert json.loads(state_file.read_text())["resolved_reviewer"] == receipt

    _private_json(policy_path, {**policy, "pauses": [{"pattern": "claude-*", "until": "2999-01-01T00:00:00Z"}]})
    paused = _run_cli(state_file, *args, "--claude-account", "kk")
    assert paused.returncode == 1 and "MODEL_PAUSED" in paused.stdout

    _private_json(policy_path, policy)
    _private_json(binding, {"schema_version": 1, "accounts": {"kk": {**entry, "max_budget_usd": None}}})
    uncapped = _run_cli(state_file, *args, "--claude-account", "kk")
    assert uncapped.returncode == 1 and "claude_account_budget_cap_unresolved" in uncapped.stdout


def test_resolve_reviewer_cli_rejects_learner_semantic_profile_before_dispatch(tmp_path):
    state_file = tmp_path / "state.json"
    unsupported = _run_cli(
        state_file,
        "resolve-reviewer",
        "--author-model",
        "claude",
        "--review-profile",
        "content",
    )

    assert unsupported.returncode != 0
    payload = json.loads(unsupported.stdout)
    assert payload["selected"] is None
    assert payload["trace"] == []
    assert "unsupported local-code-review profile" in payload["fail_closed_reason"]
    assert "post-build-review" in payload["fail_closed_reason"]
    assert "review-loop/references/ukrainian.md, § Seats" in payload["fail_closed_reason"]


def test_behavior_proof_recording_round_trips_into_receipt(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    state_file = tmp_path / "state.json"
    assert _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo)).returncode == 0
    assert _run_cli(state_file, *_freeze_kwargs("#5302")).returncode == 0

    common = (
        "--status",
        "pass",
        "--command",
        ".venv/bin/python -m lu_machinery.review.closeout_cli --help",
        "--cwd",
        str(repo),
        "--exit-code",
        "0",
        "--observation",
        "command completed and printed help",
        "--evidence-ref",
        "test:closeout-cli-help",
    )
    aware = _run_cli(state_file, "behavior-proof", "record", "--surface", "source_aware", *common)
    blind = _run_cli(state_file, "behavior-proof", "record", "--surface", "source_blind", *common)
    assert aware.returncode == 0, aware.stderr
    assert blind.returncode == 0, blind.stderr

    recorded = json.loads(_run_cli(state_file, "behavior-proof", "emit").stdout)
    assert recorded["schema_version"] == "behavior-proof.v1"
    assert recorded["source_aware"]["clauses"][0]["claim"] == "add feature"
    assert recorded["source_blind"]["blind_enforced"] is False

    review_file = tmp_path / "review.json"
    review_file.write_text(
        json.dumps(
            {
                "schema_version": "code-review-findings.v1",
                "overall": {"correctness": "correct", "explanation": "clean", "confidence": 0.9},
                "findings": [],
            }
        ),
        encoding="utf-8",
    )
    project_root = Path(__file__).resolve().parents[2]
    verify = subprocess.run(
        [
            str(project_python()),
            "-m",
            "lu_machinery.verify_review",
            "--review-file",
            str(review_file),
            "--mode",
            "local",
            "--repo-root",
            str(repo),
            "--expected-input-sha256",
            recorded["source_aware"]["clauses"][0]["target_input_sha256"],
            "--issue-ref",
            "#5302",
            "--scope-json",
            '{"owner_boundary":"repo root"}',
            "--author-model",
            "author-model",
            "--author-family",
            "openai",
            "--author-harness",
            "codex",
            "--author-selection-reason",
            "implementation",
            "--reviewer-model",
            "reviewer-model",
            "--reviewer-family",
            "xai",
            "--reviewer-harness",
            "grok",
            "--reviewer-selection-reason",
            "cross-family-review",
            "--tests-json",
            '{"commands":["pytest"],"passed":true}',
            "--behavior-proof-state-file",
            str(state_file),
            "--routing-lineage-json",
            '{"implementation_agent":"test","accountable_advisor":"test"}',
        ],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert verify.returncode == 0, verify.stderr
    receipt = json.loads(verify.stdout)
    assert receipt["behavior_proof"]["source_aware"] == recorded["source_aware"]
    assert receipt["behavior_proof"]["source_blind"]["blind_enforcement"] == "declared-blind/unenforced"


def test_behavior_proof_record_rejects_malformed_proof_and_baseline_before_mutation(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    state_file = tmp_path / "state.json"
    assert _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo)).returncode == 0
    assert _run_cli(state_file, *_freeze_kwargs()).returncode == 0

    record_args = (
        "behavior-proof",
        "record",
        "--surface",
        "source_aware",
        "--status",
        "pass",
        "--step",
        "open the feature",
        "--result",
        "feature opened",
        "--observation",
        "visible",
        "--evidence-ref",
        "test:manual",
    )
    valid_state = json.loads(state_file.read_text(encoding="utf-8"))
    for malformed in (None, [], "not-an-object"):
        state = json.loads(json.dumps(valid_state))
        state["behavior_proof"] = malformed
        state_file.write_text(json.dumps(state), encoding="utf-8")
        before = state_file.read_bytes()
        proc = _run_cli(state_file, *record_args)
        assert proc.returncode != 0
        assert json.loads(proc.stderr)["error"] == "behavior_proof_must_be_object"
        assert state_file.read_bytes() == before

    state = json.loads(json.dumps(valid_state))
    state["target_args"] = ["not", "an", "object"]
    state_file.write_text(json.dumps(state), encoding="utf-8")
    before = state_file.read_bytes()
    proc = _run_cli(state_file, *record_args)
    assert proc.returncode != 0
    assert json.loads(proc.stderr)["error"] == "target_args_must_be_object"
    assert state_file.read_bytes() == before

    state = json.loads(json.dumps(valid_state))
    state["baseline"].pop("target")
    state_file.write_text(json.dumps(state), encoding="utf-8")
    before = state_file.read_bytes()
    proc = _run_cli(state_file, *record_args)
    assert proc.returncode != 0
    assert json.loads(proc.stderr)["error"] == "baseline_target_invalid"
    assert state_file.read_bytes() == before

    state_file.write_text(json.dumps({"baseline": {"intended_behavior": "partial"}}), encoding="utf-8")
    proc = _run_cli(state_file, *record_args)
    assert proc.returncode != 0
    assert json.loads(proc.stderr)["error"] == "baseline_issue_ref_invalid"


def test_behavior_proof_record_rejects_empty_steps_and_emit_before_record(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    state_file = tmp_path / "state.json"
    assert _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo)).returncode == 0
    assert _run_cli(state_file, *_freeze_kwargs()).returncode == 0

    emit = _run_cli(state_file, "behavior-proof", "emit")
    assert emit.returncode != 0
    assert json.loads(emit.stderr)["error"] == "no behavior proof recorded yet"

    common = (
        "behavior-proof",
        "record",
        "--surface",
        "source_aware",
        "--status",
        "pass",
        "--result",
        "done",
        "--observation",
        "visible",
        "--evidence-ref",
        "test:manual",
    )
    for flag in ("--command", "--step"):
        proc = _run_cli(state_file, *common, flag, "   ")
        assert proc.returncode != 0
        assert json.loads(proc.stderr)["error"] == "passing proof requires --command or --step"


def test_behavior_proof_na_is_versioned_and_preserves_explicit_blind_enforcement(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    state_file = tmp_path / "state.json"
    assert _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo)).returncode == 0
    assert _run_cli(state_file, *_freeze_kwargs()).returncode == 0

    missing_reason = _run_cli(state_file, "behavior-proof", "record", "--surface", "source_blind", "--status", "n/a")
    assert missing_reason.returncode != 0
    assert json.loads(missing_reason.stderr)["error"] == "n/a proof requires --reason"
    recorded = _run_cli(
        state_file,
        "behavior-proof",
        "record",
        "--surface",
        "source_blind",
        "--status",
        "n/a",
        "--reason",
        "no user-visible surface",
    )
    assert recorded.returncode == 0, recorded.stderr
    proof = json.loads(recorded.stdout)
    assert proof["schema_version"] == "behavior-proof.v1"
    assert "blind_enforced" not in proof["source_blind"]

    explicit = _run_cli(
        state_file,
        "behavior-proof",
        "record",
        "--surface",
        "source_blind",
        "--status",
        "n/a",
        "--reason",
        "isolation unavailable",
        "--blind-enforced",
    )
    assert explicit.returncode == 0, explicit.stderr
    assert json.loads(explicit.stdout)["source_blind"]["blind_enforced"] is True


def test_closeout_cli_invalid_json_state_is_structured(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text("{not-json", encoding="utf-8")
    proc = _run_cli(state_file, "target", "--mode", "local", real_process=True)
    assert proc.returncode != 0
    assert "state_invalid_json" in json.loads(proc.stderr)["error"]


def test_check_expansion_commit_mode_measures_committed_fixes_not_clean_tree(tmp_path):
    """A commit/branch/pr-mode baseline must be re-measured against the
    committed post-fix head, not the (always-clean) local working tree.

    Before the fix, check-expansion always called resolve_local_target,
    which reads clean_tree=True/no changed_paths for *any* committed fix —
    silently hiding real scope creep that landed as a commit rather than an
    uncommitted change.
    """
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature commit")
    state_file = tmp_path / "state.json"

    target_proc = _run_cli(state_file, "target", "--mode", "commit", "--commit", "HEAD", "--repo-root", str(repo))
    assert target_proc.returncode == 0, target_proc.stderr
    assert json.loads(target_proc.stdout)["changed_paths"] == ["feature.py"]

    freeze_proc = _run_cli(
        state_file,
        "freeze",
        "--issue",
        "#5286",
        "--intended-behavior",
        "add feature",
        "--non-goals",
        "no refactors",
        "--owner-boundary",
        "repo root",
    )
    assert freeze_proc.returncode == 0, freeze_proc.stderr

    # Positive: no further commits yet — re-diffing frozen base vs current
    # HEAD (still the same commit) must not trigger.
    expansion_clean = _run_cli(state_file, "check-expansion", "--repo-root", str(repo), "--current-head", "HEAD")
    assert expansion_clean.returncode == 0, expansion_clean.stderr
    assert json.loads(expansion_clean.stdout)["triggered"] is False

    # Negative (the bug this guards): commit review-triggered scope creep,
    # leaving the working tree clean again. A resolve_local_target-based
    # check would see clean_tree=True and silently miss this.
    for i in range(5):
        (repo / f"extra{i}.py").write_text("x = 1\n" * 20, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review-triggered fix that overshot scope")
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""  # tree is clean

    expansion_after_commit = _run_cli(state_file, "check-expansion", "--repo-root", str(repo), "--current-head", "HEAD")
    assert expansion_after_commit.returncode == 0, expansion_after_commit.stderr
    result = json.loads(expansion_after_commit.stdout)
    assert result["triggered"] is True


def test_check_expansion_non_local_mode_requires_current_head(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature commit")
    state_file = tmp_path / "state.json"

    _run_cli(state_file, "target", "--mode", "commit", "--commit", "HEAD", "--repo-root", str(repo))
    _run_cli(
        state_file,
        "freeze",
        "--issue",
        "#5286",
        "--intended-behavior",
        "add feature",
        "--non-goals",
        "no refactors",
        "--owner-boundary",
        "repo root",
    )

    proc = _run_cli(state_file, "check-expansion", "--repo-root", str(repo))
    assert proc.returncode != 0
    assert "--current-head" in proc.stderr


def test_check_expansion_before_freeze_errors(tmp_path):
    repo = _init_repo(tmp_path)
    state_file = tmp_path / "state.json"
    proc = _run_cli(state_file, "check-expansion", "--repo-root", str(repo))
    assert proc.returncode != 0
    assert "freeze" in proc.stderr


def test_freeze_before_target_errors(tmp_path):
    state_file = tmp_path / "state.json"
    proc = _run_cli(
        state_file,
        "freeze",
        "--issue",
        "#1",
        "--intended-behavior",
        "x",
        "--non-goals",
        "y",
        "--owner-boundary",
        "z",
    )
    assert proc.returncode != 0
    assert "target" in proc.stderr


def _freeze_kwargs(issue: str = "#5283") -> tuple[str, ...]:
    return (
        "freeze",
        "--issue",
        issue,
        "--intended-behavior",
        "add feature",
        "--non-goals",
        "no refactors",
        "--owner-boundary",
        "repo root",
    )


def test_target_and_freeze_are_immutable_once_baseline_frozen(tmp_path):
    """Once a baseline is frozen, `target` must reject replacing the target
    and `freeze` must reject a second call — both must fail without mutating
    the original target, baseline, cycle history, or findings. A new review
    must use a new state file instead."""
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    state_file = tmp_path / "state.json"

    target_proc = _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo))
    assert target_proc.returncode == 0, target_proc.stderr

    freeze_proc = _run_cli(state_file, *_freeze_kwargs())
    assert freeze_proc.returncode == 0, freeze_proc.stderr

    cycle_proc = _run_cli(state_file, "record-cycle", "--outstanding-count", "3")
    assert cycle_proc.returncode == 0, cycle_proc.stderr
    raise_proc = _run_cli(state_file, "finding", "raise", "--id", "F1", "--summary", "issue", "--source", "self-review")
    assert raise_proc.returncode == 0, raise_proc.stderr

    state_before = json.loads(state_file.read_text(encoding="utf-8"))

    # Adding more files after freeze, then trying to re-target, must be rejected.
    (repo / "extra.py").write_text("x = 1\n", encoding="utf-8")
    retarget_proc = _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo))
    assert retarget_proc.returncode != 0
    assert "immutable" in retarget_proc.stderr or "already frozen" in retarget_proc.stderr

    refreeze_proc = _run_cli(state_file, *_freeze_kwargs(issue="#9999"))
    assert refreeze_proc.returncode != 0
    assert "already frozen" in refreeze_proc.stderr

    state_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_after == state_before
    assert state_after["target"]["changed_paths"] == ["feature.py"]
    assert state_after["baseline"]["issue_ref"] == "#5283"
    assert state_after["cycle_outstanding_counts"] == [3]
    assert len(state_after["findings"]) == 1


# --- #9739: a committed target's reviewer is chosen from its complete authorship ------------------


@pytest.mark.usefixtures("neon_code_review_on")
def test_resolve_reviewer_excludes_every_branch_author_and_agrees_with_the_recorder(tmp_path, monkeypatch):
    from dataclasses import replace

    from lu_machinery.review import record_cf_verdict as recorder
    from tests.agent_runtime.test_authoring_review_feasibility import (
        GROK,
        OPUS,
        REPOSITORY,
        SOL,
        mini_repo,
    )

    repo = mini_repo(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    repo.commit(OPUS, message="first author")
    repo.commit(SOL, message="latest author")
    state = tmp_path / "state.json"
    target = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )
    assert target.returncode == 0, target.stderr
    common = ("--author-model", CURRENT_SOL, "--repository", REPOSITORY, "--task-root", str(tasks))

    medium = _run_cli(state, "resolve-reviewer", *common, "--risk", "medium")
    payload = json.loads(medium.stdout)

    # Outsider-first: Google is eligible outside Anthropic+OpenAI, so one whole-head seat is selected.
    assert medium.returncode == 0, medium.stdout
    assert payload["selected"] is not None and payload["selected"]["family"] == "google"
    assert not payload["quorum"]
    assert payload["branch_facts"]["existing_families"] == ["anthropic", "openai"]
    # Excluding Google falls back to the Anthropic+OpenAI pair.
    fallback = _run_cli(state, "resolve-reviewer", *common, "--risk", "medium", "--subject-family", "google")
    fallback_payload = json.loads(fallback.stdout)
    assert fallback.returncode == 0, fallback.stdout
    assert fallback_payload["selected"] is None
    assert {seat["family"] for seat in fallback_payload["quorum"]} == {"anthropic", "openai"}
    assert all(seat["scope"]["author_family"] != seat["family"] for seat in fallback_payload["quorum"])
    # The recorder qualifies the outsider on the base facts and the pair when Google is excluded.
    frozen = json.loads(state.read_text())["target"]
    facts = recorder.collect_branch_review_facts(
        repository=REPOSITORY,
        repo_root=repo.root,
        base_tip_sha=frozen["base_sha"],
        head_sha=frozen["head_sha"],
        task_root=tasks,
    )
    recorder._require_qualified_reviewer(
        facts, task={"agent": "agy", "review_risk": "medium"}, model="gemini-4-neon-high", family="google"
    )
    for agent, model, family, extra in (
        ("claude", "claude-opus-5-6", "anthropic", {}),
        ("codex", "gpt-6.3-astra", "openai", {"effort": "medium"}),
    ):
        with pytest.raises(recorder.RecordError, match="same family as author"):
            recorder._require_qualified_reviewer(
                facts, task={"agent": agent, "review_risk": "medium", **extra}, model=model, family=family
            )
    no_google = replace(facts, subject_families=frozenset({"google"}))
    for agent, model, family, extra in (
        ("claude", "claude-opus-5-6", "anthropic", {}),
        ("codex", "gpt-6.3-astra", "openai", {"effort": "medium"}),
    ):
        recorder._require_qualified_reviewer(
            no_google, task={"agent": agent, "review_risk": "medium", **extra}, model=model, family=family
        )

    # Adding an xAI author leaves only the Google seat at critical.
    repo.commit(GROK, message="third author")
    retarget = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )
    assert retarget.returncode == 0, retarget.stderr
    critical = _run_cli(state, "resolve-reviewer", *common, "--risk", "critical")
    assert critical.returncode == 0 and json.loads(critical.stdout)["selected"]["name"] == "gemini-4-neon-high"

    # Adding a Google author leaves no critical reviewer at all.
    repo.commit("agy/gemini-4-neon-high", message="fourth author")
    retarget_google = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )
    assert retarget_google.returncode == 0, retarget_google.stderr
    exhausted = _run_cli(state, "resolve-reviewer", *common, "--risk", "critical")
    assert exhausted.returncode == 1 and json.loads(exhausted.stdout)["selected"] is None


def test_resolve_reviewer_fails_closed_on_an_unattributed_commit(tmp_path, monkeypatch):
    from tests.agent_runtime.test_authoring_review_feasibility import (
        REPOSITORY,
        mini_repo,
    )

    repo = mini_repo(tmp_path, monkeypatch)
    repo.commit(None, message="no trailer")
    state = tmp_path / "state.json"
    _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )

    result = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model",
        CURRENT_SOL,
        "--repository",
        REPOSITORY,
        "--task-root",
        str(tmp_path),
    )

    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["selected"] is None
    assert "branch review facts unavailable" in payload["fail_closed_reason"]
    assert "missing explicit X-Agent" in payload["fail_closed_reason"]


def test_resolve_reviewer_refuses_a_branch_with_an_unknown_author_family(tmp_path, monkeypatch):
    """A known coauthor must not let a reviewer be selected for a commit with missing provenance."""
    from tests.agent_runtime.test_authoring_review_feasibility import OPUS, REPOSITORY, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    known = repo.commit(OPUS, message="known author")
    unknown = repo.commit("codex/missing-author-task", message="unknown author")
    tasks = tmp_path / "empty tasks"
    tasks.mkdir()
    state = tmp_path / "state.json"
    target = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )
    assert target.returncode == 0, target.stderr

    args = (
        "--author-model",
        OPUS.split("/", 1)[1],
        "--repository",
        REPOSITORY,
        "--task-root",
        str(tasks),
        "--risk",
        "high",
    )
    for mode in ("cross_family", "red_team"):
        result = _run_cli(state, "resolve-reviewer", *args, "--review-mode", mode)
        assert result.returncode == 1, result.stdout
        receipt = json.loads(result.stdout)
        assert receipt["selected"] is None
        assert receipt["quorum"] == []
        assert receipt["reason_code"] == "AUTHOR_UNRESOLVED"
        assert receipt["branch_facts"]["author_families"] == ["anthropic", "unknown"]
        assert unknown in receipt["fail_closed_reason"]
        assert known not in receipt["fail_closed_reason"]
        assert str(tasks) in receipt["fail_closed_reason"]
        assert json.loads(state.read_text(encoding="utf-8"))["resolved_reviewer"] == receipt


def test_resolve_reviewer_uses_the_configured_store_for_known_authors(tmp_path, monkeypatch):
    """Using the reviewed checkout as the task store loses known author provenance in another repo."""
    from tests.agent_runtime.test_authoring_review_feasibility import OPUS, REPOSITORY, mini_repo, task_record

    repo = mini_repo(tmp_path, monkeypatch)
    agent, model = OPUS.split("/", 1)
    tasks = tmp_path / "dispatch" / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    task_record(tasks, "known-author-task", archived=True, agent=agent, model=model)
    head = repo.commit(f"{agent}/known-author-task", message="known author")
    state = tmp_path / "state.json"
    target = _run_cli(state, "target", "--mode", "commit", "--commit", head, "--repo-root", str(repo.root))
    assert target.returncode == 0, target.stderr

    args = ("resolve-reviewer", "--author-model", model, "--repository", REPOSITORY, "--risk", "high")
    explicit = _run_cli(state, *args, "--task-root", str(tasks))
    assert explicit.returncode == 0, explicit.stdout
    expected = json.loads(explicit.stdout)
    assert expected["branch_facts"]["author_families"] == ["anthropic"]
    assert expected["selected"]["concrete_model"] == "gemini-4-neon"

    configured = _run_cli(state, *args)
    assert configured.returncode == 0, configured.stdout
    assert json.loads(configured.stdout) == expected


def test_behavior_proof_reads_author_records_from_the_shared_task_store(tmp_path, monkeypatch):
    """Defect class: a linked worktree's own task record replaces the shared store.

    Run from a linked worktree whose checkout-derived ``batch_state/tasks`` holds
    a different author record, the proof attributes that local record instead of
    the dispatcher's configured task store. The worktree directory's own copy is
    a second local store of the same class.
    """
    from lu_machinery.review.closeout_cli import _proof_author_attributions
    from tests.agent_runtime.test_authoring_review_feasibility import mini_repo, task_record

    repo = mini_repo(tmp_path, monkeypatch)
    head = repo.commit("claude/proof-author-task", message="proof author")
    worktree = tmp_path / "linked-worktree"
    repo.git("worktree", "add", "--detach", "-q", str(worktree), head)
    shared = tmp_path / "dispatch" / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(shared))
    task_record(shared, "proof-author-task", agent="claude", model="claude-opus-5-6")
    # The checkout git-common-dir resolves to, and the worktree directory itself.
    task_record(repo.root / "batch_state" / "tasks", "proof-author-task", agent="claude", model="claude-sonnet-5-5")
    task_record(worktree / "batch_state" / "tasks", "proof-author-task", agent="claude", model="claude-haiku-5-5")

    attributions = _proof_author_attributions(worktree, {"head_sha": head})

    assert attributions == [{"harness": "claude", "model": "claude-opus-5-6"}]


def _point_origin_head(repo) -> None:
    repo.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")


@pytest.mark.parametrize(
    "base_name",
    ["origin/main", "remotes/origin/main", "refs/remotes/origin/main"],
)
@pytest.mark.usefixtures("neon_code_review_on")
def test_resolve_reviewer_attributes_only_the_branch_after_main_is_merged(tmp_path, monkeypatch, base_name):
    """A stale frozen base plus a later main merge must not inherit main's authors (#10009)."""
    from tests.agent_runtime.test_authoring_review_feasibility import (
        OPUS,
        REPOSITORY,
        SOL,
        mini_repo,
    )

    repo = mini_repo(tmp_path, monkeypatch)
    _point_origin_head(repo)
    tasks = tmp_path / "tasks"
    repo.commit(OPUS, message="branch author")
    state = tmp_path / "state.json"
    target = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        base_name,
        "--repo-root",
        str(repo.root),
    )
    assert target.returncode == 0, target.stderr
    frozen_base = json.loads(state.read_text(encoding="utf-8"))["target"]["base_sha"]

    repo.git("checkout", "-q", "trunk")
    squash = repo.commit(f"{OPUS}\nX-Agent: {SOL}", path="src/app.py", message="main squash")
    repo.publish("trunk", to="main")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-ff", "origin/main", "-m", "sync base")
    head = repo.sha("HEAD")
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["target"]["base_sha"] == frozen_base
    saved["target"]["head_sha"] = head
    state.write_text(json.dumps(saved), encoding="utf-8")

    result = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model",
        CURRENT_SOL,
        "--repository",
        REPOSITORY,
        "--task-root",
        str(tasks),
        "--risk",
        "medium",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["branch_facts"]["existing_families"] == ["anthropic"]
    assert payload["branch_facts"]["commits"] == 2
    assert payload["selected"]["name"] == "gemini-4-neon-high"
    trace = {entry["name"]: entry["reason"] for entry in payload["trace"]}
    assert "same family as author (anthropic)" in trace["claude-opus-5-6"]
    assert squash != head


def test_resolve_reviewer_refuses_an_empty_review_range(tmp_path, monkeypatch):
    """A branch whose frozen base and head are the same commit has nothing of its own to review."""
    from tests.agent_runtime.test_authoring_review_feasibility import (
        REPOSITORY,
        mini_repo,
    )

    repo = mini_repo(tmp_path, monkeypatch)
    _point_origin_head(repo)
    state = tmp_path / "state.json"
    target = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )
    assert target.returncode == 0, target.stderr
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["target"]["base_sha"] == saved["target"]["head_sha"]

    result = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model",
        CURRENT_SOL,
        "--repository",
        REPOSITORY,
        "--task-root",
        str(tmp_path),
        "--risk",
        "medium",
    )
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["selected"] is None
    assert "branch review facts unavailable" in payload["fail_closed_reason"]
    assert "empty review range" in payload["fail_closed_reason"]
    assert "no commits of its own" in payload["fail_closed_reason"]


def test_resolve_reviewer_still_refuses_a_branch_whose_only_commits_came_from_main(tmp_path, monkeypatch):
    from tests.agent_runtime.test_authoring_review_feasibility import (
        OPUS,
        REPOSITORY,
        SOL,
        mini_repo,
    )

    repo = mini_repo(tmp_path, monkeypatch)
    _point_origin_head(repo)
    state = tmp_path / "state.json"
    target = _run_cli(
        state,
        "target",
        "--mode",
        "branch",
        "--branch",
        "feature",
        "--base",
        "origin/main",
        "--repo-root",
        str(repo.root),
    )
    assert target.returncode == 0, target.stderr

    repo.git("checkout", "-q", "trunk")
    squash = repo.commit(f"{OPUS}\nX-Agent: {SOL}", path="src/app.py", message="main squash")
    repo.publish("trunk", to="main")
    saved = json.loads(state.read_text(encoding="utf-8"))
    saved["target"]["head_sha"] = squash
    state.write_text(json.dumps(saved), encoding="utf-8")

    result = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model",
        CURRENT_SOL,
        "--repository",
        REPOSITORY,
        "--task-root",
        str(tmp_path),
    )
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["selected"] is None
    assert "branch review facts unavailable" in payload["fail_closed_reason"]
    assert "missing explicit X-Agent" in payload["fail_closed_reason"]


@pytest.mark.parametrize("base_name,excluded", [("main", True), ("release", False)])
@pytest.mark.usefixtures("neon_code_review_on")
def test_pr_mode_target_keeps_the_base_name_for_authorship_exclusion(tmp_path, monkeypatch, base_name, excluded):
    """A frozen PR target must exclude default-branch authors, and only those."""
    from lu_machinery.review import target_resolution as resolution
    from tests.agent_runtime.test_authoring_review_feasibility import (
        OPUS,
        REPOSITORY,
        SOL,
        mini_repo,
    )

    repo = mini_repo(tmp_path, monkeypatch)
    _point_origin_head(repo)
    tasks = tmp_path / "tasks"
    repo.commit(OPUS, message="branch author")
    repo.publish()
    payload = {
        "number": 10028,
        "state": "OPEN",
        "baseRefName": base_name,
        "baseRefOid": repo.sha("origin/main"),
        "headRefName": "feature",
        "headRefOid": repo.sha("feature"),
        "isCrossRepository": False,
    }

    def fake_run_gh(args, cwd, timeout=30.0):
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(resolution, "_run_gh", fake_run_gh)
    state = tmp_path / "state.json"
    target = _run_cli(state, "target", "--mode", "pr", "--pr", "10028", "--repo-root", str(repo.root))
    assert target.returncode == 0, target.stderr
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["target_args"]["base"] == base_name
    assert saved["target"]["base_ref_name"] == base_name
    frozen_base = saved["target"]["base_sha"]

    repo.git("checkout", "-q", "trunk")
    repo.commit(f"{OPUS}\nX-Agent: {SOL}", path="src/app.py", message="main squash")
    repo.publish("trunk", to="main")
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-ff", "origin/main", "-m", "sync base")
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["target"]["base_sha"] == frozen_base
    assert saved["target_args"]["base"] == base_name
    saved["target"]["head_sha"] = repo.sha("HEAD")
    state.write_text(json.dumps(saved), encoding="utf-8")

    result = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model",
        CURRENT_SOL,
        "--repository",
        REPOSITORY,
        "--task-root",
        str(tasks),
        "--risk",
        "medium",
    )
    body = json.loads(result.stdout)
    if excluded:
        assert result.returncode == 0, result.stdout + result.stderr
        assert body["selected"]["name"] == "gemini-4-neon-high"
        assert body["branch_facts"]["existing_families"] == ["anthropic"]
    else:
        # Not the default branch: the main squash stays in the PR's range and is
        # attributed by its own trailers; the clean sync merge adds no author.
        assert body["branch_facts"]["existing_families"] == ["anthropic", "openai"]
        assert result.returncode == 0, result.stdout + result.stderr
        assert body["selected"]["family"] in {"google", "xai"} and not body["quorum"]


# Re-pinned for the added b-sub trace/advisory row; every other receipt field is unchanged.
# Re-pinned again for the package rename (machinery d0de39f): the only receipt change is the
# dispatch invocation path, `scripts/dispatch.py` -> `lu_machinery/dispatch.py` (and the owned path).
# Re-pinned again for the module invocation: `lu_machinery/dispatch.py` -> `-m lu_machinery.dispatch`.
# Restoring the path spelling in the stdout reproduces the previous digests.
# Re-pinned for GROK-CANCEL-1110: each receipt only drops its retired grok-4.7-cursor-fallback
# trace row; every other field is unchanged.
# Muse retirement re-pins the low/medium receipts after its candidate leaves the trace.
# Sol 6.2 (2026-11-17) re-pins all three: the only change is gpt-6.1-sol -> gpt-6.2-sol;
# restoring that spelling in the stdout reproduces the previous digests.
# The Neon seat replaces the Flash trace row for low and medium risk.
# NEON-SOLTIER-1120 (2026-11-20) adds Neon as an eligible critical trace row on security paths; Opus stays selected.
# REVIEW-ROTATION-GROK-1127 added the four-peer rotation below critical. The
# 2026-11-28 extension adds the pinned Cursor trace row to the security-path receipt.
# #1667 re-pins only the invocation strings for the four Claude/AGY routes and Cursor.
# #2133 re-pins all three: the only change is the xAI trace row, now grok-4.7-native on the native grok route,
# excluded while the catalog's formal-review switch for it is off.
# #2315 re-pins all three: the only change is that trace row, now eligible with the switch on (C-10094);
# the selected seat is unchanged.
# #2643 re-pins low and medium: each receipt only drops the two retired Sonnet 5.5 trace rows (native and AGY);
# the selected seat and every other field are unchanged.
# #3160 re-pins all three: the native Claude row names Opus 5.6 and the AGY Claude row is gone.
# #4322 part 1 re-pins all three: adds openai_astra_reviewer_b and openai_astra_reviewer trace rows.
# #4322 part 2 re-pins all three: removes Sol review candidates, adds xai-grok5-native, and puts Gemini 4 Neon first for non-Google authors.
@pytest.mark.parametrize(
    "author,risk,path,digest",
    [
        (CURRENT_SOL, "medium", "ordinary.py", "b966be083b36556e9dc64a1e3c82a6a18a8bd5d3fc7ada3136f33de88e6218c7"),
        ("claude-opus-5-5", "low", "ordinary.py", "39a87e77feaeeebc6e72e3c69a8a7cd9246dc456386e1a11f762ec5a6d6d44e5"),
        (
            CURRENT_SOL,
            "low",
            "lu_machinery/agent_runtime/target_admission.py",
            "d1361deb215ab7f4f11768fe05deba25ce2e61770fbcff6b583e6cb5d13201b7",
        ),
    ],
)
@pytest.mark.parametrize("mode", [(), ("--review-mode", "cross_family")])
@pytest.mark.usefixtures("grok_review_on", "neon_code_review_on")
def test_default_resolver_output_matches_retirement_golden(tmp_path, author, risk, path, digest, mode):
    import hashlib

    from lu_machinery.review.model_catalog import load_model_catalog

    result = _run_cli(
        tmp_path / "state.json",
        "resolve-reviewer",
        "--author-model",
        author,
        "--risk",
        risk,
        "--owned-path",
        path,
        *mode,
    )
    assert result.returncode == 0, result.stderr
    # The digests hold the review date of their first pin, so a new catalog review alone never changes them.
    stdout = result.stdout.replace(load_model_catalog()["reviewed_on"], "2026-11-23")
    assert hashlib.sha256(stdout.encode()).hexdigest() == digest


@pytest.mark.parametrize("outside_available", [True, False])
def test_resolver_cli_threads_red_team_and_labels_limitation(tmp_path, outside_available):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps(
            {
                "claude": "healthy" if outside_available else "unhealthy",
                "grok": "unhealthy",
                "cursor": "unhealthy",
                "agy": "unhealthy",
                "agy:gemini:b": "unhealthy",
            }
        )
    )
    result = _run_cli(
        tmp_path / "state.json",
        "resolve-reviewer",
        "--author-model",
        "gpt-6-luna",
        "--risk",
        "critical",
        "--owned-path",
        "ordinary.py",
        "--review-mode",
        "red_team",
        "--routing-snapshot-file",
        str(snapshot),
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["selected"]["family"] == ("anthropic" if outside_available else "openai")
    assert payload["review_mode"] == "red_team"
    assert "does not attest cross-family review" in payload["limitation"]


def test_freeze_refuses_profile_outside_code_infra_and_ukrainian(tmp_path):
    """A profile other than code, infra, or ukrainian is not a proof carrier."""
    repo = _init_repo(tmp_path)
    state_file = tmp_path / "state.json"
    assert _run_cli(state_file, "target", "--mode", "local", "--repo-root", str(repo)).returncode == 0
    refused = _run_cli(
        state_file,
        "freeze",
        "--review-profile",
        "content",
        *_freeze_kwargs()[1:],
    )
    assert refused.returncode != 0
    assert "unsupported local-code-review profile" in refused.stderr


def test_load_pull_request_comments_reads_identity_and_flattens_pages(tmp_path, monkeypatch):
    """The live fetch fails closed on identity and comments, and flattens paged comments."""
    from types import SimpleNamespace

    from lu_machinery.publish import github
    from lu_machinery.review.closeout_cli import (
        CloseoutStateError,
        load_pull_request_comments,
    )

    seen: list[str] = []

    def install(responses: dict[str, tuple[int, str]]) -> None:
        seen.clear()

        def fake_run(request, **kwargs):
            seen.append(request.verb)
            assert kwargs["cwd"] == tmp_path
            if request.verb == "read-comments":
                assert request.fields == {"repo": "org/repo", "number": 77, "paginate": True, "slurp": True}
            code, stdout = responses[request.verb]
            return SimpleNamespace(returncode=code, stdout=stdout)

        monkeypatch.setattr(github, "request_run", fake_run)

    install({"read-identity": (1, "")})
    with pytest.raises(CloseoutStateError, match="ukrainian_behavior_proof_comments_unavailable"):
        load_pull_request_comments(tmp_path, "org/repo", 77)
    assert seen == ["read-identity"]

    install({"read-identity": (0, json.dumps({"login": "  "}))})
    with pytest.raises(CloseoutStateError, match="ukrainian_behavior_proof_identity_unavailable"):
        load_pull_request_comments(tmp_path, "org/repo", 77)
    assert seen == ["read-identity"]

    install({
        "read-identity": (0, json.dumps({"login": "fleet"})),
        "read-comments": (1, ""),
    })
    with pytest.raises(CloseoutStateError, match="ukrainian_behavior_proof_comments_unavailable"):
        load_pull_request_comments(tmp_path, "org/repo", 77)
    assert seen == ["read-identity", "read-comments"]

    install({
        "read-identity": (0, json.dumps({"login": " fleet "})),
        "read-comments": (0, json.dumps([[{"html_url": "https://example.test/1"}], [{"html_url": "https://example.test/2"}]])),
    })
    rows, login = load_pull_request_comments(tmp_path, "org/repo", 77)
    assert login == "fleet"
    assert [row["html_url"] for row in rows] == ["https://example.test/1", "https://example.test/2"]
    assert seen == ["read-identity", "read-comments"]


_BASE_CHECKLIST = (
    "version: 1\nitems:\n"
    "  - id: base-item\n    area: rules-skills-policy\n    check: Does the base question get asked?\n"
    "    incident: base\n"
    "    triggers:\n      - paths: [app.py]\n"
)


def _commit_judge_inputs(repo: Path) -> Path:
    """Commit a one-item checklist and its ownership map to ``repo``; return the checklist path."""
    checklist = repo / "lu_machinery" / "config" / "reliability_checklist.yaml"
    checklist.parent.mkdir(parents=True)
    checklist.write_text(_BASE_CHECKLIST, encoding="utf-8")
    (checklist.parent / "code_owners.yaml").write_text(
        "version: 1\nmain_owner: cto\nareas:\n"
        "  - area: rules-skills-policy\n    owner: policy-owner\n    paths: [lu_machinery/config/**]\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "checklist")
    return checklist


def test_checklist_edit_is_judged_with_the_merge_base_copy(tmp_path):
    """Defect class: a PR edits the reliability checklist that selects its own review items.

    The head drops the base's item and adds its own; the brief must still carry the base item,
    name the merge-base as the checklist source, and add the judge-change item.
    """
    repo = _init_repo(tmp_path)
    checklist = _commit_judge_inputs(repo)
    base_text = _BASE_CHECKLIST
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    checklist.write_text(base_text.replace("base-item", "head-item").replace("app.py", "other.py"), encoding="utf-8")
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "edit the checklist and app.py")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    state_file = tmp_path / "state.json"

    result = _run_cli(state_file, "checklist", "--base", "trunk", "--head", head, "--repo-root", str(repo))

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["merge_base"] == base
    assert report["checklist_source"]["kind"] == "merge-base"
    assert report["checklist_source"]["commit"] == base
    assert report["judge_files_changed"] == ["lu_machinery/config/reliability_checklist.yaml"]
    assert [item["id"] for item in report["matched"]] == ["judge-change", "base-item"]
    assert "head-item" not in report["brief_section"]
    assert "**base-item**" in report["brief_section"]
    assert report["code_owners"]["source"]["kind"] == "merge-base"
    assert report["code_owners"]["unmapped"] == ["app.py"]
    assert not state_file.exists()


def test_review_tool_runs_git_where_opsec_shim_can_list_commands(tmp_path, monkeypatch):
    """Defect class: the review tool runs Git with an environment under which the OPSEC shim cannot list Git's commands."""
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.review import target_resolution

    repo = _init_repo(tmp_path)
    _commit_judge_inputs(repo)
    _git(repo, "remote", "add", "origin", "https://github.com/example/checklist.git")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    catalog = {"checklist-fixture": FleetRepo("checklist-fixture", "example/checklist", "checklist", "public-labs")}
    monkeypatch.setattr(target_resolution, "load_fleet_repos", lambda: catalog)
    shim_dir = Path(__file__).resolve().parents[2] / "lu_machinery" / "agent_runtime" / "shims"
    monkeypatch.setenv("PATH", str(shim_dir), prepend=os.pathsep)

    result = _run_cli(
        tmp_path / "state.json", "checklist", "--base", "trunk", "--head", head,
        "--repo-root", str(repo), "--repo", "checklist-fixture",
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["head"] == head
    assert report["checklist_source"]["commit"] == head
    assert report["checklist_items"] == 1


def test_checklist_sees_a_gitlink_the_head_gitmodules_ignores(tmp_path):
    """Defect class: the change under review hides one of its changed paths from the checklist.

    The head moves a gitlink at a judge path and adds a `.gitmodules` entry with `ignore = all`,
    and the checkout sets `diff.submodule = diff`; the gitlink must still count as a judge change.
    """
    repo = _init_repo(tmp_path)
    _commit_judge_inputs(repo)
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},lu_machinery/review_sub")
    _git(repo, "commit", "-q", "-m", "gitlink")
    _git(repo, "checkout", "-q", "-b", "feature")
    _git(repo, "update-index", "--cacheinfo", f"160000,{'2' * 40},lu_machinery/review_sub")
    (repo / ".gitmodules").write_text(
        '[submodule "sub"]\n\tpath = lu_machinery/review_sub\n'
        "\turl = https://example.invalid/sub.git\n\tignore = all\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".gitmodules")
    _git(repo, "commit", "-q", "-m", "move the gitlink and ignore it")
    _git(repo, "config", "diff.submodule", "diff")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    result = _run_cli(tmp_path / "state.json", "checklist", "--base", "trunk", "--head", head, "--repo-root", str(repo))

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["judge_files_changed"] == ["lu_machinery/review_sub"]
    assert report["matched"][0]["id"] == "judge-change"


def test_checklist_refuses_the_checkout_copy_from_a_subdirectory(tmp_path, monkeypatch):
    """Defect class: a judge input read from the checkout under review is reported as the installed package.

    The merge-base lacks the judge files and the only package copy is the checkout's own; naming a
    subdirectory as --repo-root must not hide that the copy is inside the checkout.
    """
    from lu_machinery.common import repo_root as repo_root_module

    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("note\n", encoding="utf-8")
    (repo / "lu_machinery" / "schemas").mkdir(parents=True)
    (repo / "lu_machinery" / "schemas" / "code-review-findings.v1.schema.json").write_text("{}\n", encoding="utf-8")
    _commit_judge_inputs(repo)
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(repo_root_module, "machinery_path", lambda relative: repo / "lu_machinery" / relative)

    result = _run_cli(
        tmp_path / "state.json", "checklist", "--base", "trunk", "--head", head, "--repo-root", str(repo / "docs")
    )

    assert result.returncode == 1
    assert "the only other copy is in the checkout under review" in result.stdout + result.stderr


def test_checklist_admits_the_installed_release_in_an_untracked_venv(tmp_path, monkeypatch):
    """Defect class: the checkout guard refuses the installed release because it sits inside the work tree.

    A primary checkout can hold its virtual environment (`<top>/.venv`, untracked); the release
    installed there is not checkout source, so the epilog's `.venv/bin/python -P ...` run works.
    """
    from lu_machinery.review import closeout_cli

    repo = _init_repo(tmp_path)
    _commit_judge_inputs(repo)
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "edit app.py")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    installed = repo / ".venv" / "lib" / "python3.12" / "site-packages" / "lu_machinery" / "review"
    installed.mkdir(parents=True)
    (installed / "closeout_cli.py").write_text("# installed release\n", encoding="utf-8")
    monkeypatch.setattr(closeout_cli, "__file__", str(installed / "closeout_cli.py"))

    result = _run_cli(tmp_path / "state.json", "checklist", "--base", "trunk", "--head", head, "--repo-root", str(repo))

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["checklist_source"]["kind"] == "merge-base"


def _run_from_copy(monkeypatch, running: Path) -> None:
    """Point the running module at ``running``, a copy of this source."""
    from lu_machinery.review import closeout_cli

    running.parent.mkdir(parents=True, exist_ok=True)
    running.write_bytes(Path(closeout_cli.__file__).read_bytes())
    monkeypatch.setattr(closeout_cli, "__file__", str(running))


def _feature_repo(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path)
    _commit_judge_inputs(repo)
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    return repo


def _checklist_at_commit(tmp_path: Path, repo: Path, message: str) -> subprocess.CompletedProcess[str]:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return _run_cli(tmp_path / "state.json", "checklist", "--base", "trunk", "--head", head, "--repo-root", str(repo))


def test_checklist_refuses_a_running_copy_whose_index_entry_is_staged_for_deletion(tmp_path, monkeypatch):
    """Defect class: tracked source is decided by the index alone, so `git rm --cached` hides the change itself.

    The reviewed head commits the running copy and the work tree's index then drops it; the head's
    tree still names it, so it is checkout source.
    """
    repo = _feature_repo(tmp_path)
    _run_from_copy(monkeypatch, repo / "lu_machinery" / "review" / "closeout_cli.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit app.py and the cli")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "rm", "-q", "--cached", "lu_machinery/review/closeout_cli.py")

    result = _run_cli(tmp_path / "state.json", "checklist", "--base", "trunk", "--head", head, "--repo-root", str(repo))

    assert result.returncode == 1
    assert "running from the checkout under review" in result.stdout + result.stderr


def test_checklist_refuses_a_tracked_file_reached_by_another_name(tmp_path, monkeypatch):
    """Defect class: checkout source is matched by path name, so another name for the same file passes.

    A case alias on a case-insensitive filesystem is one such name; a hard link outside the work
    tree is the same defect on any filesystem: the file is tracked, whatever name runs it.
    """
    repo = _feature_repo(tmp_path)
    tracked = repo / "lu_machinery" / "review" / "closeout_cli.py"
    _run_from_copy(monkeypatch, tracked)
    alias = tmp_path / "elsewhere" / "closeout_cli.py"
    alias.parent.mkdir()
    alias.hardlink_to(tracked)
    from lu_machinery.review import closeout_cli

    monkeypatch.setattr(closeout_cli, "__file__", str(alias))

    result = _checklist_at_commit(tmp_path, repo, "edit app.py and the cli")

    assert result.returncode == 1
    assert "running from the checkout under review" in result.stdout + result.stderr


def test_checklist_refuses_a_running_copy_inside_a_submodule_of_the_checkout(tmp_path, monkeypatch):
    """Defect class: the checkout's index lists a submodule only as its gitlink, so files under it pass as untracked.

    The running copy is tracked by a submodule nested in the work tree, not by the checkout's own
    index or head tree; it is still the checkout under review.
    """
    source = tmp_path / "sub-source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "trunk")
    identity = ("-c", "user.email=test@example.com", "-c", "user.name=Test")
    _git(source, *identity, "commit", "-q", "--allow-empty", "-m", "sub")
    repo = _feature_repo(tmp_path)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "vendor/sub")
    sub = repo / "vendor" / "sub"
    _run_from_copy(monkeypatch, sub / "lu_machinery" / "review" / "closeout_cli.py")
    _git(sub, "add", "-A")
    _git(sub, *identity, "commit", "-q", "-m", "cli")

    result = _checklist_at_commit(tmp_path, repo, "edit app.py and add the submodule")

    assert result.returncode == 1
    assert "running from the checkout under review" in result.stdout + result.stderr


def test_closeout_cli_refuses_direct_task_store_writes_and_reads_existing_legacy_file(tmp_path, monkeypatch):
    """Defect class: non-record closeout state or behavior-proof receipt written directly into the flat task store.

    Refuses direct task-store paths, archive paths, traversal and symlink aliases before creating any file,
    permits ``<task>.artifacts/``, and keeps read-only subcommands able to read pre-existing files.
    """
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    store = tmp_path / "task-store"
    (store / "archive").mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(store))

    link_dir = tmp_path / "tasks-link"
    link_dir.symlink_to(store)
    outside_link = tmp_path / "alias.review-state.json"
    outside_link.symlink_to(store / "via-symlink.review-state.json")

    blocked_paths = (
        store / "t1.review-state.json",
        store / "archive" / "t1.review-state.json",
        store / "t1.artifacts" / ".." / "t1.review-state.json",
        link_dir / "t1.review-state.json",
        outside_link,
    )
    for blocked in blocked_paths:
        proc = _run_cli(blocked, "target", "--mode", "local", "--repo-root", str(repo))
        assert proc.returncode == 1, f"expected refusal for {blocked}"
        assert "task_store_direct_write_refused" in proc.stderr
        assert not (store / "t1.review-state.json").exists()
        assert not (store / "archive" / "t1.review-state.json").exists()
        assert not (store / "via-symlink.review-state.json").exists()

    # Writing under <task>.artifacts/ succeeds.
    artifacts_state = store / "t1.artifacts" / "review-state.json"
    ok_target = _run_cli(artifacts_state, "target", "--mode", "local", "--repo-root", str(repo))
    assert ok_target.returncode == 0, ok_target.stderr
    assert artifacts_state.is_file()

    ok_freeze = _run_cli(
        artifacts_state,
        "freeze",
        "--issue",
        "#1441",
        "--intended-behavior",
        "keep non-record JSON under task artifacts",
        "--non-goals",
        "no moving live files",
        "--owner-boundary",
        "lu_machinery",
        "--review-profile",
        "infra",
        "--risk",
        "high",
    )
    assert ok_freeze.returncode == 0, ok_freeze.stderr

    # A pre-existing legacy file directly in the task store remains readable by read-only subcommands,
    # while behavior-proof receipt refuses to write a sibling receipt directly in the task store.
    legacy = store / "legacy.review-state.json"
    legacy.write_text(artifacts_state.read_text(encoding="utf-8"), encoding="utf-8")
    read_proc = _run_cli(legacy, "check-expansion", "--repo-root", str(repo))
    assert read_proc.returncode == 0, read_proc.stderr
    assert json.loads(read_proc.stdout)["triggered"] is False

    receipt_proc = _run_cli(legacy, "behavior-proof", "receipt")
    assert receipt_proc.returncode == 1
    assert "task_store_direct_write_refused" in receipt_proc.stderr
    assert not (store / "legacy.review-state.ukrainian-behavior-proof-receipt.json").exists()

    # R1 F1/F2 regressions: traversing through an existing regular file and passing a
    # filename-less directory path both end in typed refusals instead of tracebacks; the
    # filename-less spelling is refused as given, before Path drops its trailing component.
    regular_file = tmp_path / "existing-file"
    regular_file.write_text("not a directory\n", encoding="utf-8")
    file_parent_proc = _run_cli(regular_file / "state.json", "target", "--mode", "local", "--repo-root", str(repo))
    assert file_parent_proc.returncode == 1
    assert "task_store_direct_write_refused" in file_parent_proc.stderr

    dot_receipt_proc = _run_cli(Path("."), "behavior-proof", "receipt")
    assert dot_receipt_proc.returncode == 2
    assert "not a writable file path" in dot_receipt_proc.stderr

    # Closed-list rows outside the task store: a dangling symlink, a directory at the target, a
    # `missing/..` spelling and a spelling over the kernel's path limit each end in a typed refusal
    # with nothing created (the last is passed as a string so Path cannot collapse its separators).
    outside = tmp_path / "outside"
    outside.mkdir()
    dangling = outside / "dangling.json"
    dangling.symlink_to(outside / "dangling-target.json")
    dir_target = outside / "dir-target.json"
    dir_target.mkdir()
    for refused, returncode, reason in (
        (dangling, 1, "state_unwritable"),
        (dir_target, 1, "state_unreadable"),
        (outside / "missing" / ".." / "state.json", 1, "state_unwritable"),
        (f"{outside}{'/' * 5000}state.json", 2, "path limit"),
    ):
        refused_proc = _run_cli(refused, "target", "--mode", "local", "--repo-root", str(repo))
        assert refused_proc.returncode == returncode, f"expected exit {returncode} for {str(refused)[:80]}"
        assert reason in refused_proc.stderr
    assert sorted(path.name for path in outside.iterdir()) == ["dangling.json", "dir-target.json"]
    assert list(dir_target.iterdir()) == []


def test_closeout_cli_and_resolver_defer_heavy_imports_until_needed() -> None:
    """Defect class: eager top-level imports in closeout_cli or reviewer_resolver pull in
    record_cf_verdict, acpx, jsonschema, fleet_comms, or model_stats_rows at CLI startup."""
    project_root = str(Path(__file__).resolve().parents[2])
    cli_probe = (
        "import json, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "import lu_machinery.review.closeout_cli as cli; "
        "help_text = cli._build_parser().format_help(); "
        "assert 'resolve-reviewer' in help_text; "
        "eager = [m for m in ("
        "'lu_machinery.review.record_cf_verdict', "
        "'lu_machinery.review.reviewer_resolver', "
        "'lu_machinery.agent_runtime.adapters.acpx', "
        "'lu_machinery.api.model_stats_rows', "
        "'lu_machinery.fleet_comms', "
        "'jsonschema'"
        ") if m in sys.modules]; "
        "print(json.dumps(eager))"
    )
    cli_proc = subprocess.run(
        [str(project_python()), "-I", "-c", cli_probe, project_root],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert cli_proc.returncode == 0, cli_proc.stderr
    assert json.loads(cli_proc.stdout) == []

    resolver_probe = (
        "import json, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "import lu_machinery.review.reviewer_resolver as rr; "
        "import lu_machinery.review.model_catalog as mc; "
        "eager = [m for m in ("
        "'lu_machinery.agent_runtime.adapters.acpx', "
        "'lu_machinery.api.model_stats_rows', "
        "'jsonschema'"
        ") if m in sys.modules]; "
        "catalog_parsed_at_import = bool(mc._CATALOG_CACHE); "
        "lazy_ok = ("
        "rr.REVIEW_CANDIDATES['openai_astra_reviewer'].name == 'openai_astra_reviewer' "
        "and len(rr.DEFAULT_CODE_LADDER) > 0 "
        "and len(rr.CRITICAL_CODE_LADDER) > 0 "
        "and isinstance(rr.FORMAL_CURSOR_REVIEW_MODELS, frozenset)"
        "); "
        "print(json.dumps({'eager': eager, 'catalog_parsed_at_import': catalog_parsed_at_import, 'lazy_ok': lazy_ok}))"
    )
    res_proc = subprocess.run(
        [str(project_python()), "-I", "-c", resolver_probe, project_root],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res_proc.returncode == 0, res_proc.stderr
    payload = json.loads(res_proc.stdout)
    assert payload == {"eager": [], "catalog_parsed_at_import": False, "lazy_ok": True}

    from lu_machinery.review import closeout_cli, model_catalog

    assert tuple(sorted(model_catalog.VALID_RISKS)) == closeout_cli._CLI_RISKS


def test_resolve_reviewer_excludes_safety_refused_family_across_new_head(tmp_path, monkeypatch):
    """Defect class (#3170 AC-02): closeout_cli resolve-reviewer re-selects a family whose safety filter already
    refused the PR (including after a new head is pushed), or fails to refuse in one line when no alternate is free."""
    from lu_machinery.review import reviewer_resolver

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "remote", "add", "origin", "https://github.com/agentic-machinery/machinery.git")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-b", "claude/debt28-guard-reads")
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "head 1\n\nX-Agent: claude/debt28-guard-reads")
    head1 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "head 2\n\nX-Agent: claude/debt28-guard-reads")

    task_root = tmp_path / "tasks"
    task_root.mkdir()
    # Author task record for commit attribution.
    (task_root / "debt28-guard-reads.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "debt28-guard-reads",
            "agent": "claude",
            "model": "claude-opus-5-6",
            "mode": "workspace-write",
            "status": "done",
            "repository": "agentic-machinery/machinery",
        }),
        encoding="utf-8",
    )
    # Prior OpenAI safety-filter refusal on head1 for this PR/branch.
    (task_root / "debt28-guard-reads-r1b.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "debt28-guard-reads-r1b",
            "repository": "agentic-machinery/machinery",
            "pr": 3985,
            "review_branch": "claude/debt28-guard-reads",
            "worktree_base_sha": head1,
            "pinned_head": head1,
            "run_nonce": "a" * 32,
            "mode": "read-only",
            "agent": "codex",
            "model": CURRENT_SOL,
            "require_review_verdict": True,
            "review_profile": "infra",
            "started_at": "2026-12-28T22:00:00+00:00",
            "finished_at": "2026-12-28T22:01:00+00:00",
            "status": "failed",
            "returncode": 1,
            "result_sha256": None,
            "error": "codex: provider_policy_refusal (cyber_policy)",
            "provider_safety_refusal": {"cause": "provider_policy_refusal", "provider": "openai"},
        }),
        encoding="utf-8",
    )
    # Google output-only copyright filter on head1 must NOT exclude Google.
    (task_root / "debt28-guard-reads-r1g.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "debt28-guard-reads-r1g",
            "repository": "agentic-machinery/machinery",
            "pr": 3985,
            "review_branch": "claude/debt28-guard-reads",
            "worktree_base_sha": head1,
            "pinned_head": head1,
            "run_nonce": "b" * 32,
            "mode": "read-only",
            "agent": "agy",
            "model": "gemini-4-neon-high",
            "require_review_verdict": True,
            "review_profile": "infra",
            "started_at": "2026-12-28T22:02:00+00:00",
            "finished_at": "2026-12-28T22:03:00+00:00",
            "status": "failed",
            "returncode": 3,
            "result_sha256": None,
            "error": "agy: output_content_filter (copyright)",
            "provider_safety_refusal": {"cause": "output_content_filter", "provider": "google"},
        }),
        encoding="utf-8",
    )

    state_file = tmp_path / "state.json"
    t_res = _run_cli(
        state_file, "target", "--repo-root", str(repo), "--mode", "branch",
        "--branch", "claude/debt28-guard-reads", "--base", "origin/main",
    )
    assert t_res.returncode == 0, t_res.stderr

    # With Google healthy, resolver skips OpenAI on the new head2 and selects Google.
    snap_ok = tmp_path / "snap-ok.json"
    snap_ok.write_text(json.dumps({
        "codex": "healthy", "agy": "healthy", "gemini": "healthy", "claude": "healthy",
    }), encoding="utf-8")
    monkeypatch.setattr(reviewer_resolver, "_agy_account_usable", lambda _candidate: True)
    r_ok = _run_cli(
        state_file, "resolve-reviewer", "--author-model", "claude-opus-5-6",
        "--review-profile", "infra", "--domain", "infra", "--risk", "high",
        "--task-root", str(task_root), "--routing-snapshot-file", str(snap_ok),
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    payload_ok = json.loads(r_ok.stdout)
    assert payload_ok["safety_refused_families"] == ["openai"]
    assert payload_ok["selected"]["family"] == "google"

    # With Google unhealthy, resolver refuses in one line and does not retry OpenAI.
    snap_none = tmp_path / "snap-none.json"
    snap_none.write_text(json.dumps({
        "codex": "healthy", "agy": "unhealthy", "gemini": "unhealthy",
        "agy:gemini:b": "unhealthy", "claude": "healthy",
    }), encoding="utf-8")
    r_none = _run_cli(
        state_file, "resolve-reviewer", "--author-model", "claude-opus-5-6",
        "--review-profile", "infra", "--domain", "infra", "--risk", "high",
        "--task-root", str(task_root), "--routing-snapshot-file", str(snap_none),
    )
    assert r_none.returncode == 1
    payload_none = json.loads(r_none.stdout)
    assert payload_none["selected"] is None
    assert payload_none["reason_code"] == "PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE"
    assert "\n" not in payload_none["fail_closed_reason"]
    assert "openai" in payload_none["fail_closed_reason"]


def test_resolve_reviewer_pr_mode_and_relay_exclude_branch_only_safety_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3170 AC-02 / F1): PR-mode closeout target and resolve_placed_pr drop the PR head branch,
    missing an earlier OpenAI safety-filter refusal recorded by a branch-only review dispatch (no pr field)."""
    from lu_machinery.dispatcher import git as dispatcher_git
    from lu_machinery.review import closeout_cli, reviewer_resolver
    from lu_machinery.review import target_resolution as resolution
    from tests.agent_runtime.test_authoring_review_feasibility import OPUS, REPOSITORY, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    _point_origin_head(repo)
    repo.commit(OPUS, message="head 1")
    head1 = repo.sha("feature")
    repo.commit(OPUS, path="src/app.py", message="head 2")
    repo.publish()
    head2 = repo.sha("feature")

    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    # Branch-only formal review refusal (has review_branch, NO pr field).
    (tasks / "debt28-guard-reads-r1b.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "debt28-guard-reads-r1b",
            "repository": REPOSITORY,
            "review_branch": "feature",
            "worktree_base_sha": head1,
            "pinned_head": head1,
            "run_nonce": "a" * 32,
            "mode": "read-only",
            "agent": "codex",
            "model": CURRENT_SOL,
            "require_review_verdict": True,
            "review_profile": "infra",
            "started_at": "2026-12-28T22:00:00+00:00",
            "finished_at": "2026-12-28T22:01:00+00:00",
            "status": "failed",
            "returncode": 1,
            "result_sha256": None,
            "error": "codex: provider_policy_refusal (cyber_policy)",
            "provider_safety_refusal": {"cause": "provider_policy_refusal", "provider": "openai"},
        }),
        encoding="utf-8",
    )

    pr_payload = {
        "number": 3985,
        "state": "OPEN",
        "baseRefName": "main",
        "baseRefOid": repo.sha("origin/main"),
        "headRefName": "feature",
        "headRefOid": head2,
        "isCrossRepository": False,
    }
    monkeypatch.setattr(
        resolution,
        "_run_gh",
        lambda args, cwd, timeout=30.0: subprocess.CompletedProcess(
            args, 0, stdout=json.dumps(pr_payload), stderr="",
        ),
    )

    state = tmp_path / "state.json"
    t_res = _run_cli(state, "target", "--mode", "pr", "--pr", "3985", "--repo-root", str(repo.root))
    assert t_res.returncode == 0, t_res.stderr
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["target"]["head_ref_name"] == "feature"
    assert saved["target_args"]["branch"] == "feature"

    snap_ok = tmp_path / "snap-ok.json"
    snap_ok.write_text(json.dumps({
        "codex": "healthy", "agy": "healthy", "gemini": "healthy", "claude": "healthy",
    }), encoding="utf-8")
    monkeypatch.setattr(reviewer_resolver, "_agy_account_usable", lambda _candidate: True)
    r_pr = _run_cli(
        state,
        "resolve-reviewer",
        "--author-model", "claude-opus-5-6",
        "--repository", REPOSITORY,
        "--review-profile", "infra",
        "--domain", "infra",
        "--risk", "high",
        "--task-root", str(tasks),
        "--routing-snapshot-file", str(snap_ok),
    )
    assert r_pr.returncode == 0, r_pr.stdout + r_pr.stderr
    payload_pr = json.loads(r_pr.stdout)
    assert payload_pr["safety_refused_families"] == ["openai"]
    assert payload_pr["selected"]["family"] == "google"

    # Relay path (resolve_placed_pr / turn-review-resolve) passes no branch field.
    monkeypatch.setattr(dispatcher_git, "resolve_repo", lambda _repo: (repo.root, {}))
    monkeypatch.setattr(closeout_cli, "tasks_dir", lambda: tasks)
    credit_lane = closeout_cli._lazy("credit_lane")
    monkeypatch.setattr(
        credit_lane,
        "read_routing_budget",
        lambda **_kw: {"codex": "healthy", "agy": "healthy", "gemini": "healthy", "claude": "healthy"},
    )
    monkeypatch.setattr(credit_lane, "snapshot_freshness", lambda _diag: ("fresh", None))
    code, relay_result = closeout_cli.resolve_placed_pr(
        "machinery",
        REPOSITORY,
        3985,
        head2,
        "claude-opus-5-6",
        {"profile": "infra", "domain": "infra", "risk": "high"},
    )
    assert code == 0, relay_result
    assert relay_result["safety_refused_families"] == ["openai"]
    assert relay_result["selected"]["family"] == "google"
