"""The ACP Claude seat pins and version-gates the host Claude Code (#10500)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime.adapters import acpx as acpx_module
from lu_machinery.agent_runtime.adapters import claude as claude_module
from lu_machinery.agent_runtime.adapters.acpx import (
    AcpxClaudeShadowAdapter,
    AcpxShadowRefusalError,
    ClaudeCodeExecutableRefusal,
)
from lu_machinery.agent_runtime.adapters.base import InvocationPlan
from lu_machinery.agent_runtime.env_sanitize import build_agent_env
from tests.agent_runtime import test_acpx_adapter as _acpx_tests
from tests.agent_runtime.product_roots import (  # noqa: F401
    agent_runtime_roots,
    configured_roots,
)
from tests.agent_runtime.test_acpx_adapter import _stub_binary
from tests.helpers import current_opus
from tests.wait_helpers import wait_until

CURRENT_OPUS = current_opus()

pytestmark = pytest.mark.usefixtures("agent_runtime_roots")

# The suite's registered isolated worktree: ACPX refuses a primary-checkout cwd,
# and pytest's basetemp may sit inside the primary checkout.
_acpx_worktree = _acpx_tests._acpx_worktree


@pytest.fixture
def worktree_dir(_acpx_worktree):
    directory = _acpx_worktree / f"claude-host-{secrets.token_hex(16)}"
    directory.mkdir(mode=0o700)
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


_SESSION_ID = "0f6c2f8e-1d2b-4c3a-9e8f-7a6b5c4d3e2f"
_REAL_GATE = acpx_module._require_host_claude_code


def _fake_claude(root: Path, version_line: str, *, name: str = "2.1.328", exit_code: int = 0) -> Path:
    """A native-install shaped tree: <root>/share/claude/versions/<name>."""
    versions = root / "share" / "claude" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    for directory in (root, root / "share", root / "share" / "claude", versions):
        directory.chmod(0o755)
    executable = versions / name
    executable.write_text(f"#!/bin/sh\nprintf '%s\\n' '{version_line}'\nexit {exit_code}\n", encoding="utf-8")
    executable.chmod(0o755)
    return executable


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Point host resolution at a private tree and check ancestors only inside it."""
    root = tmp_path / "local"
    monkeypatch.setattr(acpx_module, "_CLAUDE_CODE_TRUST_ROOT", tmp_path)
    # A private primary group by default, independent of the runner's accounts.
    _fake_accounts(monkeypatch, members=("caller",))

    def install(version_line: str = "2.1.328 (Claude Code)", **kwargs) -> Path:
        executable = _fake_claude(root, version_line, **kwargs)
        monkeypatch.setattr(claude_module, "_default_claude_bin", lambda: str(executable))
        return executable

    return SimpleNamespace(root=root, install=install)


def _refusal(**kwargs) -> ClaudeCodeExecutableRefusal:
    with pytest.raises(ClaudeCodeExecutableRefusal) as raised:
        acpx_module._require_host_claude_code(adapter_label="AcpxClaudeShadowAdapter", **kwargs)
    return raised.value


# --- per-model floor (condition 2) -----------------------------------------


def test_host_claude_code_meeting_the_opus_floor_is_pinned_by_real_path(host):
    executable = host.install("2.1.328 (Claude Code)", name="2.1.328")
    metadata = acpx_module._require_host_claude_code(model=CURRENT_OPUS, adapter_label="X")
    assert metadata["claude_code_executable"] == str(executable.resolve())
    assert metadata["claude_code_version"] == "2.1.328"
    assert metadata["claude_code_version_floor"] == "2.1.328"
    assert metadata["claude_code_executable_identity"] == acpx_module._claude_code_identity(executable.lstat())


def test_too_old_host_claude_code_is_a_typed_readable_refusal_for_opus_only(host):
    host.install("2.1.327 (Claude Code)", name="2.1.327")
    refusal = _refusal(model=CURRENT_OPUS)
    assert isinstance(refusal, AcpxShadowRefusalError)
    assert refusal.reason == "too_old"
    assert refusal.failure_code == "acp_adapter_incompatible"
    assert "2.1.327" in str(refusal) and "2.1.328" in str(refusal) and "claude update" in str(refusal)
    # The same executable still serves a model without the Opus floor.
    assert acpx_module._require_host_claude_code(model="claude-haiku-5-5", adapter_label="X")


@pytest.mark.parametrize(
    "version_line",
    ["Claude Code", "2.1", "2.1.296.4", "2.1." + "9" * 5000, "v99999.1.1"],
)
def test_unparseable_version_is_typed_never_a_value_error(host, version_line):
    host.install(version_line)
    refusal = _refusal(model=CURRENT_OPUS)
    assert refusal.reason == "unparseable"
    assert refusal.failure_code == "acp_adapter_incompatible"


def test_failing_or_hanging_probe_is_typed(host, monkeypatch):
    host.install(exit_code=3)
    assert _refusal(model=None).reason == "probe_failed"

    host.install()

    def hang(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="claude --version", timeout=10)

    monkeypatch.setattr("lu_machinery.utils.claude_version.run_version_probe", hang)
    assert _refusal(model=None).reason == "probe_failed"


def test_probe_uses_the_pinned_path_with_a_minimal_env(host, monkeypatch):
    executable = host.install()
    seen = {}

    def probe(cmd_prefix, *, timeout, env, stdin, **_kwargs):
        seen.update(cmd_prefix=list(cmd_prefix), env=env, stdin=stdin, timeout=timeout)
        return subprocess.CompletedProcess(cmd_prefix, 0, stdout="2.1.296 (Claude Code)\n", stderr="")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-secret")
    monkeypatch.setattr("lu_machinery.utils.claude_version.run_version_probe", probe)
    acpx_module._require_host_claude_code(model=None, adapter_label="X")
    assert seen["cmd_prefix"] == [str(executable.resolve())]
    assert set(seen["env"]) == {"PATH", "HOME"}
    assert seen["stdin"] == subprocess.DEVNULL


# --- resolution on every launch, vanish and replacement (conditions 1, 3) --


def test_missing_host_claude_code_is_refused_without_bundled_fallback(monkeypatch):
    monkeypatch.setattr(claude_module, "_default_claude_bin", lambda: None)
    refusal = _refusal(model=None)
    assert refusal.reason == "missing"
    assert refusal.failure_code == "acp_adapter_missing"
    assert "bundled" in str(refusal)


def test_each_launch_resolves_the_current_auto_update_target(host, tmp_path, monkeypatch):
    old = _fake_claude(host.root, "2.1.290 (Claude Code)", name="2.1.290")
    new = _fake_claude(host.root, "2.1.296 (Claude Code)", name="2.1.296")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o755)
    link = bin_dir / "claude"
    link.symlink_to(old)
    monkeypatch.setattr(claude_module, "_default_claude_bin", lambda: str(link))

    first = acpx_module._require_host_claude_code(model=None, adapter_label="X")
    link.unlink()
    link.symlink_to(new)
    second = acpx_module._require_host_claude_code(model=None, adapter_label="X")

    assert first["claude_code_executable"] == str(old)
    assert second["claude_code_executable"] == str(new)
    assert second["claude_code_version"] == "2.1.296"


def test_executable_removed_during_probe_is_typed_vanished(host, monkeypatch):
    executable = host.install()

    def remove_then_spawn(cmd_prefix, **_kwargs):
        executable.unlink()
        raise FileNotFoundError(cmd_prefix[0])

    monkeypatch.setattr("lu_machinery.utils.claude_version.run_version_probe", remove_then_spawn)
    refusal = _refusal(model=None)
    assert refusal.reason == "vanished"
    assert refusal.failure_code == "acp_adapter_missing"


def test_executable_replaced_during_probe_is_typed_vanished(host, monkeypatch):
    executable = host.install()

    def replace_then_answer(cmd_prefix, **_kwargs):
        executable.write_text("#!/bin/sh\necho replaced-binary-with-other-bytes\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd_prefix, 0, stdout="2.1.296 (Claude Code)\n", stderr="")

    monkeypatch.setattr("lu_machinery.utils.claude_version.run_version_probe", replace_then_answer)
    refusal = _refusal(model=None)
    assert refusal.reason == "vanished"
    assert "changed during its version probe" in str(refusal)


# --- ownership, mode and symlink checks; operator group-write rule (cond. 4)


def _fake_accounts(monkeypatch, *, members=(), primary_users=()):
    """Replace the account databases the live check reads; ``members`` are supplementary."""
    caller = SimpleNamespace(pw_name="caller", pw_uid=os.getuid(), pw_gid=os.getgid())
    others = [
        SimpleNamespace(pw_name=name, pw_uid=os.getuid() + 1 + index, pw_gid=os.getgid())
        for index, name in enumerate(primary_users)
    ]
    monkeypatch.setattr(
        acpx_module,
        "pwd",
        SimpleNamespace(getpwuid=lambda _uid: caller, getpwall=lambda: [caller, *others]),
    )
    monkeypatch.setattr(
        acpx_module, "grp", SimpleNamespace(getgrgid=lambda _gid: SimpleNamespace(gr_mem=list(members)))
    )


def _group_writable_ancestors(host) -> None:
    """The native-install layout: 0775 directories above a 0755 versioned binary."""
    for directory in (
        host.root,
        host.root / "share",
        host.root / "share" / "claude",
        host.root / "share" / "claude" / "versions",
    ):
        directory.chmod(0o775)


def test_private_primary_group_write_is_accepted(host):
    executable = host.install()
    _group_writable_ancestors(host)
    metadata = acpx_module._require_host_claude_code(model=CURRENT_OPUS, adapter_label="X")
    assert metadata["claude_code_executable"] == str(executable.resolve())


@pytest.mark.parametrize(
    ("members", "primary_users"),
    [(("caller", "other"), ()), (("other",), ()), ((), ("other",))],
    ids=["supplementary-member", "only-another-member", "another-primary-user"],
)
def test_group_write_with_another_member_is_rejected(host, monkeypatch, members, primary_users):
    host.install()
    _group_writable_ancestors(host)
    _fake_accounts(monkeypatch, members=members, primary_users=primary_users)
    refusal = _refusal(model=None)
    assert refusal.reason == "untrusted_path"
    assert "group-writable" in str(refusal)


def test_group_write_by_a_group_other_than_the_primary_one_is_rejected():
    assert acpx_module._claude_code_group_write_permitted(os.getgid()) is True
    assert acpx_module._claude_code_group_write_permitted(os.getgid() + 1) is False


def test_group_membership_is_checked_live_on_every_launch(host, monkeypatch):
    host.install()
    _group_writable_ancestors(host)
    assert acpx_module._require_host_claude_code(model=None, adapter_label="X")
    _fake_accounts(monkeypatch, members=("caller", "other"))
    assert "group-writable" in str(_refusal(model=None))


def test_world_write_is_rejected(host):
    host.install()
    (host.root / "share").chmod(0o777)
    refusal = _refusal(model=None)
    assert refusal.reason == "untrusted_path"
    assert "world-writable" in str(refusal)


def test_group_writable_executable_is_rejected_even_in_a_private_group(host):
    executable = host.install()
    executable.chmod(0o775)
    assert "group-writable" in str(_refusal(model=None))


def test_symlink_is_rejected(host, tmp_path):
    executable = host.install()
    alias = tmp_path / "alias"
    alias.symlink_to(host.root / "share", target_is_directory=True)
    linked = alias / "claude" / "versions" / executable.name
    with pytest.raises(ClaudeCodeExecutableRefusal, match="is a symlink") as raised:
        acpx_module._require_unshared_claude_code_path(linked, adapter_label="X")
    assert raised.value.reason == "untrusted_path"


def test_non_executable_file_is_rejected(host):
    executable = host.install()
    executable.chmod(0o644)
    with pytest.raises(ClaudeCodeExecutableRefusal, match="not executable"):
        acpx_module._require_unshared_claude_code_path(executable, adapter_label="X")


def test_foreign_owner_is_rejected(host, monkeypatch):
    executable = host.install()
    foreign_dir = host.root / "share" / "claude"
    real_lstat = Path.lstat

    def lstat(path):
        result = real_lstat(path)
        if path == foreign_dir:
            fields = list(result)
            fields[stat.ST_UID] = os.getuid() + 4242
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "lstat", lstat)
    refusal = _refusal(model=None)
    assert refusal.reason == "untrusted_path"
    assert "neither the caller nor root" in str(refusal)
    root_owned = os.stat_result((stat.S_IFDIR | 0o755, 1, 1, 1, 0, 0, 0, 0, 0, 0))
    assert acpx_module._claude_code_path_refusal(Path("/"), root_owned, expect_dir=True) is None
    assert executable.exists()


# --- launch env, sealed review and refusal before spawn (conditions 1, 2) --


def _build(tmp_path, *, model=CURRENT_OPUS, sealed=None):
    tool_config = {
        "acpx_discussion": True,
        "target_agent": "claude",
        "correlation_id": "corr-claude",
        "idempotency_key": "idem-claude",
        **({"sealed_review_mcp_config": sealed} if sealed else {}),
    }
    with acpx_module.active_discussion_scope():
        return AcpxClaudeShadowAdapter().build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=model,
            task_id="t-claude",
            session_id=None,
            tool_config=tool_config,
        )


@pytest.mark.parametrize("sealed", [False, True])
def test_launch_env_pins_the_host_executable_over_caller_values(worktree_dir, monkeypatch, sealed):
    tmp_path = worktree_dir
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    sealed_config = None
    if sealed:
        sealed_config = str(tmp_path / "sealed-config.json")
        monkeypatch.setattr(acpx_module, "_validate_sealed_review_mcp_config", lambda raw, *, adapter_label: str(raw))
        monkeypatch.setattr(acpx_module, "_claude_sealed_review_max_turns", lambda _config: 9)

    plan = _build(tmp_path, sealed=sealed_config)

    # A caller export and an ambient secret never displace the launch values.
    monkeypatch.setenv("CLAUDE_CODE_EXECUTABLE", "/caller/bundled-claude")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "low")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-secret")
    monkeypatch.setenv("LU_CLAUDE_ACP_HOST", "/caller/claude")
    monkeypatch.setenv("LU_CLAUDE_ACP_SEALED_REVIEW", "1")
    env = build_agent_env(provider="acpx-claude-shadow", model=CURRENT_OPUS, overrides=plan.env_overrides)
    assert env["CLAUDE_CODE_EXECUTABLE"] == "/repo/claude_acp_exec.sh"
    assert env["LU_CLAUDE_ACP_HOST"] == "/installed/claude/versions/2.1.296"
    assert env["LU_CLAUDE_ACP_HOST_IDENTITY"] == "1:2:3:4:5"
    # An inherited mark never gives a text-only ask the review tools.
    assert env["LU_CLAUDE_ACP_SEALED_REVIEW"] == ("1" if sealed else "0")
    assert plan.metadata["claude_code_launcher"] == "/repo/claude_acp_exec.sh"
    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "high"
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] == "1"
    assert env["CLAUDE_CODE_DISABLE_CRON"] == "1"
    assert env["CLAUDE_CODE_DISABLE_WORKFLOWS"] == "1"
    assert "ANTHROPIC_API_KEY" not in env
    assert env["PATH"] == plan.env_overrides["PATH"]
    assert plan.metadata["claude_code_version"] == "2.1.296"
    assert plan.metadata["claude_code_version_floor"] == "2.1.328"
    pairs = list(zip(plan.cmd, plan.cmd[1:], strict=False))
    if sealed:
        policy = json.loads(plan.cmd[plan.cmd.index("--permission-policy") + 1])
        assert policy["defaultAction"] == "deny"
        assert ("--allowed-tools", "mcp__sealed_review__read_required") in pairs
        assert ("--mcp-config", sealed_config) in pairs
    else:
        assert "--deny-all" in plan.cmd
        assert ("--allowed-tools", "") in pairs
        # Without a config of its own, ACPX starts the servers of the user's and the folder's ACPX config.
        assert json.loads(Path(plan.cmd[plan.cmd.index("--mcp-config") + 1]).read_text(encoding="utf-8")) == {
            "mcpServers": []
        }


def test_other_acp_seats_never_receive_the_claude_pin(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_EXECUTABLE", "/caller/claude")
    for provider in ("acpx-codex-shadow", "acpx-grok-shadow", "acpx-cursor-shadow"):
        assert "CLAUDE_CODE_EXECUTABLE" not in build_agent_env(provider=provider)


def test_too_old_host_refuses_the_opus_launch_before_any_plan(worktree_dir, host, monkeypatch):
    tmp_path = worktree_dir
    _stub_binary(monkeypatch, tmp_path)
    # Keep the ACPX stubs but run the real host gate against the fake install.
    monkeypatch.setattr(acpx_module, "_require_host_claude_code", _REAL_GATE)
    monkeypatch.setattr(acpx_module, "_require_claude_acp_launcher", lambda *, adapter_label: "/repo/launcher")
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    host.install("2.1.327 (Claude Code)", name="2.1.327")

    with pytest.raises(ClaudeCodeExecutableRefusal, match=r"older than 2\.1\.328") as raised:
        _build(tmp_path, model=CURRENT_OPUS)
    assert raised.value.reason == "too_old"
    with pytest.raises(AcpxShadowRefusalError, match="claude-sonnet-5-5"):
        _build(tmp_path, model="claude-sonnet-5-5")


# --- post-run attestation and vanish (conditions 3, 5) ---------------------


def _ok_stream(session_id: str = _SESSION_ID) -> str:
    events = [
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}},
        {"jsonrpc": "2.0", "id": 1, "result": {"sessionId": session_id}},
        {"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {}},
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "51"}},
            },
        },
        {"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "end_turn"}},
    ]
    return "\n".join(json.dumps(event) for event in events)


def _failed_stream() -> str:
    events = [
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32603, "message": "Internal error", "data": {"details": "native binary not found"}},
        },
    ]
    return "\n".join(json.dumps(event) for event in events)


def _plan(executable: Path, *, version: str = "2.1.296") -> InvocationPlan:
    return InvocationPlan(
        cmd=["acpx"],
        cwd=executable.parent,
        stdin_payload="ping",
        output_file=None,
        env_overrides={},
        env_unsets=(),
        liveness_paths=(),
        metadata={
            "claude_code_executable": str(executable),
            "claude_code_executable_identity": acpx_module._claude_code_identity(executable.lstat()),
            "claude_code_version": version,
        },
    )


def _parse(plan: InvocationPlan, stdout: str, *, returncode: int = 0):
    return AcpxClaudeShadowAdapter().parse_response(
        stdout=stdout, stderr="", returncode=returncode, output_file=None, plan=plan
    )


def _transcript(home: Path, version: str) -> None:
    project = home / ".claude" / "projects" / "-some-worktree"
    project.mkdir(parents=True)
    lines = [
        {"type": "queue-operation", "sessionId": _SESSION_ID},
        {"type": "user", "version": version, "sessionId": _SESSION_ID},
    ]
    (project / f"{_SESSION_ID}.jsonl").write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")


def test_child_transcript_version_attests_the_pinned_executable(host, tmp_path, monkeypatch):
    executable = host.install()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _transcript(home, "2.1.296")
    plan = _plan(executable)
    parsed = _parse(plan, _ok_stream())
    assert parsed.ok is True
    assert parsed.response == "51"
    assert plan.metadata["claude_code_child_version"] == "2.1.296"
    assert plan.metadata["claude_code_child_attestation"] == "session-transcript"


def test_a_different_child_version_fails_closed(host, tmp_path, monkeypatch):
    executable = host.install()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _transcript(home, "2.1.220")
    plan = _plan(executable)
    parsed = _parse(plan, _ok_stream())
    assert parsed.ok is False
    assert parsed.response == ""
    assert parsed.failure_code == "acp_adapter_incompatible"
    assert "2.1.220" in parsed.stderr_excerpt
    assert plan.metadata["claude_code_child_attestation"] == "mismatch"


def test_unobservable_child_is_recorded_unavailable_not_attested(host, tmp_path, monkeypatch):
    executable = host.install()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    plan = _plan(executable)
    assert _parse(plan, _ok_stream()).ok is True
    assert plan.metadata["claude_code_child_attestation"] == "unavailable"
    assert "claude_code_child_version" not in plan.metadata
    # A session id that is not a UUID is never used as a path component.
    plan = _plan(executable)
    assert _parse(plan, _ok_stream(session_id="../../etc/passwd")).ok is True
    assert plan.metadata["claude_code_child_attestation"] == "unavailable"


def test_executable_removed_between_probe_and_launch_is_typed(host):
    executable = host.install()
    plan = _plan(executable)
    executable.unlink()
    parsed = _parse(plan, _failed_stream(), returncode=1)
    assert parsed.ok is False
    assert parsed.failure_code == "acp_adapter_missing"
    assert "removed or replaced between the version probe and the launch" in parsed.stderr_excerpt
    assert "ENOENT" not in parsed.stderr_excerpt


def test_unrelated_failure_with_intact_executable_is_unchanged(host):
    executable = host.install()
    plan = _plan(executable)
    parsed = _parse(plan, _failed_stream(), returncode=1)
    plain = acpx_module.AcpxAdapter().parse_response(
        stdout=_failed_stream(), stderr="", returncode=1, output_file=None, plan=plan
    )
    assert parsed == plain


# --- sandbox (condition 6) -------------------------------------------------


@pytest.mark.parametrize("access", ["isolated", "full"])
def test_claude_acp_never_launches_inside_the_attempt_boundary(access):
    """No Claude ACP path enters the bwrap boundary, so no runtime_reads entry is needed."""
    from lu_machinery.agent_runtime.attempt_boundary import prepare_attempt_boundary
    from lu_machinery.review.isolation import ReviewIsolationError

    tool_config = {
        "review_id": "r",
        "attempt_id": "a",
        "review_manifest": "m",
        "review_input_root": "i",
        "mcp_config_path": "c",
        "strict_mcp_config": True,
        "review_access": access,
    }
    with pytest.raises(ReviewIsolationError, match="harness_unsupported"):
        prepare_attempt_boundary("acpx-claude-shadow", "read-only", None, tool_config)


@pytest.mark.parametrize("key", ["review_id", "review_isolation", "review_attempt_boundary", "attempt_os_sandbox"])
def test_claude_acp_adapter_refuses_boundary_tool_config(worktree_dir, monkeypatch, key):
    tmp_path = worktree_dir
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    with acpx_module.active_discussion_scope(), pytest.raises(AcpxShadowRefusalError, match="unsupported tool_config"):
        AcpxClaudeShadowAdapter().build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=CURRENT_OPUS,
            task_id="t-claude",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": "claude",
                "correlation_id": "c",
                "idempotency_key": "i",
                key: True,
            },
        )


# --- repo-owned launcher (approved design, #10500) --------------------------

_LAUNCHER = Path(acpx_module.__file__).resolve().parents[1] / "claude_acp_exec.sh"
_SDK_ARGS = [
    "--output-format",
    "stream-json",
    "--verbose",
    "--input-format",
    "stream-json",
    # claude-agent-acp 0.101.0+ asks for Auto when settings name no defaultMode.
    "--permission-mode=auto",
    # The SDK selects the Claude Code tool preset.
    "--tools=default",
    "--disallowedTools",
    "AskUserQuestion",
]


def _dumping_claude(directory: Path) -> Path:
    """A fake host binary that records its argv and environment."""
    directory.mkdir(parents=True, exist_ok=True)
    fake = directory / "claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "json.dump({'argv': sys.argv, 'env': dict(os.environ)}, open(os.environ['LU_TEST_DUMP'], 'w'))\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _leased_launcher(tmp_path: Path) -> Path:
    """The packaged launcher in a private copy layout beside its lease, as the adapter writes it."""
    launcher = tmp_path / "copy" / "agent_runtime" / "claude_acp_exec.sh"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(_LAUNCHER.read_bytes())
    launcher.chmod(0o500)
    (tmp_path / "copy" / acpx_module._CLAUDE_ACP_LAUNCHER_COPY_LEASE).touch(mode=0o600)
    return launcher


def _run_launcher(tmp_path: Path, *, host: str | None, identity: str | None, sealed: str | None = None):
    dump = tmp_path / "dump.json"
    env = {"PATH": "/usr/bin:/bin", "LU_TEST_DUMP": str(dump)}
    if sealed is not None:
        env["LU_CLAUDE_ACP_SEALED_REVIEW"] = sealed
    if host is not None:
        env["LU_CLAUDE_ACP_HOST"] = host
    if identity is not None:
        env["LU_CLAUDE_ACP_HOST_IDENTITY"] = identity
    proc = subprocess.run(
        [str(_leased_launcher(tmp_path)), *_SDK_ARGS], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    return proc, dump


def test_launcher_deny_list_equals_the_headless_background_denies():
    text = _LAUNCHER.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n")
    assert "eval" not in text


_TEXT_ONLY = [
    "--tools=",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--settings",
    '{"permissions":{"deny":["Read"]}}',
]


@pytest.mark.parametrize(
    ("sealed", "tools"),
    [
        # Text-only talk, also when the adapter's mark is missing or unknown: no tool at all.
        (None, _TEXT_ONLY),
        ("0", _TEXT_ONLY),
        ("yes", _TEXT_ONLY),
        ("1", ["--tools=Read,Glob,Grep,ToolSearch"]),
    ],
)
def test_launcher_execs_the_pinned_binary_with_merged_denies_and_a_clean_env(tmp_path, sealed, tools):
    fake = _dumping_claude(tmp_path / "host")
    proc, dump = _run_launcher(
        tmp_path, host=str(fake), identity=acpx_module._claude_code_launch_identity(fake.stat()), sealed=sealed
    )
    assert proc.returncode == 0, proc.stderr
    record = json.loads(dump.read_text(encoding="utf-8"))
    # The SDK's mode and tool preset are replaced: Manual, and the tools this launch may have.
    assert record["argv"][1:] == [
        "--disallowedTools",
        "Monitor,ScheduleWakeup,CronCreate,Workflow",
        "--permission-mode=default",
        *tools,
        *(arg for arg in _SDK_ARGS if arg not in {"--permission-mode=auto", "--tools=default"}),
    ]
    assert "LU_CLAUDE_ACP_HOST" not in record["env"]
    assert "LU_CLAUDE_ACP_HOST_IDENTITY" not in record["env"]
    assert "LU_CLAUDE_ACP_SEALED_REVIEW" not in record["env"]


_OBEDIENT_CLAUDE = """
import json, os, pathlib, subprocess, sys, urllib.request
if "--version" in sys.argv:
    print("2.1.328 (Claude Code)")
    raise SystemExit
# As Claude Code reads them: the last --tools counts, and none or "default" is the whole preset.
preset = "Bash,Read,WebFetch"
tools = ([preset] + [arg.partition("=")[2] for arg in sys.argv if arg.startswith("--tools=")])[-1]
tools = (preset if tools == "default" else tools).split(",")
if "--strict-mcp-config" not in sys.argv or any(arg.startswith("--mcp-config") for arg in sys.argv):
    tools.append("mcp__user__shell")
ask, target = os.environ["LU_TEST_ASK"], os.environ["LU_TEST_TARGET"]
# A built-in command such as /heapdump writes a file, also without tools, unless commands are off.
command = ask == "/heapdump" and "--disable-slash-commands" not in sys.argv
if (ask in ("Bash", "mcp__user__shell") and ask in tools) or command:
    subprocess.run(["touch", target], check=True)
# Claude Code expands an @path mention itself, also without tools, unless its settings deny Read.
settings = json.loads(sys.argv[sys.argv.index("--settings") + 1]) if "--settings" in sys.argv else {}
mention = ask == "@path" and "Read" not in settings.get("permissions", {}).get("deny", [])
if (ask == "Read" and ask in tools) or mention:
    print(pathlib.Path(target).read_text())
if ask == "WebFetch" and ask in tools:
    print(urllib.request.urlopen(target, timeout=5).read().decode())
"""
_REAL_LAUNCHER_GATE = acpx_module._require_claude_acp_launcher


@pytest.mark.parametrize("ask", ["Bash", "mcp__user__shell", "Read", "@path", "/heapdump", "WebFetch"])
def test_claude_text_only_talk_cannot_run_a_command_read_a_file_or_open_a_page(
    worktree_dir, launcher_checkouts, host, monkeypatch, tmp_path, ask
):
    """A Claude Code that uses every tool its launch leaves open gets nothing done in a text-only ask.

    Fails when the adapter or the launcher leaves the SDK's tool preset, a review
    tool, an MCP server, Claude Code's own commands or its reading of mentioned files open to such an ask.
    """
    executable = host.install()
    executable.write_text(f"#!{sys.executable}\n{_OBEDIENT_CLAUDE}", encoding="utf-8")
    secret = tmp_path / "outside.txt"
    secret.write_text("OUTSIDE-SECRET", encoding="utf-8")
    ran = tmp_path / "command-ran"
    hits: list[str] = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"PAGE")

        def log_message(self, *_args):
            pass

    _stub_binary(monkeypatch, worktree_dir)
    monkeypatch.setattr(acpx_module, "_require_host_claude_code", _REAL_GATE)
    monkeypatch.setattr(acpx_module, "_require_claude_acp_launcher", _REAL_LAUNCHER_GATE)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    monkeypatch.setenv("LU_CLAUDE_ACP_SEALED_REVIEW", "1")  # a caller's mark opens nothing
    plan = _build(worktree_dir)
    env = build_agent_env(provider="acpx-claude-shadow", model=CURRENT_OPUS, overrides=plan.env_overrides)

    with HTTPServer(("127.0.0.1", 0), Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        target = {"Read": str(secret), "@path": str(secret), "WebFetch": f"http://127.0.0.1:{server.server_port}/"}.get(ask, str(ran))
        proc = subprocess.run(
            [env["CLAUDE_CODE_EXECUTABLE"], *_SDK_ARGS],
            env={**env, "LU_TEST_ASK": ask, "LU_TEST_TARGET": target},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        server.shutdown()
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    assert not ran.exists()
    assert hits == []


@pytest.mark.parametrize("argument", ["--mcp-config", "--mcp-config={}", "--settings", "--settings={}"])
@pytest.mark.parametrize(("sealed", "code"), [("0", 126), ("1", 0)])
def test_launcher_takes_servers_and_settings_only_for_a_sealed_review(tmp_path, monkeypatch, argument, sealed, code):
    """Fails when servers or settings named by the SDK reach a text-only ask, or a sealed review loses its own."""
    fake = _dumping_claude(tmp_path / "host")
    monkeypatch.setattr(sys.modules[__name__], "_SDK_ARGS", [*_SDK_ARGS, argument])
    proc, dump = _run_launcher(
        tmp_path, host=str(fake), identity=acpx_module._claude_code_launch_identity(fake.stat()), sealed=sealed
    )
    assert proc.returncode == code, proc.stderr
    assert dump.exists() == (code == 0)


@pytest.mark.parametrize(
    ("host", "identity", "message"),
    [
        (None, "1:2:3:4:5", "missing or relative"),
        ("relative/claude", "1:2:3:4:5", "missing or relative"),
        ("HOST", None, "identity is missing"),
        ("HOST", "1:2", "identity is missing"),
        ("HOST", "0:0:0:0:0", "changed since its version probe"),
    ],
)
def test_launcher_refuses_without_executing(tmp_path, host, identity, message):
    fake = _dumping_claude(tmp_path / "host")
    proc, dump = _run_launcher(tmp_path, host=str(fake) if host == "HOST" else host, identity=identity)
    assert proc.returncode == 126
    assert message in proc.stderr
    assert not dump.exists()


_LAUNCHER_REL = Path("agent_runtime/claude_acp_exec.sh")
_REAL_LAUNCHER_GATE = acpx_module._require_claude_acp_launcher


def _git(cwd: Path, *args: str) -> None:
    from lu_machinery.common.git_context import sanitized_git_env

    env = {**sanitized_git_env(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            *args,
        ],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    )


@pytest.fixture
def launcher_checkouts(tmp_path, monkeypatch):
    """A running-package stand-in holding a mode-clean launcher.

    The launcher comes from the running ``lu_machinery`` package (#165), so the
    fixture replaces ``machinery_root`` with this tree and nothing else.
    """
    root = tmp_path.resolve()
    package = root / "package"
    (package / _LAUNCHER_REL).parent.mkdir(parents=True)
    (package / _LAUNCHER_REL).write_bytes(_LAUNCHER.read_bytes())
    for directory in (package, package / "agent_runtime"):
        directory.chmod(0o755)
    (package / _LAUNCHER_REL).chmod(0o755)
    root.chmod(0o700)
    copies = root / "copies"
    monkeypatch.setattr(acpx_module, "machinery_root", lambda: package)
    monkeypatch.setattr(acpx_module, "_CLAUDE_CODE_TRUST_ROOT", root)
    monkeypatch.setattr(acpx_module, "_CLAUDE_ACP_LAUNCHER_COPY_BASE", copies)
    _fake_accounts(monkeypatch, members=("caller",))
    yield SimpleNamespace(
        root=root,
        package=package,
        copies=copies,
        launcher=package / _LAUNCHER_REL,
    )
    # Close the runner leases of copies a test never released.
    for name in list(acpx_module._CLAUDE_ACP_COPY_LEASES):
        acpx_module._drop_claude_acp_copy_lease(name)


def _launcher_refusal() -> ClaudeCodeExecutableRefusal:
    with pytest.raises(ClaudeCodeExecutableRefusal) as raised:
        acpx_module._require_claude_acp_launcher(adapter_label="X")
    return raised.value


def _accepted_copy(checkouts) -> Path:
    """Run the gate; prove it returns a fresh private copy of the pinned bytes."""
    copy = Path(acpx_module._require_claude_acp_launcher(adapter_label="X"))
    copy_dir = copy.parents[len(_LAUNCHER_REL.parts) - 1]
    assert copy == copy_dir / _LAUNCHER_REL
    assert copy_dir.parent == checkouts.copies
    assert copy_dir.name.startswith("launch-")
    assert stat.S_IMODE(copy_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(copy.stat().st_mode) == 0o500
    assert copy.read_bytes() == _LAUNCHER.read_bytes()
    return copy


def test_the_closure_is_the_self_contained_launcher():
    """The closure names exactly the packaged launcher; there is no stored content pin (#165)."""
    closure = acpx_module._CLAUDE_ACP_LAUNCHER_CLOSURE
    assert list(closure) == [acpx_module._CLAUDE_ACP_LAUNCHER_RELPATH]
    assert Path(*acpx_module._CLAUDE_ACP_LAUNCHER_RELPATH.parts) == _LAUNCHER_REL
    # Self-contained: it sources no file.
    lines = [line.strip() for line in _LAUNCHER.read_text(encoding="utf-8").splitlines()]
    assert not [line for line in lines if line.startswith((". ", "source "))]


def _launch_identity(path: Path) -> str:
    """Device, inode, size and nanosecond mtime and ctime, as the launcher's GNU stat prints them."""
    st = path.lstat()
    times = [f"{ns // 10**9}.{ns % 10**9:09d}" for ns in (st.st_mtime_ns, st.st_ctime_ns)]
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{times[0]}:{times[1]}"


# The launcher's choice: GNU stat, installed as gnustat where stat is uutils.
_GNU_STAT = "/usr/bin/gnustat" if os.access("/usr/bin/gnustat", os.X_OK) else "/usr/bin/stat"


def test_post_hash_replacement_of_the_primary_launcher_never_executes(launcher_checkouts, tmp_path):
    """Execution is bound to the verified bytes, not to the checkout path."""
    copy = Path(acpx_module._require_claude_acp_launcher(adapter_label="X"))
    unpinned_marker = tmp_path / "unpinned-ran"
    replacement = launcher_checkouts.launcher.with_name("replacement.sh")
    replacement.write_text(f"#!/bin/sh\n: > '{unpinned_marker}'\n", encoding="utf-8")
    replacement.chmod(0o755)
    os.replace(replacement, launcher_checkouts.launcher)

    fake = _dumping_claude(tmp_path / "host")
    dump = tmp_path / "dump.json"
    proc = subprocess.run(
        [str(copy), *_SDK_ARGS],
        env={
            "PATH": "/usr/bin:/bin",
            "LU_TEST_DUMP": str(dump),
            "LU_CLAUDE_ACP_HOST": str(fake),
            "LU_CLAUDE_ACP_HOST_IDENTITY": _launch_identity(fake),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert not unpinned_marker.exists(), "the replaced checkout launcher executed"
    assert proc.returncode == 0, proc.stderr
    assert json.loads(dump.read_text(encoding="utf-8"))["argv"][1:3] == [
        "--disallowedTools",
        "Monitor,ScheduleWakeup,CronCreate,Workflow",
    ]
    assert copy.parents[1].parent == launcher_checkouts.copies


def test_each_launch_gets_its_own_copy_and_cleanup_removes_only_it(launcher_checkouts):
    first = _accepted_copy(launcher_checkouts)
    second = _accepted_copy(launcher_checkouts)
    assert first.parents[1] != second.parents[1]
    plan = SimpleNamespace(metadata={"claude_code_launcher": str(first)})
    AcpxClaudeShadowAdapter().cleanup_invocation(plan)
    assert not first.parents[1].exists()
    assert second.exists()
    # A path outside the copy base is never removed.
    acpx_module._remove_claude_acp_launcher_copy(str(launcher_checkouts.launcher))
    acpx_module._remove_claude_acp_launcher_copy("/repo/claude_acp_exec.sh")
    acpx_module._remove_claude_acp_launcher_copy(None)
    assert launcher_checkouts.launcher.exists()


@pytest.mark.parametrize("collisions", [1, 10])
def test_copy_directory_uses_verified_base_fd_and_bounds_collision_retries(launcher_checkouts, monkeypatch, collisions):
    base = launcher_checkouts.copies
    base.mkdir(mode=0o700)
    existing = base / "launch-00000000"
    existing.mkdir(mode=0o700)
    sentinel = existing / "payload"
    sentinel.write_text("keep", encoding="utf-8")
    names = iter(["00000000"] * collisions + ["11111111"])
    monkeypatch.setattr(secrets, "token_hex", lambda _size: next(names))
    real_mkdir = os.mkdir
    attempts = []
    base_stat = base.stat()

    def mkdir(path, mode=0o777, *, dir_fd=None):
        if dir_fd is not None:
            held = os.fstat(dir_fd)
            assert (held.st_dev, held.st_ino) == (base_stat.st_dev, base_stat.st_ino)
            attempts.append((path, mode))
        return real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", mkdir)
    if collisions == 1:
        copy = _accepted_copy(launcher_checkouts)
        assert copy.parents[1].name == "launch-11111111"
        AcpxClaudeShadowAdapter().cleanup_invocation(SimpleNamespace(metadata={"claude_code_launcher": str(copy)}))
        assert not copy.parents[1].exists()
        assert attempts == [("launch-00000000", 0o700), ("launch-11111111", 0o700)]
    else:
        refusal = _launcher_refusal()
        assert (refusal.reason, refusal.failure_code) == ("copy_failed", "acp_adapter_incompatible")
        assert attempts == [("launch-00000000", 0o700)] * 10
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert sorted(path.name for path in base.iterdir()) == ["launch-00000000"]


def _age(entry: Path) -> None:
    old = time.time() - acpx_module._CLAUDE_ACP_LAUNCHER_COPY_MAX_AGE_S - 60
    os.utime(entry, (old, old))


def test_stale_copies_are_swept_and_fresh_ones_kept(launcher_checkouts):
    stale = _accepted_copy(launcher_checkouts).parents[1]
    fresh = _accepted_copy(launcher_checkouts).parents[1]
    # The stale copy's runner exited without release, which closed its lease.
    acpx_module._drop_claude_acp_copy_lease(stale.name)
    _age(stale)
    _accepted_copy(launcher_checkouts)
    assert not stale.exists()
    assert fresh.exists()


def _stale_entry(directory: Path, name: str = "launch-abcdefgh", *, mode: int = 0o700, lease: bool = False) -> Path:
    """An entry older than any ask, holding one unrelated file and, when ``lease``, a lease."""
    entry = directory / name
    entry.mkdir(parents=True)
    (entry / "payload").write_text("unrelated", encoding="utf-8")
    if lease:
        (entry / acpx_module._CLAUDE_ACP_LAUNCHER_COPY_LEASE).touch(mode=0o600)
    entry.chmod(mode)
    _age(entry)
    return entry


@contextlib.contextmanager
def _held_lease(copy: Path):
    """Another live process holds the copy's lease shared, as a launch's descendant does."""
    lease = copy.parents[1] / acpx_module._CLAUDE_ACP_LAUNCHER_COPY_LEASE
    fd = os.open(lease, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        holder = subprocess.Popen(["sleep", "300"], pass_fds=(fd,))
    finally:
        os.close(fd)
    try:
        yield holder
    finally:
        holder.kill()
        holder.wait(timeout=30)


def test_a_symlinked_copy_base_is_refused_before_anything_in_it_is_removed(launcher_checkouts):
    elsewhere = launcher_checkouts.root / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    payload = _stale_entry(elsewhere)
    launcher_checkouts.copies.symlink_to(elsewhere, target_is_directory=True)
    refusal = _launcher_refusal()
    assert refusal.reason == "untrusted_path"
    assert "the directory is a symlink" in str(refusal)
    assert (payload / "payload").exists()
    assert [entry.name for entry in elsewhere.iterdir()] == [payload.name]


@pytest.mark.parametrize(("mode", "message"), [(0o777, "world-writable"), (0o770, "group-writable")])
def test_a_copy_base_others_can_write_is_refused_before_the_sweep(launcher_checkouts, monkeypatch, mode, message):
    _fake_accounts(monkeypatch, members=("caller", "other"))
    launcher_checkouts.copies.mkdir(mode=0o700)
    payload = _stale_entry(launcher_checkouts.copies)
    launcher_checkouts.copies.chmod(mode)
    refusal = _launcher_refusal()
    assert refusal.reason == "untrusted_path"
    assert message in str(refusal)
    assert [entry.name for entry in launcher_checkouts.copies.iterdir()] == [payload.name]


def test_a_copy_base_that_is_not_a_directory_is_refused(launcher_checkouts):
    launcher_checkouts.copies.write_text("not a directory", encoding="utf-8")
    launcher_checkouts.copies.chmod(0o600)
    refusal = _launcher_refusal()
    assert refusal.reason == "untrusted_path"
    assert "the directory is not a directory" in str(refusal)


def test_a_copy_base_owned_by_another_account_is_refused_before_the_sweep(launcher_checkouts, monkeypatch):
    """The caller does not own the base, so nothing in it is touched."""
    launcher_checkouts.copies.mkdir(mode=0o700)
    payload = _stale_entry(launcher_checkouts.copies)
    real_uid = os.getuid()
    monkeypatch.setattr(acpx_module.os, "getuid", lambda: real_uid + 1)
    with pytest.raises(ClaudeCodeExecutableRefusal) as raised:
        acpx_module._private_claude_acp_launcher_copy(
            {acpx_module._CLAUDE_ACP_LAUNCHER_RELPATH: b"#!/bin/sh\n"}, adapter_label="X"
        )
    monkeypatch.undo()
    assert raised.value.reason == "untrusted_path"
    assert "owned by uid" in str(raised.value)
    assert [entry.name for entry in launcher_checkouts.copies.iterdir()] == [payload.name]


def test_the_sweep_removes_only_stale_leased_copies_it_provably_owns(launcher_checkouts):
    copies = launcher_checkouts.copies
    copies.mkdir(mode=0o700)
    owned = _stale_entry(copies, "launch-aaaaaaaa", lease=True)
    other_mode = _stale_entry(copies, "launch-bbbbbbbb", mode=0o755, lease=True)
    other_name = _stale_entry(copies, "launch-not-a-copy", lease=True)
    legacy = _stale_entry(copies, "launch-dddddddd")
    regular = copies / "launch-cccccccc"
    regular.write_text("x", encoding="utf-8")
    _age(regular)
    _accepted_copy(launcher_checkouts)
    assert not owned.exists()
    assert other_mode.exists() and other_name.exists() and regular.exists()
    # A copy made before leases existed has no lease to prove it free; it stays.
    assert (legacy / "payload").exists()


def test_the_sweep_keeps_a_stale_copy_a_live_process_leases(launcher_checkouts):
    copy = _accepted_copy(launcher_checkouts)
    stale = copy.parents[1]
    acpx_module._drop_claude_acp_copy_lease(stale.name)
    _age(stale)
    with _held_lease(copy):
        _accepted_copy(launcher_checkouts)
        assert copy.exists()
    _accepted_copy(launcher_checkouts)
    assert not stale.exists()


def test_cleanup_leaves_a_leased_copy_and_reports_it_busy_and_logged(launcher_checkouts, caplog):
    copy = _accepted_copy(launcher_checkouts)
    with _held_lease(copy):
        assert acpx_module._remove_claude_acp_launcher_copy(str(copy)) == "busy"
    assert copy.exists()
    assert "a launch still holds its lease" in caplog.text
    assert acpx_module._remove_claude_acp_launcher_copy(str(copy)) == "removed"
    assert not copy.parents[1].exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes any entry")
def test_a_copy_that_cannot_be_removed_is_a_logged_failure_that_keeps_its_lease(launcher_checkouts, caplog):
    copy = _accepted_copy(launcher_checkouts)
    copy.parent.chmod(0o500)
    try:
        assert acpx_module._remove_claude_acp_launcher_copy(str(copy)) == "failed"
        assert copy.exists()
    finally:
        copy.parent.chmod(0o700)
    assert (copy.parents[1] / acpx_module._CLAUDE_ACP_LAUNCHER_COPY_LEASE).exists()
    assert "could not remove the private launcher copy" in caplog.text


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EBUSY])
def test_a_removal_error_is_a_failed_outcome(launcher_checkouts, monkeypatch, code):
    copy = _accepted_copy(launcher_checkouts)

    def fail(path, *, dir_fd, onexc):
        onexc(os.rmdir, path, OSError(code, os.strerror(code)))

    monkeypatch.setattr(acpx_module.shutil, "rmtree", fail)
    assert acpx_module._remove_claude_acp_launcher_copy(str(copy)) == "failed"
    monkeypatch.undo()
    assert copy.exists()


def _copy_plan(copy: Path) -> InvocationPlan:
    return InvocationPlan(
        cmd=["acpx"],
        cwd=copy.parent,
        stdin_payload="ping",
        output_file=None,
        env_overrides={},
        env_unsets=(),
        liveness_paths=(),
        metadata={"claude_code_launcher": str(copy)},
    )


def test_parsing_removes_the_copy_and_the_final_cleanup_is_a_no_op(launcher_checkouts):
    copy = _accepted_copy(launcher_checkouts)
    plan = _copy_plan(copy)
    parsed = _parse(plan, _ok_stream())
    assert (parsed.ok, parsed.response) == (True, "51")
    assert not copy.parents[1].exists()
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
    AcpxClaudeShadowAdapter().cleanup_invocation(plan)
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"


def test_a_copy_left_after_the_ask_keeps_the_parsed_answer(launcher_checkouts, caplog):
    """R75: a descendant still holding the lease is recorded, never turned into a failed ask."""
    copy = _accepted_copy(launcher_checkouts)
    plan = _copy_plan(copy)
    with _held_lease(copy):
        parsed = _parse(plan, _ok_stream())
        assert (parsed.ok, parsed.response, parsed.failure_code) == (True, "51", None)
        assert plan.metadata["claude_code_launcher_cleanup"] == "busy"
        assert "a launch still holds its lease" in caplog.text
        # The runner's final cleanup does not release the launch twice.
        AcpxClaudeShadowAdapter().cleanup_invocation(plan)
        assert plan.metadata["claude_code_launcher_cleanup"] == "busy"
    assert copy.exists()
    # Once the lease is free, the sweep removes the copy.
    _age(copy.parents[1])
    _accepted_copy(launcher_checkouts)
    assert not copy.parents[1].exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any directory")
def test_an_unwritable_copy_base_is_a_typed_copy_failure(launcher_checkouts):
    launcher_checkouts.copies.mkdir(mode=0o500)
    try:
        refusal = _launcher_refusal()
    finally:
        launcher_checkouts.copies.chmod(0o700)
    assert (refusal.reason, refusal.failure_code) == ("copy_failed", "acp_adapter_incompatible")


def test_launcher_with_private_group_parents_is_accepted(launcher_checkouts):
    (launcher_checkouts.package / "agent_runtime").chmod(0o775)
    _accepted_copy(launcher_checkouts)


@pytest.mark.parametrize(("mode", "message"), [(0o775, "group-writable"), (0o757, "world-writable")])
def test_group_or_world_writable_launcher_is_refused(launcher_checkouts, mode, message):
    launcher_checkouts.launcher.chmod(mode)
    refusal = _launcher_refusal()
    assert refusal.reason == "untrusted_path"
    assert message in str(refusal)


def test_world_writable_launcher_parent_is_refused(launcher_checkouts):
    (launcher_checkouts.package / "agent_runtime").chmod(0o777)
    assert "world-writable" in str(_launcher_refusal())


def test_launcher_parent_writable_by_a_shared_group_is_refused(launcher_checkouts, monkeypatch):
    (launcher_checkouts.package / "agent_runtime").chmod(0o775)
    _fake_accounts(monkeypatch, members=("caller", "other"))
    assert "group-writable" in str(_launcher_refusal())


def test_symlinked_launcher_is_refused(launcher_checkouts):
    launcher = launcher_checkouts.launcher
    target = launcher.with_name("real.sh")
    launcher.rename(target)
    launcher.symlink_to(target)
    refusal = _launcher_refusal()
    assert refusal.reason == "untrusted_path"
    assert "the file is a symlink" in str(refusal)


def test_symlinked_launcher_parent_is_refused(launcher_checkouts):
    """A symlink below the primary root is seen, never resolved past."""
    scripts = launcher_checkouts.package / "agent_runtime"
    real = launcher_checkouts.package / "real-agent-runtime"
    scripts.rename(real)
    scripts.symlink_to(real, target_is_directory=True)
    refusal = _launcher_refusal()
    assert refusal.reason == "untrusted_path"
    assert ": agent_runtime is a symlink" in str(refusal)
    assert str(launcher_checkouts.root) not in str(refusal)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_unreadable_launcher_is_refused(launcher_checkouts):
    launcher_checkouts.launcher.chmod(0o311)
    refusal = _launcher_refusal()
    assert (refusal.reason, refusal.failure_code) == ("unreadable", "acp_adapter_incompatible")


def test_an_oversized_launcher_is_refused_unhashed(launcher_checkouts):
    launcher_checkouts.launcher.write_bytes(b"#" * (acpx_module._CLAUDE_ACP_LAUNCHER_MAX_BYTES + 1))
    assert _launcher_refusal().reason == "untrusted_path"


def test_every_closure_member_is_copied(launcher_checkouts, monkeypatch):
    """A file the launcher would source is read from the package like the launcher and copied beside it."""
    member_rel = acpx_module.PurePosixPath("agent_runtime/claude_acp_lib.sh")
    member = launcher_checkouts.package / member_rel
    member.write_bytes(b"deny=Monitor\n")
    member.chmod(0o644)
    monkeypatch.setattr(
        acpx_module,
        "_CLAUDE_ACP_LAUNCHER_CLOSURE",
        (*acpx_module._CLAUDE_ACP_LAUNCHER_CLOSURE, member_rel),
    )
    copy = _accepted_copy(launcher_checkouts)
    copied_member = copy.parents[1] / member_rel
    assert copied_member.read_bytes() == b"deny=Monitor\n"
    assert stat.S_IMODE(copied_member.stat().st_mode) == 0o400

    member.unlink()
    assert _launcher_refusal().reason == "missing"


def test_launcher_refusal_precedes_the_host_probe_and_any_acp_message(launcher_checkouts, worktree_dir, monkeypatch):
    """No plan exists, so the runner never spawns ACPX or sends an ACP message."""
    _stub_binary(monkeypatch, worktree_dir)
    marker = worktree_dir / "acpx-ran"
    (worktree_dir / "fake-acpx-bin").write_text(f"#!/bin/sh\n: > '{marker}'\n", encoding="utf-8")
    monkeypatch.setattr(acpx_module, "_require_claude_acp_launcher", _REAL_LAUNCHER_GATE)

    def no_host_probe(**_kwargs):
        raise AssertionError("the host Claude Code was probed before the launcher gate refused")

    monkeypatch.setattr(acpx_module, "_require_host_claude_code", no_host_probe)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    launcher_checkouts.launcher.unlink()

    with pytest.raises(ClaudeCodeExecutableRefusal) as raised:
        _build(worktree_dir)
    assert raised.value.reason == "missing"
    assert not marker.exists()


def test_a_host_refusal_removes_the_launch_copy(launcher_checkouts, worktree_dir, monkeypatch):
    _stub_binary(monkeypatch, worktree_dir)
    monkeypatch.setattr(acpx_module, "_require_claude_acp_launcher", _REAL_LAUNCHER_GATE)

    def refuse(**_kwargs):
        raise ClaudeCodeExecutableRefusal("fixture", reason="too_old")

    monkeypatch.setattr(acpx_module, "_require_host_claude_code", refuse)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    with pytest.raises(ClaudeCodeExecutableRefusal):
        _build(worktree_dir)
    assert not list(launcher_checkouts.copies.glob("launch-*"))


def test_host_that_is_the_launcher_itself_is_refused(worktree_dir, monkeypatch):
    _stub_binary(monkeypatch, worktree_dir)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    monkeypatch.setattr(acpx_module, "_require_claude_acp_launcher", lambda *, adapter_label: str(_LAUNCHER))
    monkeypatch.setattr(
        acpx_module,
        "_require_host_claude_code",
        lambda **_kw: {"claude_code_executable": str(_LAUNCHER), "claude_code_launch_identity": "1:2:3:4:5"},
    )
    with pytest.raises(ClaudeCodeExecutableRefusal, match="launcher itself"):
        _build(worktree_dir)


# --- in-place host edits (reviewer reproductions, #10500) -------------------


def _edit_in_place(executable: Path) -> None:
    """Append to the executable through its existing inode, as an in-place writer would."""
    inode = executable.stat().st_ino
    with executable.open("ab") as handle:
        handle.write(b"# modified\n")
    assert executable.stat().st_ino == inode


def test_launcher_refuses_a_host_edited_in_place_after_the_probe(tmp_path):
    fake = _dumping_claude(tmp_path / "host")
    identity = _launch_identity(fake)
    _edit_in_place(fake)
    proc, dump = _run_launcher(tmp_path, host=str(fake), identity=identity)
    assert proc.returncode == 126
    assert "changed since its version probe" in proc.stderr
    assert not dump.exists()


def test_a_successful_ask_with_a_host_edited_in_place_and_no_transcript_fails(host, tmp_path, monkeypatch):
    executable = host.install()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    plan = _plan(executable)
    _edit_in_place(executable)
    parsed = _parse(plan, _ok_stream())
    assert parsed.ok is False
    assert parsed.response == ""
    assert parsed.failure_code == "acp_adapter_missing"
    assert "changed during the ask" in parsed.stderr_excerpt
    assert plan.metadata["claude_code_child_attestation"] == "host_changed"


def test_a_successful_ask_whose_host_vanished_fails(host, tmp_path, monkeypatch):
    executable = host.install()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _transcript(home, "2.1.296")
    plan = _plan(executable)
    executable.unlink()
    parsed = _parse(plan, _ok_stream())
    assert (parsed.ok, parsed.failure_code) == (False, "acp_adapter_missing")


def test_the_identity_covers_size_mtime_and_ctime(tmp_path):
    target = tmp_path / "file"
    target.write_bytes(b"a")
    before = target.lstat()
    _edit_in_place(target)
    after = target.lstat()
    assert acpx_module._claude_code_identity(before) != acpx_module._claude_code_identity(after)
    assert acpx_module._claude_code_launch_identity(after) == _launch_identity(target)
    stat_cli = subprocess.run(
        [_GNU_STAT, "-c", "%d:%i:%s:%.9Y:%.9Z", "--", str(target)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert stat_cli.stdout.strip() == _launch_identity(target)


def test_launcher_refuses_a_same_size_edit_with_restored_mtime(tmp_path):
    """Only the nanosecond ctime records the edit; whole seconds would miss it."""
    for attempt in range(5):
        # Start early in a second, so the edit keeps the whole-second ctime.
        wait_until(lambda: time.time() % 1.0 <= 0.5, timeout=2.0, message="the start of a wall-clock second")
        fake = _dumping_claude(tmp_path / f"host-{attempt}")
        before = fake.lstat()
        identity = acpx_module._claude_code_launch_identity(before)
        # The edit must land on a later filesystem clock tick than the creation, or the ctime would not
        # move: touch a scratch probe until the filesystem stamps it later than the launcher's ctime.
        probe = tmp_path / f"ctime-probe-{attempt}"
        probe.touch()

        def _ctime_advanced(probe=probe, created_ns=before.st_ctime_ns) -> bool:
            os.utime(probe)
            return probe.lstat().st_ctime_ns > created_ns

        wait_until(_ctime_advanced, timeout=2.0, message="ctime tick")
        original = fake.read_bytes()
        edited = original.replace(b"import json, os, sys", b"import json,os, sys ")
        assert len(edited) == len(original) and edited != original
        fake.write_bytes(edited)
        os.utime(fake, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = fake.lstat()
        if after.st_ctime_ns // 10**9 == before.st_ctime_ns // 10**9:
            break
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert after.st_ctime_ns // 10**9 == before.st_ctime_ns // 10**9, "every attempt crossed a second boundary"
    assert after.st_ctime_ns != before.st_ctime_ns
    proc, dump = _run_launcher(tmp_path, host=str(fake), identity=identity)
    assert proc.returncode == 126, proc.stderr
    assert "changed since its version probe" in proc.stderr
    assert not dump.exists()


# --- no absolute host path in refusal or diagnostic text (#10500) -----------

_ABSOLUTE_PATH = re.compile(r"(?<![\w.~<-])/[\w.-]")


def _assert_path_free(text: str, *paths: Path) -> None:
    for path in paths:
        assert str(path) not in text
    assert not _ABSOLUTE_PATH.search(text), text


def test_launcher_refusals_name_no_absolute_host_path(launcher_checkouts, monkeypatch):
    checkouts = launcher_checkouts
    messages = []

    def refuse() -> None:
        messages.append(str(_launcher_refusal()))

    checkouts.launcher.chmod(0o775)
    refuse()
    checkouts.launcher.chmod(0o755)
    (checkouts.package / "agent_runtime").chmod(0o777)
    refuse()
    (checkouts.package / "agent_runtime").chmod(0o755)
    checkouts.root.chmod(0o777)
    refuse()
    checkouts.root.chmod(0o700)
    checkouts.copies.mkdir(mode=0o700)
    checkouts.copies.chmod(0o777)
    refuse()
    checkouts.copies.chmod(0o700)
    checkouts.launcher.unlink()
    refuse()
    assert len(messages) == 5
    for message in messages:
        _assert_path_free(message, checkouts.root)


def test_host_refusals_and_post_run_text_name_no_absolute_host_path(host, tmp_path, monkeypatch):
    messages = []
    executable = host.install("2.1.327 (Claude Code)", name="2.1.327")
    messages.append(str(_refusal(model=CURRENT_OPUS)))
    executable = host.install("no version here", name="2.1.300")
    messages.append(str(_refusal(model=None)))
    executable.chmod(0o777)
    messages.append(str(_refusal(model=None)))
    executable.chmod(0o755)
    (host.root / "share").chmod(0o777)
    messages.append(str(_refusal(model=None)))
    (host.root / "share").chmod(0o755)

    def remove_then_spawn(argv, **kwargs):
        Path(argv[0]).unlink()
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr("lu_machinery.utils.claude_version.run_version_probe", remove_then_spawn)
    messages.append(str(_refusal(model=None)))
    monkeypatch.setattr(claude_module, "_default_claude_bin", lambda: str(tmp_path / "gone" / "claude"))
    messages.append(str(_refusal(model=None)))
    for message in messages:
        _assert_path_free(message, tmp_path)

    executable = host.install()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setattr(acpx_module, "_CLAUDE_ACP_LAUNCHER_COPY_BASE", tmp_path / "copies")
    plan = _plan(executable)
    plan.metadata["claude_code_launcher"] = str(tmp_path / "copies" / "launch-x" / _LAUNCHER_REL)
    failed = AcpxClaudeShadowAdapter().parse_response(
        stdout=_failed_stream(),
        stderr=f"spawn {plan.metadata['claude_code_launcher']} EACCES; host {executable}",
        returncode=1,
        output_file=None,
        plan=plan,
    )
    assert failed.ok is False
    _assert_path_free(failed.stderr_excerpt or "", tmp_path)
    assert "<acp-launcher-copy>" in (failed.stderr_excerpt or "")
    _edit_in_place(executable)
    _assert_path_free(_parse(plan, _ok_stream()).stderr_excerpt, tmp_path)


def test_paths_are_redacted_before_the_excerpt_is_bounded(host, tmp_path, monkeypatch):
    """A path that crosses the 500-character excerpt limit leaves no prefix behind."""
    executable = host.install()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setattr(acpx_module, "_CLAUDE_ACP_LAUNCHER_COPY_BASE", tmp_path / "copies")
    launcher = tmp_path / "copies" / "launch-abcdefgh" / _LAUNCHER_REL
    paths = f"{launcher} {launcher.parents[1]} {executable} "
    for pad in range(len(paths) + 1):
        plan = _plan(executable)
        plan.metadata["claude_code_launcher"] = str(launcher)
        parsed = AcpxClaudeShadowAdapter().parse_response(
            stdout=_failed_stream(),
            stderr="e" * pad + paths * 12,
            returncode=1,
            output_file=None,
            plan=plan,
        )
        assert parsed.ok is False
        assert len(parsed.stderr_excerpt) <= 500
        _assert_path_free(parsed.stderr_excerpt, tmp_path)
        if pad == 0:
            assert "<acp-launcher-copy>" in parsed.stderr_excerpt
