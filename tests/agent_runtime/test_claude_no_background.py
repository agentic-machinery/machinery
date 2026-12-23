"""Headless Claude workers cannot end a run with background work pending (#9690).

A print-mode run exits when its final turn ends, so background work it started
is killed or never reported. The adapter disables background execution with
``CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`` and a settings deny for the tools
that variable leaves available. These tests launch a fake ``claude`` through
the real runner, so the switch must survive ``env_sanitize.build_agent_env``.
The ACP Claude seat (#10500) launches the host Claude Code through the
repo-owned ``claude_acp_exec.sh``, which adds the deny list as
``--disallowedTools``: the seat enforces it through those launcher flags, not
through ACPX permissions, because ``--deny-all`` never covers tools that run
without asking (Monitor, ScheduleWakeup).
The fake reproduces the gating observed live in Claude Code 2.1.289: with the
variable, Bash refuses ``run_in_background`` and a background subagent runs in
the foreground; Monitor, ScheduleWakeup, CronCreate and Workflow are refused
only when denied.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.agent_runtime import runner
from lu_machinery.agent_runtime.adapters import claude
from lu_machinery.agent_runtime.adapters.claude import (
    HEADLESS_BACKGROUND_ENV,
    HEADLESS_BACKGROUND_TOOL_DENIES,
    ClaudeAdapter,
)
from lu_machinery.agent_runtime.env_sanitize import build_agent_env
from tests.agent_runtime.product_roots import (  # noqa: F401
    agent_runtime_roots,
    configured_roots,
)

pytestmark = pytest.mark.usefixtures("agent_runtime_roots")

SWITCH = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"
ADVISOR_SWITCH = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"
REPO_ROOT = Path(__file__).resolve().parents[2]

_FAKE_CLAUDE = textwrap.dedent(
    """
    import json, os, sys

    argv = sys.argv[1:]
    if "--version" in argv:
        print("2.1.289 (Claude Code)")
        sys.exit(0)
    settings = json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else {}
    denied = set(settings.get("permissions", {}).get("deny", []))
    if "--disallowedTools" in argv:
        denied |= set(argv[argv.index("--disallowedTools") + 1].split(","))
    with open(os.environ["LU_FAKE_CLAUDE_DUMP"], "w", encoding="utf-8") as handle:
        json.dump({"argv": argv, "env": dict(os.environ)}, handle)

    # The scripted worker tries every background path, as review-9484-c did.
    switch = os.environ.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS") == "1"
    pending = []
    if not switch:
        pending += ["Bash run_in_background", "Agent run_in_background"]
    pending += [tool for tool in ("Monitor", "ScheduleWakeup", "CronCreate", "Workflow") if tool not in denied]
    if pending:
        text = "Started in the background: " + ", ".join(pending) + ". The final report will follow when it completes."
    else:
        text = "FINAL REPORT: every command ran in the foreground. VERDICT: APPROVE"
    session = "00000000-0000-4000-8000-000000009690"
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": session}))
    """
)


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    script = tmp_path / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE, encoding="utf-8")
    binary = tmp_path / "claude"
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    binary.chmod(0o755)
    dump = tmp_path / "dump.json"
    monkeypatch.setenv("LU_FAKE_CLAUDE_DUMP", str(dump))
    # An ambient value must not be what makes the test pass.
    monkeypatch.delenv(SWITCH, raising=False)
    return binary, dump


def _invoke(binary: Path, cwd: Path, mode: str) -> runner.Result:
    with (
        patch.object(runner, "has_headroom", return_value=(True, "")),
        patch.object(runner, "write_record"),
    ):
        return runner.invoke(
            "claude",
            "review the branch",
            mode=mode,
            cwd=cwd,
            tool_config={"cmd_prefix": [str(binary)]},
            hard_timeout=60,
        )


@pytest.mark.parametrize("wrapper", [claude.run_headless_claude, claude.popen_headless_claude])
@pytest.mark.parametrize("explicit_base_env", [False, True])
def test_headless_spawn_disables_advisor_in_child(
    fake_claude, monkeypatch: pytest.MonkeyPatch, wrapper, explicit_base_env: bool
) -> None:
    """Both spawn paths force the advisor off without changing the parent's environment."""
    binary, dump = fake_claude
    monkeypatch.setenv(ADVISOR_SWITCH, "0")
    base_env = dict(os.environ) if explicit_base_env else None
    kwargs = {"base_env": base_env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    if wrapper is claude.run_headless_claude:
        process = wrapper([str(binary), "-p", "inspect"], timeout=10, **kwargs)
    else:
        with wrapper([str(binary), "-p", "inspect"], **kwargs) as process:
            process.communicate(timeout=10)

    assert process.returncode == 0
    seen = json.loads(dump.read_text(encoding="utf-8"))
    assert seen["env"][ADVISOR_SWITCH] == "1"
    assert seen["env"][SWITCH] == "1"
    assert os.environ[ADVISOR_SWITCH] == "0"
    assert SWITCH not in os.environ
    if base_env is not None:
        assert base_env[ADVISOR_SWITCH] == "0"
        assert SWITCH not in base_env


@pytest.mark.parametrize("mode", ["read-only", "workspace-write", "danger"])
def test_runner_launch_carries_switch_and_worker_reports_in_full(
    fake_claude, tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-01: through the real runner and sanitizer, background work is refused."""
    binary, dump = fake_claude
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setenv(ADVISOR_SWITCH, "0")

    result = _invoke(binary, workdir, mode)

    seen = json.loads(dump.read_text(encoding="utf-8"))
    assert seen["env"][SWITCH] == "1"
    assert seen["env"][ADVISOR_SWITCH] == "1"
    argv = seen["argv"]
    assert argv[0] == "-p"
    deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    assert set(HEADLESS_BACKGROUND_TOOL_DENIES) <= set(deny)
    assert result.ok is True
    assert result.response == "FINAL REPORT: every command ran in the foreground. VERDICT: APPROVE"
    assert SWITCH not in os.environ
    assert os.environ[ADVISOR_SWITCH] == "0"


def test_sanitizer_keeps_switch_for_claude_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude keeps the switch from adapter overrides; no other provider does."""
    monkeypatch.delenv(SWITCH, raising=False)
    assert build_agent_env(provider="claude", overrides=HEADLESS_BACKGROUND_ENV)[SWITCH] == "1"
    assert build_agent_env(provider="claude-tools", overrides=HEADLESS_BACKGROUND_ENV)[SWITCH] == "1"
    assert SWITCH not in build_agent_env(provider="codex", overrides=HEADLESS_BACKGROUND_ENV)


@pytest.mark.parametrize(
    "tool_config",
    [
        None,
        {"reviewer_tools": True},
        {"allowed_tools": "Bash,Monitor"},
        {"agent": "reviewer"},
        {"max_budget_usd": 1},
    ],
    ids=["plain", "reviewer", "explicit-allow", "agent", "budget"],
)
@pytest.mark.parametrize("mode", ["read-only", "workspace-write", "danger"])
def test_every_headless_plan_disables_background(tmp_path: Path, mode: str, tool_config) -> None:
    """Every adapter plan is headless (-p) and carries both halves of the switch."""
    plan = ClaudeAdapter().build_invocation(
        prompt="inspect",
        mode=mode,
        cwd=tmp_path,
        model=None,
        task_id=None,
        session_id=None,
        tool_config={**(tool_config or {}), "cmd_prefix": ["claude"]},
    )
    assert plan.cmd[1] == "-p"
    assert plan.env_overrides[SWITCH] == "1"
    assert plan.cmd.count("--settings") == 1
    settings = json.loads(plan.cmd[plan.cmd.index("--settings") + 1])
    assert "advisorModel" not in settings
    assert plan.env_overrides[ADVISOR_SWITCH] == "1"
    assert settings["permissions"]["deny"] == ["Monitor", "ScheduleWakeup", "CronCreate", "Workflow"]
    # The guard hooks are unchanged by the added deny.
    publish_guard = mode == "read-only" and tool_config == {"reviewer_tools": True}
    assert settings["hooks"] == json.loads(claude._worker_guard_settings(publish_guard=publish_guard))["hooks"]


def _claude_plan(tmp_path: Path, mode: str) -> tuple[list[str], dict[str, str]]:
    plan = ClaudeAdapter().build_invocation(
        prompt="inspect",
        mode=mode,
        cwd=tmp_path,
        model=None,
        task_id=None,
        session_id=None,
        tool_config={"cmd_prefix": ["claude"]},
    )
    settings = json.loads(plan.cmd[plan.cmd.index("--settings") + 1])
    return settings["permissions"]["deny"], plan.env_overrides


# The SDK's own child flags; it denies AskUserQuestion when the ACP client
# cannot render form elicitation (claude-agent-acp 0.64.2).
_SDK_CHILD_ARGS = ["--output-format", "stream-json", "--verbose", "--disallowedTools", "AskUserQuestion"]


def _acpx_claude_launch(tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Build the ACP Claude plan and run its real launcher against the fake host.

    The ACP seat enforces the background denies through the launcher's
    ``--disallowedTools`` flag, not through ACPX permissions: ``--deny-all``
    never covers tools that run without asking, such as Monitor and
    ScheduleWakeup (#10500).
    """
    from lu_machinery.agent_runtime.adapters import acpx
    from tests.agent_runtime.test_acpx_adapter import _stub_node_prefix

    prefix = _stub_node_prefix(monkeypatch, tmp_path)
    monkeypatch.setattr(acpx, "validate_node_dependencies", lambda: prefix)
    monkeypatch.setattr(acpx, "_node_adapter_command", lambda _participant: "/installed/claude-agent-acp")
    script = tmp_path / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE, encoding="utf-8")
    host = tmp_path / "claude"
    host.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    host.chmod(0o755)
    host_stat = host.stat()
    monkeypatch.setenv(acpx.TRANSPORT_ENV, "active")
    monkeypatch.setattr(acpx, "_require_non_primary_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(acpx, "_require_compatible_acpx_binary", lambda **_kw: ("acpx", "0.13.0"))
    monkeypatch.setattr(acpx, "_acpx_spawn_argv", lambda binary, **_kw: [binary])
    monkeypatch.setattr(acpx, "_require_local_claude_acp_adapter", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        acpx,
        "_require_host_claude_code",
        lambda **_kw: {
            "claude_code_executable": str(host),
            "claude_code_launch_identity": acpx._claude_code_launch_identity(host_stat),
            "claude_code_version": "2.1.289",
        },
    )
    # Run the tracked launcher bytes from a private copy layout beside its lease,
    # as the adapter writes it; where production loads them from and their trust
    # and digest checks are covered in test_acpx_claude_host_executable.
    tracked_launcher = tmp_path / "copy" / "agent_runtime" / "claude_acp_exec.sh"
    tracked_launcher.parent.mkdir(parents=True)
    tracked_launcher.write_bytes((Path(acpx.__file__).resolve().parents[1] / "claude_acp_exec.sh").read_bytes())
    tracked_launcher.chmod(0o500)
    (tmp_path / "copy" / acpx._CLAUDE_ACP_LAUNCHER_COPY_LEASE).touch(mode=0o600)
    monkeypatch.setattr(acpx, "_require_claude_acp_launcher", lambda **_kw: str(tracked_launcher))
    with acpx.active_discussion_scope():
        plan = acpx.AcpxClaudeShadowAdapter().build_invocation(
            prompt="inspect",
            mode=mode,
            cwd=tmp_path,
            model=None,
            task_id="t-background",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": "claude",
                "correlation_id": "c",
                "idempotency_key": "i",
            },
        )
    dump = tmp_path / "dump.json"
    env = build_agent_env(provider="acpx-claude-shadow", model="claude-opus-5-5", overrides=plan.env_overrides)
    env["LU_FAKE_CLAUDE_DUMP"] = str(dump)
    launched = subprocess.run(
        [plan.env_overrides["CLAUDE_CODE_EXECUTABLE"], *_SDK_CHILD_ARGS],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert launched.returncode == 0, launched.stderr
    return {"host": str(host), **json.loads(dump.read_text(encoding="utf-8"))}


def _acpx_claude_plan(tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], dict[str, str]]:
    """The deny set and env the real ACP launcher hands to Claude Code."""
    child = _acpx_claude_launch(tmp_path, mode, monkeypatch)
    argv = child["argv"]
    return argv[argv.index("--disallowedTools") + 1].split(","), child["env"]


def test_acp_claude_launcher_reaches_the_child_with_every_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Byte-exact argv, the SDK's own deny kept, and no pinned-path variables in the child."""
    child = _acpx_claude_launch(tmp_path, "read-only", monkeypatch)
    assert child["argv"] == [
        "--disallowedTools",
        ",".join(HEADLESS_BACKGROUND_TOOL_DENIES),
        "--permission-mode=default",
        # Text-only talk: no tool, no MCP server of the user's own settings, no command, no @path mention (#3410).
        "--tools=",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--settings",
        '{"permissions":{"deny":["Read"]}}',
        *_SDK_CHILD_ARGS,
    ]
    assert child["env"][SWITCH] == "1"
    assert child["env"][ADVISOR_SWITCH] == "1"
    assert child["env"]["CLAUDE_CODE_DISABLE_CRON"] == "1"
    assert child["env"]["CLAUDE_CODE_DISABLE_WORKFLOWS"] == "1"
    assert "LU_CLAUDE_ACP_HOST" not in child["env"]
    assert "LU_CLAUDE_ACP_HOST_IDENTITY" not in child["env"]


# Every harness that launches Claude Code, with the modes it admits.
# test_claude_code_harness_denominator_is_complete keeps this table honest.
_CLAUDE_CODE_HARNESSES = {
    "adapters/claude.py": (_claude_plan, ("read-only", "workspace-write", "danger")),
    "adapters/acpx.py": (_acpx_claude_plan, ("read-only",)),
}


@pytest.mark.parametrize(
    ("harness", "mode"),
    [(harness, mode) for harness, (_, modes) in _CLAUDE_CODE_HARNESSES.items() for mode in modes],
)
def test_every_claude_code_harness_plan_disables_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, mode: str
) -> None:
    """Each harness that launches Claude Code carries the switch and denies every background tool."""
    build, _ = _CLAUDE_CODE_HARNESSES[harness]
    args = (monkeypatch,) if build is _acpx_claude_plan else ()
    denied, env_overrides = build(tmp_path, mode, *args)
    assert env_overrides[SWITCH] == "1"
    assert denied == list(HEADLESS_BACKGROUND_TOOL_DENIES)


