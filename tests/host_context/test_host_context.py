import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery import host_context
from lu_machinery.agent_runtime.agy_hook_config import native_hook_command
from lu_machinery.dispatcher import runtime_context
from lu_machinery.dispatcher.types import TaskSpec
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots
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


@pytest.mark.usefixtures("configured_roots")
def test_codex_worker_hooks_do_not_mix_releases_during_pointer_switch(host_layout, tmp_path, monkeypatch):
    """A binding update before the venv switch must not strand an admitted worker or admit a mixed pair."""
    old = host_layout.python.parent.parent
    new = tmp_path / "next"
    shutil.copytree(old, new, symlinks=True)
    (metadata,) = new.glob("lib/*/site-packages/lu_machinery-*.dist-info")
    metadata.joinpath("METADATA").write_text("Name: lu-machinery\nVersion: 99.2.0\n")
    metadata.rename(metadata.with_name("lu_machinery-99.2.0.dist-info"))
    pointer = tmp_path / ".venv"
    pointer.symlink_to(old)
    python = pointer / "bin/python"
    host_layout.data["runtime"]["python"] = str(python)
    host_layout.data["products"]["public"]["python"] = str(python)
    host_layout.write()
    consumer = Path(host_layout.data["repos"]["public"])
    command = native_hook_command("codex-pre-tool-use", python=python)

    def admit(name):
        scratch = tmp_path / name
        scratch.mkdir(mode=0o700)
        prompt = scratch / "prompt"
        prompt.write_text("Test the worker hook.")
        spec = TaskSpec(name, "codex", current_sol(), "high", "workspace-write", consumer, prompt, scratch / "final")
        env = {
            **host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "TMPDIR": str(scratch),
            "LU_TASK_SCRATCH": str(scratch), "LU_PYTHON": str(python), "LEARN_UKRAINIAN_PYTHON": str(python),
            "LEARN_UKRAINIAN_DISPATCH_TASK_ID": name, "LEARN_UKRAINIAN_DISPATCH_AGENT": "codex",
        }
        return runtime_context.build(spec, env).env

    def hook(worker, shell):
        payload = {"tool_name": "Bash", "tool_input": {"command": shell}, "cwd": str(consumer),
                   "hook_event_name": "PreToolUse", "session_id": "roll"}
        return subprocess.run(
            ["/bin/sh", "-c", command], input=json.dumps(payload), env=worker, cwd=consumer,
            capture_output=True, text=True, timeout=30, check=False,
        )

    before = admit("before")
    host_layout.data["runtime"].update(lu_machinery="99.2.0", wheel_sha256="b" * 64)
    host_layout.write()
    during = hook(before, "printf safe")
    assert during.returncode == 0 and not during.stdout, during.stderr
    with pytest.raises(host_context.HostContextError) as error:
        admit("during")
    assert error.value.code == "interpreter_version_mismatch"

    replacement = tmp_path / "replacement"
    replacement.symlink_to(new)
    replacement.replace(pointer)
    for worker, release in ((before, old), (admit("after"), new)):
        assert worker["LU_PYTHON"] == str(python) and worker["LU_HOST_CONTEXT"] == str(host_layout.file)
        allowed = hook(worker, "printf safe")
        assert allowed.returncode == 0 and not allowed.stdout, allowed.stderr
        denied = hook(worker, "python3 -c 1")
        assert denied.returncode == 2 and f"{release}/bin/python -c 1" in denied.stderr, denied.stderr

    # Neither a changed host nor a modified private copy may redirect an admitted hook.
    original = host_layout.data["monitor_url"]
    host_layout.data["monitor_url"] = "http://127.0.0.1:9"
    host_layout.write()
    changed = hook(before, "printf safe")
    assert changed.returncode == 2 and "[interpreter_binding_mismatch]" in changed.stderr
    host_layout.data["monitor_url"] = original
    host_layout.write()
    # A replacement after the first verification must also be refused by later readers.
    with monkeypatch.context() as patch:
        patch.setattr(os, "environ", before)
        patch.setattr(sys, "executable", str(python))
        child = host_context.codex_hook_environment()
    projection = Path(child["LU_HOST_CONTEXT"])
    data = json.loads(projection.read_bytes())
    data["monitor_url"] = "http://127.0.0.1:9"
    projection.write_text(json.dumps(data))
    tampered = hook(before, "printf safe")
    assert tampered.returncode == 2 and "[untrusted_context]" in tampered.stderr
    shell = subprocess.run(
        [child["LU_PYTHON"], "-I", "-B", "-m", "lu_machinery.host_context", "shell"],
        cwd=consumer, env=child, capture_output=True, text=True, timeout=30, check=False,
    )
    assert shell.returncode == 2 and "[untrusted_context]" in shell.stderr and not shell.stdout
    with pytest.raises(host_context.HostContextError, match="changed since admission"):
        host_context.load_config_dir(env=child)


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


def test_capability_absent_refuses_ready(host_layout, tmp_path, monkeypatch, capsys):
    """Missing, projected or invalid bindings cannot activate the new protocol."""
    from lu_machinery.orchestration import thread_handoff as th

    original = host_context.load_host_context
    env = host_layout.env.copy()
    monkeypatch.setattr(host_context, "load_host_context", lambda *, role, **kw: original(role=role, env=kw.get("env", env)))
    ready = ["ready-cto", "--agent", "claude-epics", "--lineage-id", "lineage-a",
             "--rollover-id", "rollover-b", "--generation", "1", "--request-id", "message_" + "b" * 32,
             "--cto-receipt", "c" * 64]

    def refused():
        assert th.main(ready) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "CTO_ROLLOVER_PROTOCOL_UNAVAILABLE"

    assert original(env=env).cto.handoff_protocol is None
    refused()
    for value in (True, 1, None, {}, "", "fleet-ready-v2"):
        host_layout.data["cto"]["handoff_protocol"] = value
        host_layout.write()
        with pytest.raises(host_context.HostContextError) as err:
            original(env=env)
        assert err.value.code == "invalid_schema"
        refused()
    host_layout.data["cto"]["handoff_protocol"] = "fleet-ready-v1"
    host_layout.write()
    th.require_cto_protocol()
    assert original(env=env).cto.lane_pause_file is None
    for value in (True, 1, None, {}, "", "relative", "/a/../b", "/a//b", "/a\nb"):
        host_layout.data["cto"]["lane_pause_file"] = value
        host_layout.write()
        with pytest.raises(host_context.HostContextError) as err:
            original(env=env)
        assert err.value.code == "invalid_schema"
    missing = tmp_path / "unpaused"
    host_layout.data["cto"]["lane_pause_file"] = str(missing)
    host_layout.write()
    assert not missing.exists()
    assert original(env=env).cto.lane_pause_file == missing
    th.require_cto_protocol()
    projection = host_context.project_sandbox_state(tmp_path, env=env)
    env = {host_context.CONTEXT_ENV: str(projection.path)}
    refused()


def test_additive_host_fields_do_not_break_old_readers_or_enable_capabilities(host_layout):
    """New v1 settings must leave every previously validated binding unchanged."""
    load = host_context.load_host_context
    before = load(env=host_layout.env)
    data = host_layout.data
    for row in (data, data["runtime"], data["products"]["public"], data["private_tools"]["example"], data["cto"]):
        row["future_option"] = {"enabled": True}
    host_layout.write()
    assert load(env=host_layout.env) == before
    assert load(role="state", env=host_layout.env) == before
    with pytest.raises(host_context.HostContextError, match="disagrees"):
        load(role="state", env={**host_layout.env, "LU_STATE_ROOT": str(host_layout.file.parent)})


@pytest.mark.parametrize("defect", ["version", "required", "malformed", "duplicate", "projection"])
def test_forward_compatibility_does_not_authorize_invalid_bindings(host_layout, defect):
    """Only additive fields on full v1 objects are safe to ignore."""
    data = host_layout.data
    data["future_setting"] = True
    if defect == "version":
        data["schema"] = "machinery.host.v2"
    elif defect == "required":
        del data["cto"]["starter"]
    elif defect == "malformed":
        data["runtime"]["wheel_sha256"] = "bad"
    elif defect == "projection":
        data.clear()
        data.update(schema="machinery.sandbox-state.v1", state_root=str(host_layout.file.parent), extra=True)
    host_layout.write()
    if defect == "duplicate":
        host_layout.file.write_text('{"future_setting":false,' + host_layout.file.read_text()[1:])
    with pytest.raises(host_context.HostContextError) as error:
        host_context.load_host_context(role="state", env=host_layout.env)
    assert error.value.code == "invalid_schema"
