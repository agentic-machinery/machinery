"""Fleet guards must not be selected from a consumer's product tree."""

from __future__ import annotations

import copy
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.agent_runtime import agy_hook_config as config
from lu_machinery.agent_runtime import guard_runner
from lu_machinery.agent_runtime.adapters import claude
from tests.agent_runtime.product_roots import agent_runtime_roots as agent_runtime_roots
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import host_layout as host_layout


@pytest.fixture(autouse=True)
def bind_registration_runtime(host_layout, monkeypatch):
    """Registration tests render a fixture runtime, independent of launcher test roots."""
    monkeypatch.setattr(config, "hook_interpreter", lambda: host_layout.python)



@pytest.fixture
def valid_hook_context(host_layout, monkeypatch):
    def validate(directory):
        result = subprocess.run(
            [str(host_layout.python), "-I", "-B", "-m", "lu_machinery.host_context", "shell",
             "--directory", str(directory)],
            env=host_layout.env, check=False, capture_output=True, text=True, timeout=30,
        )
        if result.returncode:
            raise ValueError(result.stderr)

    monkeypatch.setattr(config, "project_launch_roots", validate)


def test_product_tree_cannot_supply_fleet_guard_executables(tmp_path, monkeypatch):
    """A consumer without fleet sources still gets the release's mandatory guards."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    settings = tmp_path / "agents_extensions/shared/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{
        "matcher": "Bash",
        "hooks": [
            {"type": "command", "command": "$CLAUDE_PROJECT_DIR/.claude/hooks/enforce-venv.sh"},
            {"type": "command", "command": "bash $CLAUDE_PROJECT_DIR/.claude/hooks/run-project-python-hook.sh guard-pr-merge.py"},
        ],
    }]}}))
    result = json.loads(claude._worker_guard_settings(publish_guard=True))
    # The package and shared resource directory are siblings in both source and wheel.
    release = Path(claude.__file__).absolute().parents[3]
    hooks = release / "agents_extensions/shared/hooks"
    assert result == {"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [
            {"type": "command", "command": shlex.quote(str(hooks / "enforce-venv.sh"))},
            {"type": "command", "command": shlex.join([sys.executable, "-I", str(hooks / "guard-pr-merge.py")])},
        ]},
        {"matcher": "Bash", "hooks": [{
            "type": "command", "command": shlex.join([sys.executable, "-I", str(hooks / "guard-reviewer-publish.py")]),
            "timeout": 10, "onFailure": "block",
        }]},
    ]}}
    for group in result["hooks"]["PreToolUse"]:
        for hook in group["hooks"]:
            script = Path(shlex.split(hook["command"])[-1])
            assert script.is_file()
            assert script.is_relative_to(release)
            assert not script.is_relative_to(tmp_path)


def test_native_guard_commands_run_the_release_guard_and_stale_bytes_refuse(tmp_path, monkeypatch):
    """Defect class: a worker silently dropping the product's native Claude guard registrations."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    settings = tmp_path / "agents_extensions/shared/settings.json"
    settings.parent.mkdir(parents=True)

    def write(*commands):
        hooks = [{"type": "command", "command": command, "onFailure": "block"} for command in commands]
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": hooks}]}}))

    write(*(f"{config.NATIVE_HOOK_DECLARATION} {mode}" for mode in (*config.CLAUDE_GUARD_MODES, "claude-audit-hook")))
    hooks = Path(claude.__file__).absolute().parents[3] / "agents_extensions/shared/hooks"
    # The audit is an unpaired observer in worker settings; every guard runs from the release.
    assert json.loads(claude._worker_guard_settings()) == {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "onFailure": "block",
         "command": shlex.join([sys.executable, "-I", str(hooks / (mode.removeprefix("claude-") + ".py"))])}
        for mode in config.CLAUDE_GUARD_MODES]}]}}
    write(f"{config.NATIVE_HOOK_DECLARATION}  claude-guard-admin-merge")
    with pytest.raises(RuntimeError, match="unsupported form"):
        claude._worker_guard_settings()


def _complete_bash_group(matcher="Bash"):
    return {"matcher": matcher, "hooks": config._separate_claude_bash_hooks()}


@pytest.mark.parametrize("source", ["separate", "combined"])
@pytest.mark.parametrize(("publish_guard", "guard_set"), [(False, "worker"), (True, "reviewer")])
def test_a_complete_bash_set_runs_in_one_worker_process(tmp_path, monkeypatch, source, publish_guard, guard_set):
    """Defect class: a worker starting one interpreter for each guard, or a reviewer losing its publish guard."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    settings = tmp_path / "agents_extensions/shared/settings.json"
    settings.parent.mkdir(parents=True)
    group = _complete_bash_group() if source == "separate" else {"matcher": "Bash", "hooks": [config.claude_bash_hook()]}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [group]}}))
    runner = Path(claude.__file__).absolute().parents[1] / "guard_runner.py"
    assert json.loads(claude._worker_guard_settings(publish_guard=publish_guard)) == {"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{
            "type": "command", "command": shlex.join([sys.executable, "-I", str(runner), guard_set]),
            "timeout": config.CLAUDE_BASH_TIMEOUT, "onFailure": "block"}]}]}}
    names = [name for name, _ in guard_runner.GUARD_SETS[guard_set]]
    assert ("guard-reviewer-publish" in names) is publish_guard
    assert names[:8] == [name for name, _ in guard_runner.CLAUDE_BASH_GUARDS[:-1]]


@pytest.mark.parametrize("publish_guard", [False, True])
def test_a_product_that_copies_the_required_hooks_can_launch_workers(tmp_path, monkeypatch, publish_guard):
    """Defect class: the release requiring a settings entry that its own worker builder refuses."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    inventory = json.loads((Path(claude.__file__).parents[2] / "agent_deploy/release.v1.json").read_text())
    groups = [{**hook["group"], "hooks": hook["hooks"]}
              for hook in inventory["required_hooks"]["claude"][".claude/settings.json"] if hook["path"][-1] == "PreToolUse"]
    settings = tmp_path / "agents_extensions/shared/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"hooks": {"PreToolUse": groups}}))
    built = json.loads(claude._worker_guard_settings(publish_guard=publish_guard))["hooks"]["PreToolUse"]
    assert [group["matcher"] for group in built] == [group["matcher"] for group in groups]
    assert all(shlex.split(hook["command"])[:2] == [sys.executable, "-I"] for group in built for hook in group["hooks"])


def test_combined_guards_on_another_tool_keep_the_publish_guard(tmp_path, monkeypatch):
    """Defect class: the combined entry on a Write matcher standing in for the reviewer's Bash publish guard."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    settings = tmp_path / "agents_extensions/shared/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [config.claude_bash_hook()]}]}}))
    groups = json.loads(claude._worker_guard_settings(publish_guard=True))["hooks"]["PreToolUse"]
    assert [group["matcher"] for group in groups] == ["Write", "Bash"]
    assert groups[1]["hooks"][0]["command"].endswith("guard-reviewer-publish.py")


def test_unknown_blocking_hook_refuses_instead_of_vanishing_from_worker_settings(tmp_path, monkeypatch):
    """Defect class: a blocking product guard in an untranslated form silently dropped from worker settings."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    settings = tmp_path / "agents_extensions/shared/settings.json"
    settings.parent.mkdir(parents=True)
    unknown = "$CLAUDE_PROJECT_DIR/scripts/hooks/enforce-venv.sh"

    def write(**extra):
        hooks = [{"type": "command", "command": "$CLAUDE_PROJECT_DIR/.claude/hooks/enforce-venv.sh"},
                 {"type": "command", "command": unknown, **extra}]
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": hooks}]}}))

    write()
    hooks = Path(claude.__file__).absolute().parents[3] / "agents_extensions/shared/hooks"
    # A non-blocking hook that is no fleet guard is still dropped.
    assert json.loads(claude._worker_guard_settings()) == {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": shlex.quote(str(hooks / "enforce-venv.sh"))}]}]}}
    write(onFailure="block")
    with pytest.raises(RuntimeError, match=r"blocking hook has no release guard \(matcher 'Bash'\): .*scripts/hooks/enforce-venv\.sh"):
        claude._worker_guard_settings()


def test_missing_product_settings_refuses_without_filesystem_traceback(tmp_path, monkeypatch):
    """A missing consumer setting must refuse explicitly instead of FileNotFoundError."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    with pytest.raises(RuntimeError, match=r"^Claude worker product settings unavailable: agents_extensions/shared/settings\.json$"):
        claude._worker_guard_settings()


ROOT = Path(__file__).resolve().parents[2] / "tests/fixtures/product_tree"


def write_guard(path: Path) -> dict:
    data = {config.GUARD_NAME: config.guard_registration()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return data


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("matcher", ["run_command", "*", "", "^run_command$"])
def test_matchers_cover_native_tool(tmp_path, matcher):
    path = tmp_path / ".agents/hooks.json"
    data = write_guard(path)
    data[config.GUARD_NAME]["PreToolUse"][0]["matcher"] = matcher
    path.write_text(json.dumps(data))
    assert config.check_hook_config((path,)) == config.HookConfigResult("PASS", "guard_registered")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("absent", "missing_file"),
        ("json", "invalid_json"),
        ("non_object", "invalid_json"),
        ("missing_guard", "missing_guard"),
        ("disabled", "disabled"),
        ("wrong_event", "wrong_event"),
        ("ask_question", "wrong_matcher"),
        ("regex", "invalid_matcher"),
        ("script", "invalid_command"),
        ("relative_interpreter", "invalid_command"),
        ("duplicate", "wrong_event"),
        ("shell_command", "invalid_command"),
        ("disabled_command", "disabled"),
        ("disabled_group", "disabled"),
        ("non_string_matcher", "invalid_matcher"),
        ("empty_hooks", "invalid_command"),
        ("list_command", "invalid_command"),
        ("object_command", "invalid_command"),
    ],
)
def test_bad_registration_refuses(tmp_path, failure, reason):
    path = tmp_path / ".agents/hooks.json"
    if failure == "absent":
        assert config.check_hook_config((path,)).reason == reason
        return
    data = write_guard(path)
    guard = data[config.GUARD_NAME]
    group = guard["PreToolUse"][0]
    hook = group["hooks"][0]
    if failure == "json":
        path.write_text("{")
    elif failure == "non_object":
        path.write_text("[]")
    else:
        if failure == "missing_guard":
            data = {}
        elif failure == "disabled":
            guard["enabled"] = False
        elif failure == "wrong_event":
            guard["PostToolUse"] = guard.pop("PreToolUse")
        elif failure in {"ask_question", "regex", "non_string_matcher"}:
            group["matcher"] = {"ask_question": "ask_question", "regex": "[", "non_string_matcher": None}[failure]
        elif failure == "duplicate":
            guard["PreToolUse"].append(copy.deepcopy(group))
        elif failure == "disabled_command":
            hook["enabled"] = False
        elif failure == "disabled_group":
            group["enabled"] = False
        elif failure == "empty_hooks":
            group["hooks"] = []
        elif failure == "shell_command":
            hook["command"] += " ; true"
        elif failure in {"list_command", "object_command"}:
            hook["command"] = [hook["command"]] if failure == "list_command" else {"command": hook["command"]}
        else:
            args = shlex.split(hook["command"])
            args[1 if failure == "script" else 0] = "../absent.py" if failure == "script" else "../.venv/bin/python"
            hook["command"] = shlex.join(args)
        path.write_text(json.dumps(data))
    result = config.check_hook_config((path,))
    assert result.status == "REFUSE"
    assert result.reason == reason


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("scoped", [False, True])
def test_existing_effective_candidates_required(tmp_path, scoped):
    cwd, home, scoped_home = tmp_path / "worker", tmp_path / "home", tmp_path / "scoped"
    paths = config.hook_locations(cwd, home, scoped_home if scoped else None)
    write_guard(paths[0])
    assert config.check_hook_config(paths).passed
    write_guard(paths[1])
    assert config.check_hook_config(paths).passed
    data = json.loads(paths[1].read_text())
    data[config.GUARD_NAME]["PreToolUse"][0]["hooks"][0]["command"] = (
        "../.venv/bin/python ../scripts/agent_runtime/secret_print_hook.py --harness agy"
    )
    paths[1].write_text(json.dumps(data))
    assert config.check_hook_config(paths).reason == "invalid_command"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "scoped"])
@pytest.mark.parametrize("workspace_state", ["absent", "valid", "invalid"])
@pytest.mark.parametrize("home_state", ["absent", "valid", "invalid"])
@pytest.mark.parametrize("scoped_state", ["absent", "valid", "invalid"])
def test_candidate_existence_matrix(tmp_path, scoped, workspace_state, home_state, scoped_state):
    cwd, home, scoped_home = tmp_path / "worker", tmp_path / "home", tmp_path / "scoped"
    candidates = (
        cwd / ".agents/hooks.json",
        home / ".gemini/config/hooks.json",
        scoped_home / ".gemini/config/hooks.json",
    )
    for path, state in zip(candidates, (workspace_state, home_state, scoped_state), strict=True):
        if state != "absent":
            write_guard(path)
            if state == "invalid":
                path.write_text("{}")
    paths = config.hook_locations(cwd, home, scoped_home if scoped else None)
    assert paths == (candidates[0], candidates[2 if scoped else 1])
    effective_states = (workspace_state, scoped_state if scoped else home_state)
    expected = (
        config.HookConfigResult("REFUSE", "missing_guard")
        if "invalid" in effective_states
        else config.HookConfigResult("PASS", "guard_registered")
        if "valid" in effective_states
        else config.HookConfigResult("REFUSE", "missing_file")
    )
    assert config.check_hook_config(paths) == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("candidate", ["workspace", "home"])
@pytest.mark.parametrize("failure", ["disabled", "event", "matcher", "relative", "unresolved", "dangling"])
def test_invalid_candidate_cannot_hide_behind_valid_peer(tmp_path, candidate, failure):
    paths = config.hook_locations(tmp_path / "cwd", tmp_path / "home")
    for path in paths:
        write_guard(path)
    path = paths[0 if candidate == "workspace" else 1]
    data = json.loads(path.read_text())
    guard = data[config.GUARD_NAME]
    group = guard["PreToolUse"][0]
    if failure == "disabled":
        guard["enabled"] = False
    elif failure == "event":
        guard["PostToolUse"] = guard.pop("PreToolUse")
    elif failure == "matcher":
        group["matcher"] = "ask_question"
    elif failure in {"relative", "unresolved"}:
        group["hooks"][0]["command"] = (
            "absent-python absent-guard --harness agy"
            if failure == "relative"
            else "/absent/python /absent/guard --harness agy"
        )
    else:
        path.unlink()
        path.symlink_to(tmp_path / "absent-hooks")
    if failure != "dangling":
        path.write_text(json.dumps(data))
    assert not config.check_hook_config(paths).passed
    with pytest.raises(config.AgyHookConfigError):
        config.require_hook_config(tmp_path / "cwd", tmp_path / "home")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures('valid_hook_context')
def test_worker_provisions_absent_workspace_without_home_file(tmp_path):
    cwd = dispatch_tree(tmp_path)
    home = tmp_path / "home"
    config.require_hook_config(cwd, home, install=True)
    assert config.check_hook_config(config.hook_locations(cwd, home)).passed
    assert not home.exists()


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("candidate", ["workspace", "home"])
@pytest.mark.parametrize("duplicate", ["guard", "enabled", "command"])
@pytest.mark.usefixtures('valid_hook_context')
def test_duplicate_members_cannot_hide_disabled_or_wrong_guard(tmp_path, candidate, duplicate):
    paths = config.hook_locations(tmp_path / "cwd", tmp_path / "home")
    for path in paths:
        write_guard(path)
    path = paths[0 if candidate == "workspace" else 1]
    guard = config.guard_registration()
    if duplicate == "guard":
        invalid = {**guard, "enabled": False}
        text = f'{{"{config.GUARD_NAME}": {json.dumps(invalid)}, "{config.GUARD_NAME}": {json.dumps(guard)}}}'
    elif duplicate == "enabled":
        guard["enabled"] = True
        text = json.dumps({config.GUARD_NAME: guard}).replace('"enabled": true', '"enabled": false, "enabled": true')
    else:
        text = json.dumps({config.GUARD_NAME: guard}).replace('"command": ', '"command": "false", "command": ')
    path.write_text(text)
    assert config.check_hook_config(paths) == config.HookConfigResult("REFUSE", "invalid_json")
    with pytest.raises(config.AgyHookConfigError, match="invalid_json"):
        config.require_hook_config(tmp_path / "cwd", tmp_path / "home")


def dispatch_tree(tmp_path):
    primary = tmp_path / "primary"
    cwd = primary / ".worktrees/dispatch/codex/worker"
    subprocess.run(["git", "init", "-q", "-b", "main", str(primary)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(primary), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "fixture"],
                   check=True, timeout=30)
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-qb", "worker", str(cwd)],
                   check=True, timeout=30)
    return cwd


@pytest.mark.usefixtures('configured_roots')
def test_install_twice_byte_equal_preserves_user_and_driver_hooks(tmp_path):
    cwd = dispatch_tree(tmp_path)
    path = cwd / ".agents/hooks.json"
    original = json.loads((ROOT / "agents_extensions/agy/hooks.json").read_text())
    original.pop(config.GUARD_NAME)
    original[config.PRIMARY_GUARD_NAME] = config.primary_guard_registration()
    original["user-hook"] = {"Stop": [{"type": "command", "command": "echo user"}]}
    path.parent.mkdir()
    path.write_text(json.dumps(original))
    config.install_worktree_guard(cwd)
    first = path.read_bytes()
    config.install_worktree_guard(cwd)
    assert path.read_bytes() == first
    result = json.loads(first)
    assert result == original | config._agy_guard_pair(config.native_hook_command)
    assert list(result).count(config.GUARD_NAME) == 1
    assert path.stat().st_mode & 0o777 == 0o600
    assert config.check_hook_config((path,)).passed
    assert not (cwd / ".venv").exists()


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("written", ["installer", "primary first", "primary only", "deployer", "edited", "float", "duplicate"])
def test_provision_replaces_only_the_generated_separate_pair(tmp_path, written):
    """Defect class: a reused workspace that keeps two processes for each command, or loses an operator's edit."""
    separate = {config.GUARD_NAME: config.guard_registration(),
                config.PRIMARY_GUARD_NAME: config.primary_guard_registration()}
    if written == "primary first":  # The installer added a missing guard after the existing members.
        separate = dict(reversed(separate.items()))
    if written == "primary only":
        del separate[config.GUARD_NAME]
    if written in {"edited", "float"}:
        separate[config.GUARD_NAME]["PreToolUse"][0]["hooks"][0]["timeout"] = 30 if written == "edited" else 10.0
    path = tmp_path / ".agents/hooks.json"
    path.parent.mkdir()
    user = {"user-hook": {"Stop": [], "note": "\u0457\ud83d"}}
    path.write_text(json.dumps(user | separate, sort_keys=written == "deployer", indent=2))
    if written == "duplicate":  # A disabled entry that a reader keeping the last one would hide.
        path.write_text(path.read_text().replace("{", f'{{"{config.GUARD_NAME}": {{"enabled": false}},', 1))
    before = path.read_bytes()
    if written == "duplicate":
        with pytest.raises(config.AgyHookConfigError, match="invalid_json"):
            config.provision_workspace_guard(tmp_path)
    else:
        config.provision_workspace_guard(tmp_path)
    if written in {"edited", "float", "duplicate"}:
        assert path.read_bytes() == before
    else:
        assert json.loads(path.read_bytes()) == user | config._agy_guard_pair(config.native_hook_command)
    refused = {"float": "invalid_timeout", "duplicate": "invalid_json"}.get(written)
    assert config.check_hook_config((path,)).reason == (refused or "guard_registered")


@pytest.mark.usefixtures('configured_roots')
def test_scratch_provision_refuses_foreign_workspace_without_writing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    cwd = tmp_path / "workspace"
    cwd.mkdir()
    monkeypatch.setattr(config.os, "fstat", lambda fd: SimpleNamespace(st_uid=os.geteuid() + 1))
    with pytest.raises(config.AgyHookConfigError, match="unsafe_install_path"):
        config.provision_workspace_guard(cwd)
    assert list(cwd.iterdir()) == []


@pytest.mark.usefixtures('configured_roots')
def test_scratch_provision_refuses_traversal_without_writing(tmp_path):
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(config.AgyHookConfigError, match="unsafe_install_path"):
        config.provision_workspace_guard(cwd / "../other")
    assert list(cwd.iterdir()) == []
    assert list(other.iterdir()) == []


@pytest.mark.usefixtures('configured_roots')
def test_empty_worktree_installs_bound_interpreter(tmp_path, host_layout):
    cwd = dispatch_tree(tmp_path)
    assert not (cwd / ".agents").exists()
    config.install_worktree_guard(cwd)
    path = cwd / ".agents/hooks.json"
    command = json.loads(path.read_text())[config.GUARD_NAME]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.startswith(f"(exec {shlex.quote(str(host_layout.python))} -I -B -m "
                              "lu_machinery.agent_runtime.agy_hook_config --run-hook agy-bash-guards)")
    assert "hook_exec_failed" in command
    assert config.check_hook_config((path,)).passed


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(("shell", "primary", "reason"), [
    ("combined", "narrow", None),
    ("separate", "wide", None),
    ("combined", "wide", None),
    ("separate", "narrow", "primary_guard_mismatch"),
    ("combined", "absent", None),
    ("short", "narrow", "invalid_timeout"),
])
def test_dispatch_requires_the_primary_guard_on_shell_commands(tmp_path, shell, primary, reason):
    """Defect class: a worktree whose narrow primary entry stands beside a shell entry that skips that guard."""
    cwd = dispatch_tree(tmp_path)
    pair = config._agy_guard_pair(config.native_hook_command)
    data = {config.GUARD_NAME: config.guard_registration() if shell == "separate" else pair[config.GUARD_NAME]}
    if shell == "short":
        data[config.GUARD_NAME]["PreToolUse"][0]["hooks"][0]["timeout"] = config.GUARD_TIMEOUT_FLOOR
    if primary != "absent":  # A missing entry is provisioned with the wide matcher.
        data[config.PRIMARY_GUARD_NAME] = (
            pair[config.PRIMARY_GUARD_NAME] if primary == "narrow" else config.primary_guard_registration())
    (cwd / ".agents").mkdir()
    (cwd / ".agents/hooks.json").write_text(json.dumps(data))
    if reason is None:
        config.require_dispatch_guards(cwd, tmp_path / "home")
    else:
        with pytest.raises(config.AgyHookConfigError, match=reason):
            config.require_dispatch_guards(cwd, tmp_path / "home")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("unsafe", ["primary", "symlink"])
def test_install_refuses_non_dispatch_or_symlink(tmp_path, unsafe):
    cwd = tmp_path if unsafe == "primary" else dispatch_tree(tmp_path)
    if unsafe == "symlink":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (cwd / ".agents").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(config.AgyHookConfigError):
        config.install_worktree_guard(cwd)


@pytest.mark.usefixtures('configured_roots')
def test_install_does_not_reenable_guard(tmp_path):
    cwd = dispatch_tree(tmp_path)
    path = cwd / ".agents/hooks.json"
    data = write_guard(path)
    data[config.GUARD_NAME]["enabled"] = False
    path.write_text(json.dumps(data))
    config.install_worktree_guard(cwd)
    installed = json.loads(path.read_text())
    assert installed[config.GUARD_NAME] == data[config.GUARD_NAME]
    assert installed[config.PRIMARY_GUARD_NAME] == config.primary_guard_registration()
    assert config.check_hook_config((path,)).reason == "disabled"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("timeout", [None, 1, 9, True, "10", 10, 30])
def test_guard_timeout_floor(tmp_path, timeout):
    path = tmp_path / ".agents/hooks.json"
    data = write_guard(path)
    hook = data[config.GUARD_NAME]["PreToolUse"][0]["hooks"][0]
    if timeout is None:
        hook.pop("timeout")
    else:
        hook["timeout"] = timeout
    path.write_text(json.dumps(data))
    expected = (
        config.HookConfigResult("PASS", "guard_registered")
        if timeout in (10, 30)
        else config.HookConfigResult("REFUSE", "invalid_timeout")
    )
    assert config.check_hook_config((path,)) == expected


@pytest.mark.usefixtures('configured_roots')
def test_install_refuses_dotdot_escape_without_writing(tmp_path):
    cwd = dispatch_tree(tmp_path)
    primary = cwd.parents[3]
    other = primary / "other-worktree"
    other.mkdir()
    (other / ".git").write_bytes((cwd / ".git").read_bytes())
    hooks = other / ".agents/hooks.json"
    hooks.parent.mkdir()
    original = b'{"other-hook": {"Stop": []}}\n'
    hooks.write_bytes(original)
    escaped = cwd / "../../../../other-worktree"
    assert escaped.resolve(strict=True) == other
    with pytest.raises(config.AgyHookConfigError, match="install_requires_dispatch_worktree"):
        config.install_worktree_guard(escaped)
    assert hooks.read_bytes() == original
    assert list(hooks.parent.iterdir()) == [hooks]


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("component", ["workspace", "ancestor", "agents", "hooks"])
def test_install_refuses_each_symlink_component(tmp_path, component):
    cwd = dispatch_tree(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    original = b'{"other-hook": {"Stop": []}}\n'
    external = elsewhere / "hooks.json"
    external.write_bytes(original)
    if component == "workspace":
        alias = cwd.parent / "alias"
        alias.symlink_to(cwd, target_is_directory=True)
        cwd = alias
    elif component == "ancestor":
        alias = tmp_path / "primary-alias"
        alias.symlink_to(cwd.parents[3], target_is_directory=True)
        cwd = alias / cwd.relative_to(cwd.parents[3])
    elif component == "agents":
        (cwd / ".agents").symlink_to(elsewhere, target_is_directory=True)
    else:
        (cwd / ".agents").mkdir()
        (cwd / ".agents/hooks.json").symlink_to(external)
    with pytest.raises(config.AgyHookConfigError, match="unsafe_install_path"):
        config.install_worktree_guard(cwd)
    assert external.read_bytes() == original


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("interrupt", [False, True])
def test_install_atomic_publication_preserves_unrelated_bytes(tmp_path, monkeypatch, interrupt):
    cwd = dispatch_tree(tmp_path)
    hooks = cwd / ".agents/hooks.json"
    hooks.parent.mkdir()
    original = b'{\r\n  "user-hook" : { "Stop": [{"command" : "echo user"}] }\r\n}\r\n'
    hooks.write_bytes(original)
    replace = os.replace

    def publish(source, destination, **kwargs):
        assert hooks.read_bytes() == original
        assert kwargs["src_dir_fd"] == kwargs["dst_dir_fd"]
        assert len(list(hooks.parent.iterdir())) == 2
        if interrupt:
            raise OSError("synthetic interruption before replace")
        replace(source, destination, **kwargs)

    monkeypatch.setattr(config.os, "replace", publish)
    if interrupt:
        with pytest.raises(config.AgyHookConfigError, match="unsafe_install_path"):
            config.install_worktree_guard(cwd)
        assert hooks.read_bytes() == original
    else:
        config.install_worktree_guard(cwd)
        assert hooks.read_bytes().startswith(original[: original.rindex(b"}")])
        assert config.check_hook_config((hooks,)).passed
    assert list(hooks.parent.iterdir()) == [hooks]


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures('valid_hook_context')
def test_gate_and_cli(tmp_path, capsys):
    (tmp_path / "cwd").mkdir()
    paths = config.hook_locations(tmp_path / "cwd", tmp_path / "home")
    assert config.check_hook_config(()).reason == "missing_file"
    with pytest.raises(config.AgyHookConfigError, match="missing_file"):
        config.require_hook_config(tmp_path / "cwd", tmp_path / "home")
    assert config.main(["--cwd", str(tmp_path / "cwd"), "--home", str(tmp_path / "home")]) == 2
    assert capsys.readouterr().out == "REFUSE: missing_file\n"
    for path in paths:
        write_guard(path)
    config.require_hook_config(tmp_path / "cwd", tmp_path / "home")
    assert config.main(["--cwd", str(tmp_path / "cwd"), "--home", str(tmp_path / "home")]) == 0
    assert capsys.readouterr().out == "PASS: guard_registered\n"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures('valid_hook_context')
def test_scoped_home_must_be_absolute(tmp_path):
    with pytest.raises(config.AgyHookConfigError, match="relative_scoped_home"):
        config.require_hook_config(tmp_path, tmp_path / "home", Path("relative-home"))


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_review_provisioner_writes_absolute_guard_and_keeps_command_denial(tmp_path):
    import os

    from lu_machinery.agent_runtime.review_mcp import _populate_agy_review_home, agy_review_settings

    home = tmp_path / "attempt-home"
    home.mkdir(mode=0o700)
    token = tmp_path / "synthetic-token"
    token.write_text("synthetic")
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _populate_agy_review_home(
            fd, token, json.dumps({"mcpServers": {"sources": {"env": {"LU_REVIEW_ACCESS": "full"}}}}).encode()
        )
    finally:
        os.close(fd)
    path = home / ".gemini/config/hooks.json"
    assert config.check_hook_config((path,)).passed
    settings = json.loads((home / ".gemini/antigravity-cli/settings.json").read_text())
    assert settings == agy_review_settings("full")
    assert "command(*)" in settings["permissions"]["deny"]


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("access", ["isolated", "full"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_review_registration_pass_does_not_certify_hook_execution(tmp_path, access):
    from dataclasses import asdict

    from lu_machinery.agent_runtime.review_mcp import _populate_agy_review_home

    home = tmp_path / "attempt-home"
    home.mkdir(mode=0o700)
    token = tmp_path / "synthetic-token"
    token.write_text("synthetic")
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _populate_agy_review_home(
            fd, token, json.dumps({"mcpServers": {"sources": {"env": {"LU_REVIEW_ACCESS": access}}}}).encode()
        )
    finally:
        os.close(fd)

    result = config.check_hook_config(config.hook_locations(tmp_path / "workspace", tmp_path / "home", home))
    assert asdict(result) == {"status": "PASS", "reason": "guard_registered"}
    settings = json.loads((home / ".gemini/antigravity-cli/settings.json").read_text())
    assert settings["permissions"]["deny"][:2] == ["command(*)", "write_file(*)"]
