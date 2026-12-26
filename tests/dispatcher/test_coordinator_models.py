"""Model eligibility belongs to new coordinator turns, before any stream reservation."""

import pytest

from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS
from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_ACCOUNT_LABELS
from lu_machinery.agent_runtime.codex_accounts import CODEX_ACCOUNT_LABELS
from lu_machinery.dispatcher import cli, environment, git, host_admission, ownership, store
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.review.model_catalog import load_current_model_catalog
from tests.helpers.product_tree import configured_roots as configured_roots


@pytest.fixture
def turn(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    for name in (ownership.TASK_ID_ENV, "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC"):
        monkeypatch.delenv(name, raising=False)
    stream = f"epic:{load_registry()['kube-dojo'][0]}"
    return ["dispatch", "--task-id", "turn-model", "--initiator", "claude-cto", "--prompt", "drive",
            "--mode", "orchestrator", "--stream", stream]


@pytest.mark.usefixtures("configured_roots", "hermetic_monitor")
@pytest.mark.parametrize(("agent", "model", "flags", "eligible"), [
    ("claude", "sonnet", [], ["claude-opus-5-6"]),
    ("codex", "gpt-6-luna", [], ["gpt-6.2-sol"]),
    ("sol", "gpt-6.3-astra", ["--dry-run"], ["gpt-6.2-sol"]),
    ("gemini", "gemini-helium-medium", ["--dry-run"], ["gemini-4-neon-high", "gemini-4-hydrogen-medium"]),
    ("agy", "claude-opus-5-5-high", [], ["gemini-4-neon-high", "gemini-4-hydrogen-medium"]),
    ("agy", "gemini-4-hydrogen-high", [], ["gemini-4-neon-high", "gemini-4-hydrogen-medium"]),
])
def test_provider_slot_cannot_authorize_an_ineligible_coordinator(
    turn, monkeypatch, capsys, flags, agent, model, eligible,
):
    for module, name in ((git, "create_worktree"), (host_admission, "reserve"), (host_admission, "turn_lease_probe"),
                         (host_admission, "turn_timing")):
        monkeypatch.setattr(module, name, lambda *_a, **_kw: pytest.fail("ineligible model reached launch"))
    assert cli.main([*turn, "--agent", agent, "--model", model, *flags]) == 2
    error = capsys.readouterr().err
    assert model in error and all(pin in error for pin in eligible), error
    assert not store.record_path("turn-model").exists()


@pytest.mark.parametrize(("agent", "model", "accounts"), [
    ("claude", "claude-opus-5-6", CLAUDE_ACCOUNT_LABELS),
    ("codex", "gpt-6.2-sol", CODEX_ACCOUNT_LABELS),
    ("agy", "gemini-4-neon-high", AGY_ACCOUNT_LABELS),
    ("agy", "gemini-4-hydrogen-medium", AGY_ACCOUNT_LABELS),
])
def test_coordinator_model_gate_does_not_exclude_an_account(turn, agent, model, accounts):
    """Model admission precedes each account's separate availability and routing checks."""
    parser = cli.build_parser()
    for account in accounts:
        args = parser.parse_args([*turn, "--agent", agent, "--model", model, f"--{agent}-account", account])
        assert cli._orchestrator_entry(args, agent, requested=True) == {"stream": args.stream}


def test_catalog_role_changes_apply_to_new_turns_without_revoking_a_running_turn(monkeypatch):
    catalog = load_current_model_catalog()
    stream = f"epic:{load_registry()['kube-dojo'][0]}"
    model = "gemini-helium-medium"
    spec = catalog["models"]["gemini-helium"]
    monkeypatch.setitem(spec, "roles", [*spec["roles"], "orchestration"])
    original = environment.orchestrator_identity(stream, agent="agy", model=model)
    monkeypatch.setitem(spec, "lifecycle", "retired")
    with pytest.raises(ValueError, match=model):
        environment.orchestrator_identity(stream, agent="agy", model=model)
    assert environment.orchestrator_identity(stream, agent="agy", model=model, already_admitted=True) == original
