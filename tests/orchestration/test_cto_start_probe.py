"""Fixture-only tests for start refusal coverage and the probe's public verdict."""
import ast
import json
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration import cto_start_probe as probe
from lu_machinery.session_supervisor import cto_start_policy

_WORKSPACE_START = machinery_path("lib/lu-start-cto.workspace.sh")
_CODEX_CODES = {
    "cto-codex-account-unverified", "cto-codex-auth-conflict", "cto-codex-config-conflict",
    "cto-codex-config-mismatch", "cto-codex-executable-unverified", "cto-codex-extra-hook",
    "cto-codex-home-conflict", "cto-codex-home-unavailable", "cto-codex-hook-discovery-invalid",
    "cto-codex-hook-untrusted", "cto-codex-hooks-incomplete", "cto-codex-inventory-invalid",
    "cto-codex-inventory-unavailable", "cto-codex-inventory-write-incomplete",
    "cto-codex-provider-endpoint-conflict", "cto-codex-workspace-untrusted",
}
_DEPLOY_ONLY_CODEX_CODES = {
    "cto-codex-hook-identity-mismatch", "cto-codex-hook-trust-config-unsafe",
    "cto-codex-hook-trust-write-failed",
}
_WORKSPACE_CODES = {
    "CTO_CODEX_LAUNCHER_UNAVAILABLE", "CTO_CODEX_OPT_IN_REQUIRED", "CTO_GROK_LAUNCHER_UNAVAILABLE",
}
_LAUNCH_CONTEXT_ONLY = {
    "CTO_PROVIDER_ARGUMENT_INVALID", "CTO_ACCOUNT_INVALID",
}


def test_census_fails_for_uncovered_start_refusal():
    source = ast.parse(machinery_path("agent_runtime/codex_hook_probe.py").read_text())
    codex = {
        node.args[0].value for node in ast.walk(source)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "CtoCodexRefused"
    }
    workspace = set(re.findall(r"\bCTO_[A-Z_]+\b", _WORKSPACE_START.read_text()))
    assert codex == _CODEX_CODES | _DEPLOY_ONLY_CODEX_CODES
    assert workspace == _WORKSPACE_CODES | _LAUNCH_CONTEXT_ONLY
    assert 'launcher_error "Claude weekly usage is ' in machinery_path("lib/launcher_core.sh").read_text()


@pytest.mark.parametrize("code", sorted(_CODEX_CODES | _WORKSPACE_CODES))
def test_json_preserves_each_applicable_start_refusal(tmp_path, monkeypatch, capsys, code):
    def refused(*_args):
        return subprocess.CompletedProcess([], 3, "", code + "\n")

    monkeypatch.setattr(probe, "_call", refused)
    monkeypatch.setattr(probe, "probe", lambda *_args: [probe._check(tmp_path, "fallback", "fake")])
    result = probe.main(["--provider", "codex", "--format", "json"])
    assert result == 3
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["provider"] == "codex" and verdict["ready"] is False
    assert verdict["checks"] == [{"code": code, "ok": False, "detail": "Refused by the shared start check."}]
    assert verdict["release"] and verdict["checked_at"]


def test_rendered_wrapper_requires_a_physical_file_and_preserves_literal_account_paths(tmp_path):
    source = _WORKSPACE_START.read_text()
    account_dir = tmp_path / "account with spaces"
    source = re.sub(r"@([A-Z_]+)@", lambda match: shlex.quote(str(account_dir))
                    if match[1] == "ACCOUNT_A" else "fixture", source)
    wrapper = tmp_path / "lu-start-cto"
    wrapper.write_text(source)
    assert cto_start_policy(wrapper)["ACCOUNT_A"] == str(account_dir)
    assert sorted(tmp_path.iterdir()) == [wrapper]
    link = tmp_path / "linked-start"
    link.symlink_to(wrapper)
    with pytest.raises(OSError):
        cto_start_policy(link)
    wrapper.write_text(source.replace("return 4", "return 0", 1))
    with pytest.raises(ValueError, match="unsupported provider-aware workspace template"):
        cto_start_policy(wrapper)


@pytest.mark.parametrize("case", [
    "physical", "symlink", "linked-parent", "noncanonical", "missing", "nonexecutable", "directory",
    "os-error", "runtime-error",
])
def test_claude_readiness_requires_a_physical_executable_launcher(tmp_path, monkeypatch, capsys, case):
    root = tmp_path.resolve()
    package = root / "package"
    package.mkdir()
    launcher = package / "start-claude-cto.sh"
    launcher.touch(mode=0o700)
    configured = str(launcher)
    if case == "symlink":
        link = root / launcher.name
        link.symlink_to(launcher)
        configured = str(link)
    elif case == "linked-parent":
        link = root / "linked"
        link.symlink_to(package, target_is_directory=True)
        configured = str(link / launcher.name)
    elif case == "noncanonical":
        configured = f"{package}/./{launcher.name}"
    elif case == "missing":
        configured = str(root / "absent")
    elif case == "nonexecutable":
        launcher.chmod(0o600)
    elif case == "directory":
        configured = str(package)
    elif case in {"os-error", "runtime-error"}:
        resolve = Path.resolve

        def fail_launcher_resolution(path, strict=False):
            if path == launcher and strict:
                raise OSError if case == "os-error" else RuntimeError
            return resolve(path, strict=strict)

        monkeypatch.setattr(Path, "resolve", fail_launcher_resolution)

    policy = {"REPO": str(root), "CFG": str(root), "CODEX_ENABLED": "0", "LAUNCHER": configured,
              "ACCOUNT_A": str(root / "account")}
    monkeypatch.setattr(probe, "cto_start_policy", lambda _wrapper: policy)

    def passed(_root, function, *_args):
        return subprocess.CompletedProcess([], 0, "a\n" if function == "cto_start_saved_account" else "50\n", "")

    monkeypatch.setattr(probe, "_call", passed)
    expected = case == "physical"
    result = probe.main(["--provider", "claude"])
    verdict = json.loads(capsys.readouterr().out)
    assert {check["code"]: check["ok"] for check in verdict["checks"]} == {
        "cto-role-readable": True, "claude-launcher": expected, "claude-account": True, "claude-weekly-usage": True,
    }
    assert verdict["ready"] is expected
    assert result == (0 if expected else 3)


def test_usage_error_and_ready_exit_are_distinct(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        probe.main(["--provider", "unsupported"])
    assert exc.value.code == 2
    capsys.readouterr()
    code = "claude-weekly-usage"
    monkeypatch.setattr(probe, "_call", lambda *_args: subprocess.CompletedProcess([], 0, "50\n", ""))
    monkeypatch.setattr(probe, "probe", lambda *_args: [probe._check(tmp_path, code, "fake")])
    assert probe.main(["--provider", "claude"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"] == [{"code": code, "ok": True, "detail": "Weekly usage 50%."}]


@pytest.mark.parametrize(("usage", "detail"), [
    ("99", "The Claude weekly usage stop refused launch."),
    ("unknown", "Weekly usage unknown. The launcher can start with a warning."),
])
def test_claude_weekly_stop_or_missing_usage_prevents_ready(tmp_path, monkeypatch, usage, detail):
    fake_python = tmp_path / "checkout-python"
    fake_python.write_text(f"#!/bin/bash\n [ \"$1 $2\" = '-I -B' ] || exit 4\n echo {shlex.quote(usage)}\n")
    fake_python.chmod(0o700)
    monkeypatch.setenv("LU_PYTHON", str(fake_python))
    monkeypatch.delenv("LU_CLAUDE_CAP_OVERRIDE", raising=False)
    result = probe._check(tmp_path, "claude-weekly-usage", "probe_claude_weekly", str(tmp_path))
    assert result == {"code": "claude-weekly-usage", "ok": False, "detail": detail}


def test_grok_probe_refuses_unopened_and_succeeds_when_opened(tmp_path, monkeypatch, capsys):
    """Defect class: probe silently admits unopened Grok 5 or fails once observed_name and login exist (AC-01, AC-03)."""
    import os
    import sys

    root = (tmp_path / "workspace").resolve()
    cfg = (tmp_path / "cfg").resolve()
    grok_home = (tmp_path / "grok-home").resolve()
    bin_dir = (tmp_path / "bin").resolve()
    for directory in (root, cfg, grok_home, bin_dir):
        directory.mkdir()
    (cfg / "CTO-ROLE-PROMPT.txt").write_text("role\n", encoding="utf-8")
    (grok_home / "auth.json").write_text('{"default": {"key": "stub"}}\n', encoding="utf-8")
    fake_grok = bin_dir / "grok"
    fake_grok.write_text("#!/bin/sh\necho 'grok 1.0.122 (6601fc1d2a9d) [stable]'\n", encoding="utf-8")
    fake_grok.chmod(0o700)

    policy = {"REPO": str(root), "CFG": str(cfg), "CODEX_ENABLED": "0",
              "LAUNCHER": str(machinery_path("start-claude-cto.sh")), "ACCOUNT_A": str(cfg)}
    monkeypatch.setattr(probe, "cto_start_policy", lambda _wrapper: policy)
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.defpath}")

    # Default catalog has models.xai-grok5.observed_name: null -> refuses with one clear sentence.
    assert probe.main(["--provider", "grok"]) == 3
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["provider"] == "grok" and verdict["ready"] is False
    unopened = [c for c in verdict["checks"] if c["code"] == "CTO_GROK_UNOPENED"]
    assert len(unopened) == 1
    assert "models.xai-grok5.observed_name" in unopened[0]["detail"]
    assert "docs/runbooks/grok-5.md" in unopened[0]["detail"]

    # Opening observed_name without trusting the workspace refuses with CTO_GROK_WORKSPACE_UNTRUSTED.
    override_dir = tmp_path / "override-cfg"
    override_dir.mkdir()
    (override_dir / "model_catalog.yaml").write_text(
        "models:\n  xai-grok5:\n    observed_name:\n      selector: grok-5\n      reported: grok-5-build\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LU_CONFIG_DIR", str(override_dir))
    assert probe.main(["--provider", "grok"]) == 3
    untrusted = json.loads(capsys.readouterr().out)
    assert untrusted["ready"] is False
    assert any(c["code"] == "CTO_GROK_WORKSPACE_UNTRUSTED" for c in untrusted["checks"])

    # Recording folder trust in GROK_HOME/trusted_folders.toml makes the read-only probe pass.
    (grok_home / "trusted_folders.toml").write_text(
        f'[folders.{json.dumps(str(root))}]\ntrusted = true\ndecided_at = 1798877069\n',
        encoding="utf-8",
    )
    assert probe.main(["--provider", "grok"]) == 0
    ready = json.loads(capsys.readouterr().out)
    assert ready["provider"] == "grok" and ready["ready"] is True
    assert {c["code"]: c["ok"] for c in ready["checks"]} == {
        "CTO_GROK_LAUNCHER_UNAVAILABLE": True,
        "cto-grok-native": True,
        "cto-role-readable": True,
    }
