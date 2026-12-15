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
from tests.lib.test_start_cto_wrappers import _workspace_start_host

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
    "CTO_CODEX_LAUNCHER_UNAVAILABLE", "CTO_CODEX_OPT_IN_REQUIRED",
    "CTO_PROVIDER_PREFLIGHT_REFUSED", "CTO_PROVIDER_PREFLIGHT_UNAVAILABLE",
    "CTO_ROLLOVER_WRONG_DESTINATION",
}
_LAUNCH_CONTEXT_ONLY = {
    "CTO_PROVIDER_ARGUMENT_INVALID", "CTO_CODEX_CLAUDE_ACCOUNT_CONFLICT",
    "CTO_PROVIDER_INTENT_INVALID", "CTO_PROVIDER_INTENT_UNAVAILABLE",
    "CTO_SUPERVISOR_PROVIDER_MISMATCH", "CTO_PROVIDER_PREFLIGHT_CHANGED",
}


def test_census_fails_for_uncovered_start_refusal():
    source = ast.parse(machinery_path("agent_runtime/codex_hook_probe.py").read_text())
    codex = {
        node.args[0].value for node in ast.walk(source)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "CtoCodexRefused"
    }
    workspace = set(re.findall(r"\bCTO_[A-Z_]+\b", _WORKSPACE_START.read_text()))
    workspace -= {"CTO_LAUNCHER_ROLLOVER_RECEIPT", "CTO_START_EXPECTED_RECEIPT"}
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


_WRONG = '{"status": "blocked", "error_code": "CTO_ROLLOVER_WRONG_DESTINATION"}'
_RECEIPT = "a" * 64


@pytest.mark.parametrize(("provider", "destination"), [("claude", "Codex"), ("codex", "Claude")])
@pytest.mark.parametrize(("payload", "status", "case"), [
    (_WRONG, 2, "wrong"),
    (json.dumps({"status": "directed", "cto_receipt": _RECEIPT}), 0, "matching"),
    ('{"status":"blocked","error_code":"CTO_PRIVATE"}', 2, "unknown"),
    (_WRONG + " private", 2, "malformed"),
    (_WRONG + _WRONG, 2, "multiple"),
    (_WRONG.replace("{", '{"status":"none",'), 2, "duplicate"),
    (_WRONG, 1, "failed"),
    (_WRONG, 0, "inconsistent"),
    ('"private"', 0, "invalid-success"),
])
def test_directed_handoff_diagnostics_do_not_leak_or_change_admission(
    tmp_path, monkeypatch, capsys, provider, destination, payload, status, case,
):
    wrapper, env, config = _workspace_start_host(
        tmp_path, 'printf "%s" "$CTO_START_EXPECTED_RECEIPT" > "$HOME/launched"', codex_enabled="1",
    )
    saved = config / "claude-account"
    saved.write_text("a\n")
    initial = {path.name: path.read_bytes() for path in config.iterdir()}
    home = Path(env["HOME"])
    installed = home / ".local/bin/lu-start-cto"
    installed.parent.mkdir(parents=True)
    wrapper.rename(installed)
    fake = tmp_path / "bin/detector"
    fake.write_text(
        "#!/bin/bash\n"
        'echo "CTO_PRIVATE: private" >&2\n'
        f"printf '%s\\n' {shlex.quote(payload)}\nexit {status}\n"
    )
    fake.chmod(0o700)
    tmux = tmp_path / "bin/tmux"
    tmux.write_text("#!/bin/sh\nexit 1\n")
    tmux.chmod(0o700)
    env["LU_PYTHON"] = str(fake)
    for key in ("HOME", "PATH", "LU_PYTHON"):
        monkeypatch.setenv(key, env[key])

    call = probe._call

    def isolated_call(root, function, *args):
        if function in {"probe_codex", "probe_claude_weekly"}:
            return subprocess.CompletedProcess([], 0, "50\n", "")
        return call(root, function, *args)

    monkeypatch.setattr(probe, "_call", isolated_call)
    matching = case == "matching"
    detail = f"A CTO handoff to {destination} is pending. Complete that designated handoff first."
    refusal = "CTO_PROVIDER_PREFLIGHT_REFUSED"
    wrong = "CTO_ROLLOVER_WRONG_DESTINATION"
    assert probe.main(["--provider", provider]) == (0 if matching else 3)
    output = capsys.readouterr()
    assert output.err == "" and "private" not in output.out and _RECEIPT not in output.out
    verdict = json.loads(output.out)
    assert verdict["ready"] is matching
    assert [check for check in verdict["checks"] if check["code"] in {refusal, wrong}] == [{
        "code": wrong if case == "wrong" else refusal, "ok": matching,
        "detail": detail if case == "wrong" else "Passed." if matching else "Refused by the shared start check.",
    }]
    assert {path.name: path.read_bytes() for path in config.iterdir()} == initial
    assert not (home / "launched").exists()

    result = subprocess.run([str(installed), "--provider", provider, "--here"], env=env,
                            capture_output=True, text=True, timeout=20)
    assert result.stdout == ""
    if matching:
        assert (result.returncode, result.stderr) == (0, "")
        assert (home / "launched").read_text() == _RECEIPT
        assert (config / "cto-provider").read_text().strip() == provider
    else:
        assert result.returncode == 4
        assert result.stderr == (f"{wrong}: {detail}\n" if case == "wrong" else "") + refusal + "\n"
        assert not (home / "launched").exists()
        assert {path.name: path.read_bytes() for path in config.iterdir()} == {**initial, "start.lock": b""}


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


@pytest.mark.parametrize(("provider", "status", "code", "ok"), [
    ("codex", "resumed", "CTO_PROVIDER_PREFLIGHT_REFUSED", False),
    ("claude", "resumed", "CTO_PROVIDER_PREFLIGHT_REFUSED", True),
    ("codex", None, "CTO_PROVIDER_PREFLIGHT_UNAVAILABLE", False),
])
def test_shared_rollover_gate_preserves_provider_status_rules(tmp_path, monkeypatch, provider, status, code, ok):
    fake_python = tmp_path / "checkout-python"
    if status is not None:
        fake_python.write_text(f"#!/bin/bash\n [ \"$1 $2\" = '-I -B' ] || exit 4\n echo '{{\"status\":\"{status}\"}}'\n")
        fake_python.chmod(0o700)
    monkeypatch.setenv("LU_PYTHON", str(fake_python))
    result = probe._check(tmp_path, "CTO_PROVIDER_PREFLIGHT_REFUSED", "cto_start_rollover", provider, "-B")
    assert (result["code"], result["ok"]) == (code, ok)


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


def test_directed_admission_preserves_only_the_typed_refusal(tmp_path):
    """A refused starter must keep its reason without forwarding private stderr to the CTO."""
    start = probe.DirectedStart(
        tmp_path, ("/bin/sh", "-c", "echo 'Error: CTO_ROLLOVER_PAUSED: private detail' >&2; exit 4"),
        {}, "signature", "scope",
    )
    with pytest.raises(ValueError, match=r"^CTO_ROLLOVER_PAUSED$"):
        start.preflight()
