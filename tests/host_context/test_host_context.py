import json
from pathlib import Path

import pytest

from lu_machinery import host_context
from tests.host_context.conftest import git


def assert_refused(result, code):
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert result.stderr == ""
    receipt = json.loads(result.stdout)
    assert (receipt["schema"], receipt["ok"], receipt["code"]) == ("machinery.host.v1", False, code)
    assert receipt["message"]


def test_valid_context_passes_check(host_layout, tmp_path, monkeypatch):
    """The isolated CLI succeeds in a clean layout and supports state-only mounts."""
    result = host_layout.check()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {"schema": "machinery.host.v1", "ok": True}
    assert result.stderr == ""
    state = Path(host_layout.data["state_root"])
    asserted = host_layout.check(env={
        **host_layout.env,
        "LU_STATE_ROOT": str(state),
        "LU_TASKS_DIR": str(state / "batch_state" / "tasks"),
        "FLEET_COMMS_ROOT": str(state / "batch_state" / "fleet-comms" / "v1"),
        "LU_REPOS_ROOT": str(Path(host_layout.data["repos"]["machinery"]).parent),
    })
    assert asserted.returncode == 0, (asserted.stdout, asserted.stderr)
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(host_layout.file))
    assert host_context.load_host_id() is None

    host_layout.data.update(host="private label", host_id="host-alpha")
    host_layout.data["repos"]["public"] = str(tmp_path / "unmounted-checkout")
    host_layout.data["products"]["public"]["python"] = str(tmp_path / "unmounted-python")
    host_layout.data["private_tools"]["example"]["path"] = str(tmp_path / "unmounted-tool")
    host_layout.write()
    result = host_layout.check("--role", "state")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {"schema": "machinery.host.v1", "ok": True}
    assert host_context.load_host_id() == "host-alpha"

    projected = host_context.project_sandbox_state(tmp_path, env=host_layout.env)
    assert projected is not None
    assert projected.state_root == state
    assert json.loads(projected.path.read_text()) == {
        "schema": "machinery.sandbox-state.v1", "state_root": str(state), "host_id": "host-alpha",
    }
    env = {host_context.CONTEXT_ENV: str(projected.path)}
    result = host_layout.check("--role", "state", env=env)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert_refused(host_layout.check(env=env), "invalid_role")
    assert_refused(host_layout.check("--role", "state", env={**env, "LU_STATE_ROOT": str(tmp_path)}),
                   "legacy_conflict")
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(projected.path))
    assert host_context.load_host_id() == "host-alpha"
    nested = host_context.project_sandbox_state(tmp_path, env=env)
    assert nested is not None
    assert json.loads(nested.path.read_text()) == json.loads(projected.path.read_text())


def test_invalid_host_id_is_refused(host_layout, monkeypatch):
    """An invalid identity could leak a hostname or be reported as a different launch's host."""
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(host_layout.file))
    for value in (None, "unknown", "local", "Host-alpha", "worker.example.test", "a" * 64):
        host_layout.data["host_id"] = value
        host_layout.write()
        for load in (host_context.load_host_id, lambda: host_context.load_host_context(env=host_layout.env)):
            with pytest.raises(host_context.HostContextError, match="host_id must be an opaque server ID") as error:
                load()
            assert error.value.code == "invalid_schema"


def test_missing_context_fails_closed_before_state_io(host_layout, monkeypatch):
    """An absent binding cannot trigger a fallback lookup or a Git probe."""
    def unexpected(*args, **kwargs):
        pytest.fail("resource validation ran without a host binding")

    host_layout.file.unlink()
    monkeypatch.setattr(host_context, "_check_state", unexpected)
    monkeypatch.setattr(host_context.subprocess, "run", unexpected)
    with pytest.raises(host_context.HostContextError) as error:
        host_context.load_host_context(env=host_layout.env)
    assert error.value.code == "missing_context"
    assert not (Path(host_layout.data["state_root"]) / "batch_state").exists()


def test_product_root_accepts_only_registered_dispatch_worktree(host_layout):
    """Catch the defect class where worktrees are rejected or arbitrary paths are accepted."""
    primary = Path(host_layout.data["repos"]["public"])
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    linked = primary / ".worktrees" / "dispatch" / "fixture" / "linked"
    git(primary, "worktree", "add", "--detach", str(linked))
    unregistered = linked.with_name("unregistered")
    unregistered.mkdir()
    (unregistered / ".git").write_bytes((linked / ".git").read_bytes())

    env = {**host_layout.env, "LU_PRODUCT_ROOT": str(linked), "LEARN_UK_REPO_ROOT": str(primary)}
    result = host_layout.check("--role", "state", env=env)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {"schema": "machinery.host.v1", "ok": True}
    result = host_layout.check("--role", "state", env={**env, "LU_PRODUCT_ROOT": str(unregistered)})
    assert_refused(result, "legacy_conflict")
    assert json.loads(result.stdout)["message"] == "LU_PRODUCT_ROOT disagrees with host context"


def test_state_root_inside_git_tree_refused(host_layout):
    checkout = Path(host_layout.data["repos"]["machinery"])
    state = checkout / "state"
    state.mkdir(mode=0o700)
    host_layout.data["state_root"] = str(state)
    host_layout.write()
    assert_refused(host_layout.check("--role", "state"), "state_root_in_git")


def test_repo_not_primary_checkout_refused(host_layout, tmp_path):
    checkout = Path(host_layout.data["repos"]["public"])
    git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    linked = tmp_path / "linked"
    git(checkout, "worktree", "add", "--detach", str(linked))
    host_layout.data["repos"]["public"] = str(linked)
    host_layout.write()
    assert_refused(host_layout.check(), "repo_not_primary")


def test_interpreter_version_mismatch_refused(host_layout):
    host_layout.data["runtime"]["lu_machinery"] = "99.2.0"
    host_layout.write()
    assert_refused(host_layout.check(), "interpreter_version_mismatch")


def test_legacy_env_disagreeing_with_file_refused(host_layout, tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("resource validation ran with a conflicting binding")

    monkeypatch.setattr(host_context, "_check_state", unexpected)
    monkeypatch.setattr(host_context.subprocess, "run", unexpected)
    with pytest.raises(host_context.HostContextError) as error:
        host_context.load_host_context(env={
            **host_layout.env,
            "LU_STATE_ROOT": host_layout.data["state_root"],
            "LEARN_UKRAINIAN_STATE_ROOT": str(tmp_path / "different"),
        })
    assert error.value.code == "legacy_conflict"
    assert "LEARN_UKRAINIAN_STATE_ROOT" in str(error.value)


def test_private_tool_digest_mismatch_refused(host_layout):
    tool = Path(host_layout.data["private_tools"]["example"]["path"])
    tool.write_bytes(b"replacement\n")
    assert_refused(host_layout.check(), "private_tool_digest_mismatch")


def test_optional_config_dir_validation_and_sandbox_projection(host_layout, tmp_path):
    """Defect class: host_context drops config_dir, allows git-resident config_dir, or ignores LU_CONFIG_DIR mismatch."""
    cfg_dir = tmp_path / "host_cfg"
    cfg_dir.mkdir(mode=0o755)
    host_layout.data["config_dir"] = str(cfg_dir)
    host_layout.write()

    ctx = host_context.load_host_context(role="state", env=host_layout.env)
    assert isinstance(ctx, host_context.HostContext)
    assert ctx.config_dir == cfg_dir

    # Sandbox projection preserves config_dir.
    projected = host_context.project_sandbox_state(tmp_path, env=host_layout.env)
    assert projected is not None
    assert projected.config_dir == cfg_dir
    proj_env = {host_context.CONTEXT_ENV: str(projected.path)}
    reloaded = host_context.load_host_context(role="state", env=proj_env)
    assert isinstance(reloaded, host_context.SandboxStateContext)
    assert reloaded.config_dir == cfg_dir

    # Mismatched LU_CONFIG_DIR is refused.
    other = tmp_path / "other_cfg"
    other.mkdir(mode=0o755)
    with pytest.raises(host_context.HostContextError) as conflict:
        host_context.load_host_context(role="state", env={**host_layout.env, "LU_CONFIG_DIR": str(other)})
    assert conflict.value.code == "legacy_conflict"

    # config_dir inside a Git checkout is refused.
    in_git = Path(host_layout.data["repos"]["machinery"]) / "bad-cfg"
    in_git.mkdir(mode=0o755)
    host_layout.data["config_dir"] = str(in_git)
    host_layout.write()
    assert_refused(host_layout.check("--role", "state"), "config_dir_in_git")
