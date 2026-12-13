"""Exercise workspace deploy and Codex start's native hook check with a local app-server fake."""

import json
import os
import re
import shlex
import sys
from pathlib import Path

import pytest

from lu_machinery.agent_deploy import plan
from lu_machinery.agent_deploy.__main__ import main
from lu_machinery.agent_runtime.codex_hook_probe import CtoCodexRefused, cto_codex_args, verify_cto_codex
from lu_machinery.common.repo_root import machinery_path

_APP_SERVER = r'''
import hashlib
import json
import os
import re
import sys
from pathlib import Path

if sys.argv[1:] == ["login", "status"]:
    raise SystemExit(0)
assert sys.argv[-2:] == ["app-server", "--strict-config"]
home = Path(os.environ["CODEX_HOME"])
workspace = Path.cwd()
source = workspace / ".codex/hooks.json"
config_path = home / "config.toml"
state_path = home / "fake-hook-state.json"
state = json.loads(state_path.read_text()) if state_path.exists() else {}
inventory = []
for event, groups in json.loads(source.read_text())["hooks"].items():
    label = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
    for group_index, group in enumerate(groups):
        for hook_index, hook in enumerate(group["hooks"]):
            key = f"{source}:{label}:{group_index}:{hook_index}"
            identity = {"event_name": label, "hooks": [{"async": False, **hook}]}
            if "matcher" in group:
                identity["matcher"] = group["matcher"]
            canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            digest = hashlib.sha256(canonical.encode())
            current = "sha256:" + digest.hexdigest()
            trusted = state.get(key, {}).get("trusted_hash")
            inventory.append({
                "key": key, "eventName": event[0].lower() + event[1:], "source": "project",
                "sourcePath": str(source), "handlerType": "command", "async": False,
                "command": hook["command"], "matcher": group.get("matcher"), "timeoutSec": hook["timeout"],
                "additionalContextLimit": hook.get("additionalContextLimit"), "statusMessage": hook.get("statusMessage"),
                "currentHash": current, "enabled": True, "isManaged": False,
                "trustStatus": "trusted" if trusted == current else "modified" if trusted else "untrusted",
            })

# The start check permits inactive hooks from another source. Their hashes must never be written.
inventory.append({**inventory[0], "key": "other", "source": "user", "sourcePath": str(home / "hooks.json"),
                  "trustStatus": "untrusted"})
defect = os.environ.get("TEST_CODEX_INVENTORY_DEFECT")
if defect == "unexpected":
    inventory.append({**inventory[0], "command": "unexpected"})
elif defect == "key":
    inventory[0]["key"] = inventory[1]["key"]
elif defect == "hash":
    inventory[0]["currentHash"] = "sha256:" + ("f" * 64)
elif defect == "foreign-active":
    inventory[-1]["trustStatus"] = "trusted"

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialized":
        continue
    if method == "initialize":
        result = {"codexHome": str(home)}
    elif method == "hooks/list":
        assert request["params"]["cwds"] == [str(workspace)]
        for hook in inventory:
            if (state.get(hook["key"], {}).get("trusted_hash") == hook["currentHash"]
                    and hook["source"] == "project"):
                hook["trustStatus"] = "trusted"
        result = {"data": [{"cwd": str(workspace), "hooks": inventory, "errors": [], "warnings": []}]}
    elif method == "config/read":
        result = {"config": {
            "projects": {str(workspace): {"trust_level": "trusted"}},
            "features": {"hooks": True, "code_mode": True},
            "model_provider": "openai", "service_tier": "default",
            "chatgpt_base_url": "https://chatgpt.com/backend-api/",
        }}
        for flag, value in zip(sys.argv[1:-2:2], sys.argv[2:-2:2], strict=True):
            if flag == "-c":
                key, raw = value.split("=", 1)
                result["config"][key] = json.loads(raw)
    elif method == "account/read":
        result = {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True}
    elif method == "config/batchWrite":
        assert request["params"]["filePath"] == str(config_path)
        edit, = request["params"]["edits"]
        assert edit["keyPath"] == "hooks.state" and edit["mergeStrategy"] == "upsert"
        (home / "last-batch.json").write_text(json.dumps(edit["value"]))
        if defect == "write-status":
            result = {"status": "okOverridden", "filePath": str(config_path), "version": "fixture"}
        else:
            state.update(edit["value"])
            state_path.write_text(json.dumps(state))
            result = {"status": "ok", "filePath": str(config_path), "version": "fixture"}
    else:
        raise AssertionError(method)
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
'''


@pytest.fixture
def workspace_deploy(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sources = workspace / "agents_extensions/claude"
    sources.mkdir(parents=True)
    (workspace / plan.DESCRIPTOR).write_text(json.dumps({
        "providers": ["claude", "codex"], "codex_cto": True, "preserve": [],
        "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
    }))
    installed = plan.release_inputs()
    settings = {}
    for requirement in installed[1]["required_hooks"]["claude"][".claude/settings.json"]:
        settings.setdefault(requirement["path"][-1], []).append({**requirement["group"], "hooks": requirement["hooks"]})
    (sources / "settings.json").write_text(json.dumps({"hooks": settings}))
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.delenv("LEARN_UKRAINIAN_STATE_ROOT", raising=False)
    monkeypatch.setattr(plan, "hook_interpreter", lambda: Path(sys.executable))

    home = tmp_path / "home"
    default_home = home / ".codex"
    default_home.mkdir(parents=True, mode=0o700)
    bound_home = tmp_path / "selected-home"
    bound_home.mkdir(mode=0o700)
    config = bound_home / "config.toml"
    config.write_text("# temporary Codex config\n")
    bindings = tmp_path / "bindings.json"
    bindings.write_text(json.dumps({"schema_version": 1, "accounts": {
        "b-sub": {"codex_home": str(bound_home), "budget_usd": 200},
    }}))
    bindings.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(bindings))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    binary = tmp_path / "bin/codex"
    binary.parent.mkdir()
    binary.write_text(f"#!{sys.executable}\n{_APP_SERVER}")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.defpath}")

    wrapper = home / ".local/bin/lu-start-cto"
    wrapper.parent.mkdir(parents=True)
    template = machinery_path("lib/lu-start-cto.workspace.sh").read_text()

    def select(enabled):
        policy = {"REPO": str(workspace), "CODEX_ENABLED": str(int(enabled)), "CODEX_ACCOUNT": "b-sub"}
        wrapper.write_text(re.sub(r"@([A-Z_]+)@", lambda m: shlex.quote(policy.get(m[1], "fixture")), template))

    def deploy(*flags):
        monkeypatch.setattr(sys, "argv", ["agent_deploy", "--workspace", "--project-root", str(workspace), *flags])
        return main()

    def upgrade():
        outputs, inventory, _ = installed
        inventory["codex_cto_hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] += 1
        monkeypatch.setattr(plan, "release_inputs", lambda: (outputs, inventory, plan.digest(plan.encoded(inventory))))

    select(True)
    return workspace, bound_home, default_home, binary, select, deploy, upgrade


def test_plain_install_refresh_retrusts_a_changed_release_hook(workspace_deploy, monkeypatch):
    """Defect class: release refresh strands an enabled CTO when a deployed hook hash changes."""
    workspace, home, default_home, binary, select, deploy, upgrade = workspace_deploy
    state_path = home / "fake-hook-state.json"
    last_batch = home / "last-batch.json"
    select(False)
    assert deploy() == 0
    with monkeypatch.context() as launcher:
        launcher.setenv("CODEX_HOME", str(home))
        with pytest.raises(CtoCodexRefused, match="cto-codex-hook-untrusted"):
            verify_cto_codex(str(binary), workspace, cto_codex_args())
    select(True)
    assert deploy() == 0
    initial = json.loads(state_path.read_text())
    assert len(initial) == 8
    assert all(key.startswith(f"{workspace}/.codex/hooks.json:") for key in initial)
    upgrade()
    assert deploy() == 0
    updated = json.loads(state_path.read_text())
    key = f"{workspace}/.codex/hooks.json:pre_tool_use:0:0"
    assert initial.keys() == updated.keys()
    assert {name for name in initial if initial[name] != updated[name]} == {key}
    assert json.loads(last_batch.read_text()) == {key: updated[key]}
    with monkeypatch.context() as launcher:
        launcher.setenv("CODEX_HOME", str(home))
        verify_cto_codex(str(binary), workspace, cto_codex_args())
    last_batch.unlink()
    assert deploy("--check", "--require-codex-cto") == 0
    assert deploy("--require-codex-cto") == 0
    assert not last_batch.exists()
    assert list(default_home.iterdir()) == []


@pytest.mark.parametrize(("defect", "refusal"), [
    ("unexpected", "cto-codex-hooks-incomplete"),
    ("key", "cto-codex-hook-identity-mismatch"),
    ("hash", "cto-codex-hook-identity-mismatch"),
    ("foreign-active", "cto-codex-extra-hook"),
    ("unsafe-config", "cto-codex-hook-trust-config-unsafe"),
    ("write-status", "cto-codex-hook-trust-write-failed"),
])
def test_deploy_refuses_unverified_codex_trust(workspace_deploy, monkeypatch, capsys, defect, refusal):
    """Defect class: unverified discovery, destination or write results are admitted as deployed trust."""
    _, home, default_home, _, _, deploy, _ = workspace_deploy
    monkeypatch.setenv("TEST_CODEX_INVENTORY_DEFECT", defect)
    if defect == "unsafe-config":
        config = home / "config.toml"
        config.unlink()
        target = default_home / "config.toml"
        target.write_text("# unrelated config\n")
        config.symlink_to(target)
    assert deploy("--require-codex-cto") == 1
    output = capsys.readouterr()
    assert refusal in output.err
    assert "deployed" not in output.out
    assert (home / "last-batch.json").exists() is (defect == "write-status")
    assert not (home / "fake-hook-state.json").exists()
    if defect == "unsafe-config":
        assert target.read_text() == "# unrelated config\n"


def test_deploy_with_disabled_selector_writes_no_codex_home(workspace_deploy, monkeypatch):
    """Defect class: rendering a workspace without live Codex opt-in changes an account's trust."""
    _, home, default_home, _, select, deploy, _ = workspace_deploy
    select(False)
    monkeypatch.setenv("CODEX_HOME", str(default_home))
    assert deploy() == 0
    assert deploy("--check", "--require-codex-cto") == 0
    assert list(default_home.iterdir()) == []
    assert sorted(p.name for p in home.iterdir()) == ["config.toml"]
