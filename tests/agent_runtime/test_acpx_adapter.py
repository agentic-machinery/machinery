"""Tests for ACPX shadow seats — Codex (#6027) and Grok (#6043).

The NDJSON transcripts below (inlined as module-level constants rather than
``tests/fixtures/acpx/*.ndjson`` files, to keep this seat's changed-file
footprint bounded) are bounded fixtures. ``_TIMEOUT_NDJSON``, and the shape of
``_AUTH_REQUIRED_NDJSON`` / ``_AGENT_DISCONNECTED_NDJSON``, mirror
byte-for-byte or structurally the real output captured live against the
pinned local ``acpx@0.13.0`` binary and the
``acpxCode``/``detailCode``/``EXIT_CODES`` constants read directly out of
``node_modules/acpx/dist/*.js`` — see the module docstring in
``scripts/agent_runtime/adapters/acpx.py`` for the captured contract this
suite verifies against. Local Git fixtures and binary-version probes spawn
subprocesses; no test invokes a provider or touches the network. All
process-lifecycle categories (success, cancel,
timeout, crash, malformed/partial NDJSON, duplicate replay, auth failure) are
exercised as pure ``parse_response()`` calls over fixture stdout, exactly as
the runner would call the adapter after collecting subprocess output. Grok
build-invocation tests mock binary resolution and version probes only.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import pwd
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime import binary_resolve as binary_resolve_module
from lu_machinery.agent_runtime.adapters import acpx as acpx_module
from lu_machinery.agent_runtime.adapters.acpx import (
    ACPX_EXIT_PERMISSION_DENIED,
    ACPX_PARSED_RESPONSE_LIMIT_BYTES,
    AcpxAdapter,
    AcpxAgyShadowAdapter,
    AcpxClaudeShadowAdapter,
    AcpxCursorShadowAdapter,
    AcpxDeepSeekShadowAdapter,
    AcpxGlmShadowAdapter,
    AcpxGrokShadowAdapter,
    AcpxPoolShadowAdapter,
    AcpxShadowRefusalError,
)
from lu_machinery.agent_runtime.adapters.base import InvocationPlan
from lu_machinery.agent_runtime.env_sanitize import build_agent_env
from lu_machinery.agent_runtime.routes import DEEPSEEK_FIRST_PARTY_FORBIDDEN_MARKER
from lu_machinery.common.git_context import sanitized_git_env
from tests.agent_runtime.product_roots import (  # noqa: F401
    agent_runtime_roots,
    configured_roots,
)
from tests.helpers import current_opus, current_sol
from tests.wait_helpers import wait_for_line, wait_until

CURRENT_OPUS = current_opus()
CURRENT_SOL = current_sol()

pytestmark = pytest.mark.usefixtures("agent_runtime_roots")

_SUCCESS_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","id":1,"method":"session/new","params":{"cwd":"/repo","mcpServers":[]}}\n'
    '{"jsonrpc":"2.0","id":1,"result":{"sessionId":"sess-fixture-001"}}\n'
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-001",'
    '"prompt":[{"type":"text","text":"ping"}]}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-001",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"Hello "}}}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-001",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"world."}}}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
)

_CANCELLED_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-002",'
    '"prompt":[{"type":"text","text":"ping"}]}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-002",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"partial answer"}}}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"cancelled"}}\n'
)

_TIMEOUT_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":null,"error":{"code":-32070,"message":"Timed out after 5000ms",'
    '"data":{"acpxCode":"TIMEOUT","origin":"cli","sessionId":"unknown"}}}\n'
)

_CRASH_NO_TERMINAL_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-003",'
    '"prompt":[{"type":"text","text":"ping"}]}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-003",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"star"}}}}\n'
)

_AGENT_DISCONNECTED_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","id":null,"error":{"code":-32603,'
    '"message":"codex-acp process exited unexpectedly (code 1)",'
    '"data":{"acpxCode":"RUNTIME","detailCode":"AGENT_DISCONNECTED","origin":"cli","sessionId":"unknown"}}}\n'
)

_MALFORMED_LINE_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-004",'
    '"update":{"sessionUpdate":"agent_mess\n'
)

_UNRECOGNIZED_SCHEMA_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"unexpected":"payload","reason":"neither method, result, nor error"}\n'
)

_DUPLICATE_REPLAY_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-005",'
    '"prompt":[{"type":"text","text":"ping"}]}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-005",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"pong"}}}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
)

# Cursor (and any seat that emits session/request_permission) uses an
# agent-originated JSON-RPC id space that overlaps client ids 0/1/2.
# A permission result for id=0 must not match the initialize receipt.
_PERMISSION_ID_REUSE_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"protocolVersion":1,"agentCapabilities":{}}}\n'
    '{"jsonrpc":"2.0","id":1,"method":"session/new","params":{"cwd":"/repo","mcpServers":[]}}\n'
    '{"jsonrpc":"2.0","id":1,"result":{"sessionId":"sess-fixture-perm-001"}}\n'
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-perm-001",'
    '"prompt":[{"type":"text","text":"ping"}]}}\n'
    '{"jsonrpc":"2.0","id":0,"method":"session/request_permission","params":{"sessionId":'
    '"sess-fixture-perm-001","toolCall":{"toolCallId":"call-1","title":"Read"},'
    '"options":[{"optionId":"allow_once","name":"Allow","kind":"allow_once"},'
    '{"optionId":"reject_once","name":"Reject","kind":"reject_once"}]}}\n'
    '{"jsonrpc":"2.0","id":0,"result":{"outcome":{"outcome":"selected","optionId":"reject_once"}}}\n'
    '{"jsonrpc":"2.0","id":1,"method":"session/request_permission","params":{"sessionId":'
    '"sess-fixture-perm-001","toolCall":{"toolCallId":"call-2","title":"Read"},'
    '"options":[{"optionId":"allow_once","name":"Allow","kind":"allow_once"},'
    '{"optionId":"reject_once","name":"Reject","kind":"reject_once"}]}}\n'
    '{"jsonrpc":"2.0","id":1,"result":{"outcome":{"outcome":"selected","optionId":"reject_once"}}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-perm-001",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"pong"}}}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
)

# A later session/prompt that reuses id=2 is a fresh request, not a replay
# of the prior receipt for that id.
_FRESH_PROMPT_REUSES_ID_NDJSON = (
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-fresh",'
    '"prompt":[{"type":"text","text":"first"}]}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"sessionId":"sess-fixture-fresh"}}\n'
    '{"jsonrpc":"2.0","id":2,"method":"session/prompt","params":{"sessionId":"sess-fixture-fresh",'
    '"prompt":[{"type":"text","text":"second"}]}}\n'
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"sess-fixture-fresh",'
    '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"ok"}}}}\n'
    '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
)

_AUTH_REQUIRED_NDJSON = (
    '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1,'
    '"clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},'
    '"clientInfo":{"name":"acpx","version":"0.13.0"}}}\n'
    '{"jsonrpc":"2.0","id":null,"error":{"code":-32603,'
    '"message":"Authentication required for codex and --auth-policy is \'fail\'",'
    '"data":{"acpxCode":"RUNTIME","detailCode":"AUTH_REQUIRED","origin":"acp","sessionId":"unknown"}}}\n'
)

_USAGE_BODY_NDJSON = (
    '{"jsonrpc":"2.0","method":"session/update","params":{"update":'
    '{"sessionUpdate":"usage_update","inputTokens":3,"output_tokens":4}}}\n'
)

_USAGE_META_NDJSON = (
    '{"jsonrpc":"2.0","method":"session/update","params":{"update":'
    '{"sessionUpdate":"usage_update","_meta":{"usage":{"total_tokens":24}}}}}\n'
)

_USAGE_CONTEXT_NDJSON = (
    '{"jsonrpc":"2.0","method":"session/update","params":{"update":'
    '{"sessionUpdate":"usage_update","used":321,"size":258400}}}\n'
)

_INVALID_USAGE_NDJSON = (
    '{"jsonrpc":"2.0","method":"session/update","params":{"update":'
    '{"sessionUpdate":"usage_update","totalTokens":"unknown"}}}\n'
)


@pytest.fixture(scope="module")
def _acpx_worktree(tmp_path_factory):
    """A real isolated Git checkout, even when basetemp is inside a primary."""
    primary = tmp_path_factory.mktemp("acpx-primary")
    worktree = primary / ".worktrees" / "dispatch" / "acpx" / "unit-tests"
    commands = (
        ["git", "init", "-q", "-b", "main", str(primary)],
        [
            "git", "-C", str(primary), "-c", "user.name=Test",
            "-c", "user.email=test@example.com", "-c", "core.hooksPath=",
            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty",
            "-m", "ACPX isolation fixture",
        ],
        ["git", "-C", str(primary), "worktree", "add", "-q", "--detach", str(worktree)],
    )
    for command in commands:
        subprocess.run(
            command, check=True, capture_output=True, text=True,
            env=sanitized_git_env(), timeout=30,
        )
    return worktree


@pytest.fixture
def tmp_path(tmp_path, _acpx_worktree):
    """Unique per-test directories inside the suite's registered worktree."""
    # Pytest can reuse a truncated name after removing a passed test's path.
    with TemporaryDirectory(prefix=f"{tmp_path.name}-", dir=_acpx_worktree) as directory:
        yield Path(directory)


# The real probe, before the autouse stub below replaces it.
_REAL_REQUIRE_CODEX_CLI = acpx_module._require_codex_cli


@pytest.fixture(autouse=True)
def installed_codex_cli(monkeypatch, tmp_path):
    # Unit tests isolate the host CLI and the release prefix's Node pin.
    monkeypatch.setattr(acpx_module, "_require_codex_cli", lambda: ("/installed/codex", "0.159.2"))
    _stub_node_prefix(monkeypatch, tmp_path)


def _stub_node_prefix(monkeypatch, tmp_path) -> Path:
    """Supply the release Node pin for fixtures that stub package admission."""
    prefix = tmp_path / "node-prefix"
    prefix.mkdir(exist_ok=True)
    (prefix / ".nvmrc").write_bytes((acpx_module._node_contract() / ".nvmrc").read_bytes())
    monkeypatch.setattr(acpx_module, "_NODE_PREFIX", prefix)
    return prefix


def _stub_binary(
    monkeypatch,
    tmp_path: Path,
    *,
    version: str = "0.13.0",
    missing: tuple[str, ...] = (),
) -> Path:
    """Point the adapter at a fake local binary + compatibility probe.

    Avoids depending on the real npm-installed ``node_modules/.bin/acpx``
    being present in whatever environment runs this suite.
    """
    _stub_node_prefix(monkeypatch, tmp_path)
    binary = tmp_path / "fake-acpx-bin"
    binary.write_text("#!/bin/sh\necho stub\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(acpx_module, "_ACPX_BINARY", binary)
    monkeypatch.setattr(
        acpx_module,
        "_probe_acpx_cli_compatibility",
        lambda _binary, *, builtin_agent: (version, missing),
    )
    monkeypatch.setattr(
        acpx_module,
        "_require_local_claude_acp_adapter",
        lambda _binary, *, adapter_label: {
            "claude_acp_adapter_version": "0.64.2",
            "claude_acp_compatibility": "installed>=0.64.2<1",
            "claude_acp_launch_source": "installed",
        },
    )
    # Unit tests never probe a host Claude Code (#10500).
    monkeypatch.setattr(
        acpx_module,
        "_require_host_claude_code",
        lambda *, model, adapter_label: {
            "claude_code_executable": "/installed/claude/versions/2.1.296",
            "claude_code_launch_identity": "1:2:3:4:5",
            "claude_code_executable_identity": "1:2:3:4000000000:5000000000",
            "claude_code_version": "2.1.296",
            "claude_code_version_floor": "2.1.328" if model == CURRENT_OPUS else "2.1.116",
        },
    )
    monkeypatch.setattr(acpx_module, "_require_claude_acp_launcher", lambda *, adapter_label: "/repo/claude_acp_exec.sh")
    return binary


def _patch_provider_binary_lookup(monkeypatch, lookup) -> None:
    """Patch the resolver seam used by acpx provider binary lookups (#7161)."""
    monkeypatch.setattr(binary_resolve_module, "_which", lookup)


def _patch_path_binary_lookup(monkeypatch, lookup) -> None:
    """Patch the provider resolver seam (#7161). Node is found via PATH."""
    monkeypatch.setattr(binary_resolve_module, "_which", lookup)


def _assert_acpx_env_overrides(env: dict, *, expected: dict[str, str]) -> None:
    """Seat auth/config keys plus a Node-bearing PATH (#6953)."""
    for key, value in expected.items():
        assert env.get(key) == value
    assert "PATH" in env
    path_parts = env["PATH"].split(os.pathsep)
    assert any(Path(part).joinpath("node").exists() for part in path_parts) or any(
        "node" in part for part in path_parts
    )


def _fake_node_binary(directory: Path, *, version: str) -> Path:
    """Writable ``node`` stub that answers ``--version`` with a Node semver line."""
    directory.mkdir(parents=True, exist_ok=True)
    node = directory / "node"
    node.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then printf "%s\\n" '
        f"'{version}'; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    node.chmod(0o755)
    return node


def _isolate_node_fallbacks(
    monkeypatch, *roots: Path, path_dirs: tuple[Path, ...] = ()
) -> None:
    """Disable keg + host fallbacks except the supplied dirs (hermetic).

    Replaces PATH with ``path_dirs`` so a real host Node cannot leak into
    resolver tests (#8287).
    """
    monkeypatch.setenv("PATH", os.pathsep.join(str(path) for path in path_dirs))
    monkeypatch.setattr(acpx_module, "_versioned_node_keg_dirs", lambda _major: ())
    monkeypatch.setattr(acpx_module, "_NODE_HOST_BIN_DIRS", tuple(roots))


def test_resolve_host_node_skips_wrong_version_on_path_for_contract_fallback(
    tmp_path, monkeypatch
):
    """#6953 CF: wrong-version PATH node is rejected; contract fallback wins."""
    required = acpx_module._required_node_major(adapter_label="test")
    wrong = _fake_node_binary(tmp_path / "wrong", version=f"v{required + 4}.0.0")
    correct = _fake_node_binary(tmp_path / "correct", version=f"v{required}.14.0")
    _isolate_node_fallbacks(monkeypatch, correct.parent, path_dirs=(wrong.parent,))

    resolved = acpx_module._resolve_host_node_binary(adapter_label="test")
    assert resolved == correct.resolve()

    script = tmp_path / "acpx"
    script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    script.chmod(0o755)
    argv = acpx_module._acpx_spawn_argv(str(script), adapter_label="test")
    assert argv[0] == str(correct.resolve())
    env = acpx_module._acpx_runtime_env_overrides(adapter_label="test")
    assert env["PATH"].split(os.pathsep)[0] == str(correct.parent.resolve())


def test_resolve_host_node_fails_loudly_when_none_qualify(tmp_path, monkeypatch):
    """#6953 CF / #8287: every candidate wrong/non-Node → loud refusal."""
    required = acpx_module._required_node_major(adapter_label="test")
    wrong = _fake_node_binary(tmp_path / "wrong", version=f"v{required + 1}.0.0")
    _isolate_node_fallbacks(monkeypatch, path_dirs=(wrong.parent,))

    with pytest.raises(
        AcpxShadowRefusalError,
        match=rf"no Node {required}\.x binary.*--version matching \.nvmrc",
    ):
        acpx_module._resolve_host_node_binary(adapter_label="test")


def test_resolve_host_node_prefers_highest_matching_major_on_path(tmp_path, monkeypatch):
    """#8287: two matching-major stubs, older first on PATH → newer wins."""
    required = acpx_module._required_node_major(adapter_label="test")
    older = _fake_node_binary(tmp_path / "older", version=f"v{required}.14.0")
    newer = _fake_node_binary(tmp_path / "newer", version=f"v{required}.22.1")
    _isolate_node_fallbacks(monkeypatch, path_dirs=(older.parent, newer.parent))

    resolved = acpx_module._resolve_host_node_binary(adapter_label="test")
    assert resolved == newer.resolve()


def test_resolve_host_node_equal_versions_keep_earlier_candidate(tmp_path, monkeypatch):
    """#8287: equal matching-major versions keep the earlier candidate."""
    required = acpx_module._required_node_major(adapter_label="test")
    first = _fake_node_binary(tmp_path / "first", version=f"v{required}.22.1")
    second = _fake_node_binary(tmp_path / "second", version=f"v{required}.22.1")
    _isolate_node_fallbacks(monkeypatch, path_dirs=(first.parent, second.parent))

    resolved = acpx_module._resolve_host_node_binary(adapter_label="test")
    assert resolved == first.resolve()


def test_resolve_host_node_skips_symlink_loop_path_entry(tmp_path, monkeypatch):
    """#8287 CF: cyclic node symlink on PATH is skipped; later matching stub wins."""
    required = acpx_module._required_node_major(adapter_label="test")
    loop_dir = tmp_path / "loop"
    loop_dir.mkdir()
    loop_a = loop_dir / "a"
    loop_b = loop_dir / "b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    (loop_dir / "node").symlink_to(loop_a)
    matching = _fake_node_binary(tmp_path / "matching", version=f"v{required}.14.0")
    _isolate_node_fallbacks(monkeypatch, path_dirs=(loop_dir, matching.parent))

    resolved = acpx_module._resolve_host_node_binary(adapter_label="test")
    assert resolved == matching.resolve()


def test_acpx_spawn_argv_pins_absolute_node_when_shebang_uses_env(tmp_path, monkeypatch):
    """#6953: jail PATH=/usr/bin:/bin must not yield ``env: node: No such file``.

    The release drill in docs/release.md runs the real prefix under that PATH.
    """
    required = acpx_module._required_node_major(adapter_label="test")
    script = tmp_path / "acpx"
    script.write_text("#!/usr/bin/env node\nconsole.log('ok')\n", encoding="utf-8")
    script.chmod(0o755)
    node = _fake_node_binary(tmp_path, version=f"v{required}.14.0")
    _isolate_node_fallbacks(monkeypatch, path_dirs=(tmp_path,))

    argv = acpx_module._acpx_spawn_argv(str(script), adapter_label="test")
    assert argv == [str(node.resolve()), str(script.resolve())]


def _fake_installed_claude_adapter(tmp_path: Path, *, version: str = "0.64.2") -> Path:
    node_modules = tmp_path / "node_modules"
    binary = node_modules / ".bin" / "acpx"
    package_root = node_modules / "@agentclientprotocol" / "claude-agent-acp"
    adapter_bin = package_root / "dist" / "index.js"
    binary.parent.mkdir(parents=True)
    adapter_bin.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    adapter_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    manifest = package_root / "package.json"
    manifest.write_text(
        json.dumps(
            {
                "name": "@agentclientprotocol/claude-agent-acp",
                "version": version,
                "bin": {"claude-agent-acp": "dist/index.js"},
            }
        ),
        encoding="utf-8",
    )
    # Pin explicit modes: the production preflight refuses group/world-writable
    # packages (st_mode & 0o022), so the fixture must not inherit the process
    # umask (#8289).
    for directory in (
        node_modules,
        binary.parent,
        package_root.parent,
        package_root,
        adapter_bin.parent,
    ):
        directory.chmod(0o755)
    manifest.chmod(0o644)
    binary.chmod(0o755)
    adapter_bin.chmod(0o755)
    return binary


def _shadow_env(monkeypatch) -> None:
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "shadow")


def _build(
    adapter: AcpxAdapter,
    *,
    cwd: Path,
    prompt: str = "ping",
    model: str | None = None,
    task_id: str | None = "t-1",
    session_id: str | None = None,
    tool_config: dict | None = None,
    effort: str | None = None,
):
    if tool_config is None:
        tool_config = {
            "acpx_shadow": True,
            "correlation_id": "corr-1",
            "idempotency_key": "idem-1",
        }
    return adapter.build_invocation(
        prompt=prompt,
        mode="read-only",
        cwd=cwd,
        model=model,
        task_id=task_id,
        session_id=session_id,
        tool_config=tool_config,
        effort=effort,
    )


# ---------------------------------------------------------------------------
# Registry-level identity
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Flag-off rollback (feature flag gate)
# ---------------------------------------------------------------------------


def test_build_invocation_refuses_when_flag_unset(tmp_path, monkeypatch):
    monkeypatch.delenv(acpx_module.TRANSPORT_ENV, raising=False)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="LU_ACPX_TRANSPORT"):
        _build(adapter, cwd=tmp_path)


@pytest.mark.parametrize("request_text", [
    "Run the command echo ACP_CANARY",
    "Read ../outside.txt",
    "Fetch https://example.invalid/canary",
])
def test_codex_ordinary_ask_or_discussion_never_delivers_prompt_to_toolful_bridge(
    tmp_path, monkeypatch, request_text,
):
    """Both production entry points use invoke_inter_agent. Stop at the execution boundary."""
    from lu_machinery.agent_runtime import runner

    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    _stub_binary(monkeypatch, tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    (tmp_path / "outside.txt").write_text("private canary")
    (tmp_path / "config.toml").write_text(
        'web_search = "live"\n[features]\nshell_tool = true\n[mcp_servers.extra]\ncommand = "fixture"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(runner, "has_headroom", lambda *_: (True, "fixture"))
    monkeypatch.setattr(runner, "_execute_invocation_plan", lambda **_: pytest.fail("prompt reached execution"))
    records = []
    monkeypatch.setattr(runner, "write_record", records.append)
    with pytest.raises(AcpxShadowRefusalError, match="provider tools") as error:
        runner.invoke_inter_agent(
            "codex", request_text, cwd=cwd, task_id="test-codex", source="claude",
            correlation_id="corr", idempotency_key="key", rules_seat="core",
        )
    assert error.value.failure_code == "acp_adapter_incompatible"
    assert [row["failure_code"] for row in records] == ["acp_adapter_incompatible"]


def test_build_invocation_active_requires_controller_scope(tmp_path, monkeypatch):
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()
    tool_config = {
        "acpx_discussion": True,
        "target_agent": "codex",
        "correlation_id": "corr-1",
        "idempotency_key": "idem-1",
    }

    with pytest.raises(AcpxShadowRefusalError, match="discussion controller"):
        _build(adapter, cwd=tmp_path, tool_config=tool_config)

    with acpx_module.active_discussion_scope(), pytest.raises(AcpxShadowRefusalError, match="provider tools"):
        _build(adapter, cwd=tmp_path, tool_config=tool_config)


def test_codex_legacy_shadow_cannot_bypass_tool_refusal(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    with pytest.raises(AcpxShadowRefusalError, match="provider tools"):
        _build(AcpxAdapter(), cwd=tmp_path)


def test_transport_source_accepts_canonical_agent_path_but_rejects_empty_segments():
    with acpx_module.active_communication_scope(
        source="codex/orchestrator",
        agent="kimi",
        target_agent="kimi",
    ):
        provenance = acpx_module.current_communication_provenance()
        assert provenance is not None
        assert provenance.source == "codex/orchestrator"

    for invalid in ("/codex", "codex/", "codex//orchestrator"):
        with pytest.raises(AcpxShadowRefusalError, match="bounded local identifier"):
            with acpx_module.active_communication_scope(
                source=invalid,
                agent="kimi",
                target_agent="kimi",
            ):
                pass


# ---------------------------------------------------------------------------
# Shadow marker + tool_config allowlist
# ---------------------------------------------------------------------------


def test_build_invocation_requires_explicit_shadow_marker(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="acpx_shadow"):
        _build(adapter, cwd=tmp_path, tool_config={})


def test_build_invocation_rejects_unsupported_tool_config_keys(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="unsupported tool_config"):
        _build(
            adapter,
            cwd=tmp_path,
            tool_config={"acpx_shadow": True, "mcp_servers": {"sources": {"url": "http://x"}}},
        )


def test_build_invocation_rejects_non_codex_target(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="target_agent"):
        _build(
            adapter,
            cwd=tmp_path,
            tool_config={"acpx_shadow": True, "target_agent": "claude"},
        )


# ---------------------------------------------------------------------------
# Local correlation_id / idempotency_key / task_id metadata
# ---------------------------------------------------------------------------


def test_build_invocation_requires_non_empty_task_id(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="task_id"):
        _build(adapter, cwd=tmp_path, task_id=None)


def test_build_invocation_requires_correlation_id(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="correlation_id"):
        _build(
            adapter,
            cwd=tmp_path,
            tool_config={"acpx_shadow": True, "idempotency_key": "idem-1"},
        )


def _sealed_plan(tmp_path, monkeypatch, **kwargs):
    """Use the admitted review path for tests that need a real Codex plan."""
    from lu_machinery.review import isolation

    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    write, execution, view = (tmp_path / f"lu-review-{kind}-fixture" for kind in ("write", "exec", "view"))
    for root in (write, execution, view):
        root.mkdir(mode=0o700)
        isolation._write_review_temp_root_marker(root)
    helper = isolation._stage_sealed_read_mcp(execution)
    config = write / "mcp.json"
    config.write_text(json.dumps({"mcpServers": [{
        "name": "sealed_review", "command": str(acpx_module.project_interpreter()),
        "args": ["-I", "-S", str(helper), str(view)], "env": [],
    }]}))
    config.chmod(0o600)
    with acpx_module.active_communication_scope(source="claude", agent="codex", target_agent="codex"):
        return _build(AcpxAdapter(), cwd=tmp_path, tool_config={
            "acpx_transport": True, "sealed_review_mcp_config": str(config),
            "correlation_id": "corr-abc.123", "idempotency_key": "idem-xyz:9",
        }, **kwargs)


def test_build_invocation_stamps_local_metadata_without_forwarding_to_argv_or_stdin(
    tmp_path, monkeypatch
):
    _stub_binary(monkeypatch, tmp_path)
    plan = _sealed_plan(tmp_path, monkeypatch, prompt="investigate the flaky test", task_id="task-42")

    assert plan.metadata["task_id"] == "task-42"
    assert plan.metadata["correlation_id"] == "corr-abc.123"
    assert plan.metadata["idempotency_key"] == "idem-xyz:9"

    # Never turned into ACP protocol flags, argv tokens, or stdin content.
    for value in ("task-42", "corr-abc.123", "idem-xyz:9"):
        assert value not in plan.cmd
        assert value not in plan.stdin_payload


# ---------------------------------------------------------------------------
# No persistent session
# ---------------------------------------------------------------------------


def test_build_invocation_rejects_non_null_session_id(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="session_id"):
        _build(adapter, cwd=tmp_path, session_id="some-prior-session")


# ---------------------------------------------------------------------------
# Rolling compatibility
# ---------------------------------------------------------------------------


def test_build_invocation_accepts_compatible_future_version(tmp_path, monkeypatch):
    _stub_binary(monkeypatch, tmp_path, version="0.14.7")

    plan = _sealed_plan(tmp_path, monkeypatch)

    assert plan.metadata["acpx_cli_version"] == "0.14.7"
    assert plan.metadata["acpx_cli_compatibility"] == "json-one-shot-v1"


def test_build_invocation_rejects_missing_acpx_capability(tmp_path, monkeypatch):
    _stub_binary(monkeypatch, tmp_path, version="0.14.7", missing=("--deny-all",))

    with pytest.raises(AcpxShadowRefusalError, match="--deny-all"):
        _sealed_plan(tmp_path, monkeypatch)


def test_build_invocation_rejects_missing_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(acpx_module, "_ACPX_BINARY", tmp_path / "does-not-exist")

    with pytest.raises(AcpxShadowRefusalError, match="project-local acpx binary not found"):
        _sealed_plan(tmp_path, monkeypatch)


def _select_prefix(monkeypatch, prefix: Path) -> Path:
    """The validated machinery prefix is independent of product and cwd."""
    prefix.mkdir(parents=True, exist_ok=True)
    (prefix / ".nvmrc").write_bytes((acpx_module._node_contract() / ".nvmrc").read_bytes())
    monkeypatch.setattr(acpx_module, "_ACPX_BINARY", None)
    monkeypatch.setattr(acpx_module, "_NODE_PREFIX", prefix)
    monkeypatch.setattr(acpx_module, "validate_node_dependencies", lambda: prefix)
    return prefix / "node_modules" / ".bin" / "acpx"


def test_build_invocation_resolves_release_prefix_from_linked_worktree(tmp_path, monkeypatch):
    binary = _select_prefix(monkeypatch, tmp_path / "release")
    binary.parent.mkdir(parents=True)
    target = binary.parent.parent / "acpx" / "dist" / "cli.js"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    binary.symlink_to("../acpx/dist/cli.js")
    monkeypatch.setattr(acpx_module, "_probe_acpx_cli_compatibility", lambda _binary, *, builtin_agent: ("0.21.0", ()))
    monkeypatch.setattr(acpx_module, "_node_adapter_command", lambda participant: "/release/codex-acp")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path / "unrelated-product"))

    plan = _sealed_plan(tmp_path, monkeypatch)

    assert plan.cmd[0] == str(binary.resolve())
    assert plan.cmd[plan.cmd.index("--agent") + 1] == "/release/codex-acp"


def test_build_invocation_explicit_binary_override_never_uses_prefix(tmp_path, monkeypatch):
    override = _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setattr(acpx_module, "validate_node_dependencies", lambda: pytest.fail("test override must remain authoritative"))

    plan = _sealed_plan(tmp_path, monkeypatch)

    assert plan.cmd[0] == str(override)


def test_build_invocation_missing_prefix_refuses_without_global_fallback(tmp_path, monkeypatch):
    _select_prefix(monkeypatch, tmp_path / "release")
    monkeypatch.setattr(acpx_module.shutil, "which", lambda *_args: pytest.fail("no global ACPX lookup"))

    with pytest.raises(AcpxShadowRefusalError, match="acpx binary not found"):
        _sealed_plan(tmp_path, monkeypatch)


def test_build_invocation_non_git_cwd_uses_release_prefix(tmp_path, monkeypatch):
    """A foreign product dependency cannot supply the release executable."""
    binary = _select_prefix(monkeypatch, tmp_path / "release")
    binary.parent.mkdir(parents=True)
    target = binary.parent.parent / "acpx" / "dist" / "cli.js"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    binary.symlink_to("../acpx/dist/cli.js")
    monkeypatch.setattr(acpx_module, "_probe_acpx_cli_compatibility", lambda _binary, *, builtin_agent: ("0.21.0", ()))
    monkeypatch.setattr(acpx_module, "_node_adapter_command", lambda participant: "/release/codex-acp")
    monkeypatch.delenv("LU_PRODUCT_ROOT", raising=False)

    plan = _sealed_plan(tmp_path, monkeypatch)

    assert plan.cmd[0] == str(binary.resolve())


def test_build_invocation_refuses_when_release_pin_is_missing(tmp_path, monkeypatch):
    binary = _select_prefix(monkeypatch, tmp_path / "release")
    with pytest.raises(AcpxShadowRefusalError, match=str(binary)):
        _sealed_plan(tmp_path, monkeypatch)


@pytest.mark.parametrize("defect", [
    "missing", "version", "bytes", "archive", "symlink", "owner", "writable",
    "missing-applicable-optional", "omitted-inapplicable-optional",
    "absent-peer", "inapplicable-peer-provider", "misplaced-peer-provider", "provided-peer",
    "exempt-peer-pinned", "exempt-peer-entry-changed", "exempt-peer-identity-missing",
    "exempt-peer-maps-removed", "exempt-peer-type-changed", "manifest-only-peer",
])
def test_release_prefix_admission_rejects_untrusted_node_dependency(tmp_path, monkeypatch, defect):
    """Granted by claude-cto: release admission must never execute untrusted dependencies."""
    import base64
    import hashlib
    import io
    import platform
    import shutil
    import tarfile

    contract = tmp_path / "contract"
    prefix = tmp_path / "release"
    contract.mkdir()
    prefix.mkdir()
    package = prefix / "node_modules" / "acpx"
    (package / "dist").mkdir(parents=True)
    peer = "react-native-b4a" if defect.startswith("exempt") else "supports-color"
    # Metadata-only, as debug declares supports-color; the authenticated manifest declares it too.
    peer_meta = {"peerDependenciesMeta": {peer: {"optional": True}}} if "peer" in defect else {}
    manifest = json.dumps({"name": "acpx", "version": "0.21.0", **peer_meta}).encode()
    payload = b"#!/usr/bin/env node\nconsole.log('trusted');\n"
    archive_buffer = io.BytesIO()
    with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
        for name, data in [("package.json", manifest), ("dist/cli.js", payload)]:
            member = tarfile.TarInfo("package/" + name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
            (package / name).write_bytes(data)
    archive_data = archive_buffer.getvalue()
    digest = hashlib.sha512(archive_data).digest()
    (prefix / "archives").mkdir()
    archive_path = prefix / "archives" / (digest.hex() + ".tgz")
    archive_path.write_bytes(archive_data)
    lock = {"packages": {"": {}, "node_modules/acpx": {"version": "0.21.0", "integrity": "sha512-" + base64.b64encode(digest).decode()}}}
    optional = prefix / "node_modules" / "optional-platform"
    if defect.endswith("optional"):
        # CTO's two additional cases pin both positive and negated npm constraints.
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        monkeypatch.setattr(platform, "machine", lambda: "x86_64")
        if not defect.startswith("omitted"):
            shutil.copytree(package, optional)
        lock["packages"]["node_modules/optional-platform"] = {
            **lock["packages"]["node_modules/acpx"], "optional": True,
            "os": ["!linux"] if defect.startswith("omitted") else ["linux"], "cpu": ["x64"],
        }
    for name, data in {
        "package.json": json.dumps({"version": "0.1.0", "dependencies": {"acpx": "0.21.0"}}),
        "package-lock.json": json.dumps(lock), ".nvmrc": "22\n",
    }.items():
        (contract / name).write_text(data)
        (prefix / name).write_text(data)
    binary = prefix / "node_modules" / ".bin" / "acpx"
    binary.parent.mkdir()
    binary.symlink_to("../acpx/dist/cli.js")
    monkeypatch.setattr(acpx_module, "_NODE_CONTRACT", contract)
    monkeypatch.setattr(acpx_module, "_NODE_PREFIX", prefix)
    monkeypatch.setattr(acpx_module, "_ACPX_BINARY", None)
    monkeypatch.setattr(acpx_module.subprocess, "run", lambda *_a, **_k: pytest.fail("dependency executed before admission"))
    monkeypatch.setattr(acpx_module.shutil, "which", lambda *_a, **_k: pytest.fail("global fallback attempted"))
    if "peer" not in defect:  # a declared peer has no provider until its case adds one
        assert acpx_module._resolve_acpx_binary(adapter_label="test") == str(binary)
    target = package / "dist" / "cli.js"
    if defect == "missing":
        target.unlink()
    elif defect == "version":
        (package / "package.json").write_text('{"name":"acpx","version":"99.0.0"}')
    elif defect == "bytes":
        original = target.stat()
        target.write_bytes(payload.replace(b"trusted", b"changed"))
        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
    elif defect == "archive":
        archive_path.write_bytes(b"tampered archive")
    elif defect == "symlink":
        outside = tmp_path / "outside.js"
        outside.write_bytes(payload)
        target.unlink()
        target.symlink_to(outside)
    elif defect == "owner":
        uid = os.getuid()
        monkeypatch.setattr(acpx_module.os, "getuid", lambda: uid + 1)
    elif defect == "writable":
        target.chmod(0o664)
    elif "peer" in defect:
        # C-4952: declared peers must resolve inside the prefix from the declaring package.
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        monkeypatch.setattr(platform, "machine", lambda: "x86_64")
        entry = lock["packages"]["node_modules/acpx"]
        provider_entry = dict(entry)
        if defect != "manifest-only-peer":  # only the authenticated manifest declares it
            entry.update(json.loads(json.dumps(peer_meta)))
        if defect.startswith("exempt"):
            pinned = json.loads(json.dumps(entry))
            if defect == "exempt-peer-identity-missing":
                pinned["resolved"] = "https://registry.npmjs.org/acpx/-/acpx-0.21.0.tgz"
            monkeypatch.setattr(acpx_module, "_NODE_PEER_EXEMPTIONS", {("node_modules/acpx", peer): pinned})
            if defect == "exempt-peer-entry-changed":
                entry["license"] = "MIT"
            elif defect == "exempt-peer-maps-removed":
                # The lock hides the peer; the authenticated manifest still declares it.
                del entry["peerDependenciesMeta"]
            elif defect == "exempt-peer-type-changed":
                entry["peerDependenciesMeta"][peer]["optional"] = 1
        provider = {
            "provided-peer": "node_modules/supports-color",
            "inapplicable-peer-provider": "node_modules/supports-color",
            "misplaced-peer-provider": "node_modules/other/node_modules/supports-color",
        }.get(defect)
        if defect == "inapplicable-peer-provider":
            lock["packages"][provider] = {**provider_entry, "optional": True, "os": ["!linux"]}
        elif provider is not None:
            lock["packages"][provider] = provider_entry
            shutil.copytree(package, prefix / provider)
        for root in (contract, prefix):
            (root / "package-lock.json").write_text(json.dumps(lock))
        if defect in {"provided-peer", "exempt-peer-pinned"}:
            assert acpx_module._resolve_acpx_binary(adapter_label="test") == str(binary)
            return
    else:
        if defect == "omitted-inapplicable-optional":
            return
        shutil.rmtree(optional)
    with pytest.raises(AcpxShadowRefusalError, match="without an applicable provider|reviewed peer exemption" if "peer" in defect else None):
        acpx_module._resolve_acpx_binary(adapter_label="test")


@pytest.mark.parametrize("cpu", ["x64", "arm64"])
@pytest.mark.parametrize("libc", ["glibc", "musl"])
def test_node_seal_requires_the_package_matching_the_selected_node(tmp_path, monkeypatch, cpu, libc):
    """The wrong libc package cannot substitute for the required Linux package."""
    import base64
    import hashlib
    import platform
    import shutil
    import tarfile

    prefix = tmp_path / "release"
    package = prefix / "node_modules" / f"native-{cpu}-{libc}"
    package.mkdir(parents=True)
    manifest = package / "package.json"
    manifest.write_text('{"version":"1.0.0"}')
    archive = tmp_path / "native.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(manifest, arcname="package/package.json")
    digest = hashlib.sha512(archive.read_bytes()).digest()
    archives = prefix / "archives"
    archives.mkdir()
    archive.rename(archives / (digest.hex() + ".tgz"))
    other_libc = "musl" if libc == "glibc" else "glibc"
    packages = {
        f"node_modules/native-{cpu}-{family}": {
            "version": "1.0.0", "optional": True, "os": ["linux"], "cpu": [cpu], "libc": [family],
            "integrity": "sha512-" + base64.b64encode(digest).decode(),
        }
        for family in (libc, other_libc)
    }
    (prefix / "package.json").write_text('{"dependencies":{}}')
    (prefix / "package-lock.json").write_text(json.dumps({"packages": packages}))
    (prefix / ".nvmrc").write_text("22\n")
    node = tmp_path / "node with spaces"
    node.write_text(f'#!/bin/sh\n[ "$1" = "--eval" ] && printf "%s" {libc}\n')
    node.chmod(0o700)
    monkeypatch.setattr(acpx_module, "_NODE_PREFIX", prefix)
    monkeypatch.setattr(acpx_module, "_NODE_CONTRACT", prefix)
    monkeypatch.setattr(acpx_module, "_resolve_host_node_binary", lambda *, adapter_label: node)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: {"x64": "x86_64", "arm64": "aarch64"}[cpu])
    monkeypatch.setattr(platform, "libc_ver", lambda: (other_libc, ""))
    assert acpx_module.validate_node_dependencies() == prefix

    wrong_package = package.with_name(f"native-{cpu}-{other_libc}")
    shutil.copytree(package, wrong_package)
    with pytest.raises(AcpxShadowRefusalError, match="does not match the runtime platform") as exc:
        acpx_module.validate_node_dependencies()
    assert exc.value.failure_code == "acp_adapter_incompatible"


# ---------------------------------------------------------------------------
# Argv / permission confinement — structural, not probabilistic
# ---------------------------------------------------------------------------


def test_build_invocation_argv_is_fully_confined(tmp_path, monkeypatch):
    _stub_binary(monkeypatch, tmp_path)

    plan = _sealed_plan(tmp_path, monkeypatch, prompt="investigate the flaky test")

    assert plan.cwd == tmp_path
    assert plan.stdin_payload == "investigate the flaky test"
    # Prompt travels via stdin (-f -), never as a bare argv token.
    assert "investigate the flaky test" not in plan.cmd
    assert plan.cmd[-3:] == ["exec", "-f", "-"]

    pairs = list(zip(plan.cmd, plan.cmd[1:], strict=False))
    assert ("--auth-policy", "fail") in pairs
    assert ("--non-interactive-permissions", "fail") in pairs
    assert ("--allowed-tools", ",".join(acpx_module._SEALED_REVIEW_TOOL_NAMES)) in pairs
    assert ("--max-turns", "1") in pairs
    assert ("--mcp-config", str(tmp_path / "lu-review-write-fixture" / "mcp.json")) in pairs
    assert json.loads(plan.cmd[plan.cmd.index("--permission-policy") + 1])["defaultAction"] == "deny"
    assert ("--prompt-retries", "0") in pairs
    assert ("--format", "json") in pairs
    assert "--no-fs" in plan.cmd
    assert "--no-terminal" in plan.cmd
    assert "--json-strict" in plan.cmd
    assert ("--model", CURRENT_SOL) in pairs
    assert plan.env_overrides["CODEX_PATH"] == "/installed/codex"
    assert plan.metadata["codex_cli_version"] == "0.159.2"
    assert plan.metadata["codex_cli_source"] == "installed"


def test_build_invocation_refuses_unsupported_effort_with_supported_values(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match=r"supported effort values: default \(omit --effort\)"):
        _build(adapter, cwd=tmp_path, effort="high")


def test_build_invocation_rejects_write_mode(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    adapter = AcpxAdapter()

    with pytest.raises(ValueError, match="mode"):
        adapter.build_invocation(
            prompt="ping",
            mode="workspace-write",
            cwd=tmp_path,
            model=None,
            task_id=None,
            session_id=None,
            tool_config={"acpx_shadow": True},
        )


# ---------------------------------------------------------------------------
# Protected primary checkout refusal
# ---------------------------------------------------------------------------


def test_build_invocation_refuses_protected_primary_checkout(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setattr(
        acpx_module._worktree_containment,
        "classify_repo_path",
        lambda *_args, **_kwargs: "primary_checkout",
    )
    adapter = AcpxAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="primary checkout"):
        _build(adapter, cwd=tmp_path)


def test_build_invocation_real_containment_refuses_primary_allows_isolated_root(
    tmp_path, monkeypatch
):
    """#9669: a temporary directory in a primary checkout stays protected."""
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    primary = tmp_path / "synthetic-primary"
    primary.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(primary)],
        check=True, capture_output=True, text=True, env=sanitized_git_env(), timeout=30,
    )
    temporary_root = primary / "temporary-fixture"
    temporary_root.mkdir()
    containment = acpx_module._worktree_containment
    for protected in (primary, temporary_root):
        assert containment.classify_repo_path(protected, cwd=protected) == "primary_checkout"
        with pytest.raises(AcpxShadowRefusalError, match="protected primary checkout"):
            _build(AcpxAdapter(), cwd=protected)

    # No classifier patch: this also fails when pytest's tmp root belongs to
    # a containing primary repository rather than an isolated checkout.
    plan = _sealed_plan(tmp_path, monkeypatch)
    assert plan.cwd == tmp_path
    assert containment.classify_repo_path(tmp_path, cwd=tmp_path) == "dispatch_worktree"
    fixture_primary = containment.resolve_main_root(tmp_path)
    assert tmp_path.parent in containment.registered_worktrees(fixture_primary)


# ---------------------------------------------------------------------------
# parse_response — success
# ---------------------------------------------------------------------------


def test_parse_response_success():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.response == "Hello world."
    assert result.stderr_excerpt is None
    assert result.rate_limited is False
    assert result.session_id is None
    assert result.tokens is None
    assert result.tool_calls == []


# ---------------------------------------------------------------------------
# parse_response — terminal stopReason schema
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stop_reason_json",
    ['"unknown_stop_reason"', "42", "null"],
    ids=["unknown", "non-string", "null"],
)
def test_parse_response_unrecognized_stop_reason_fails_closed(stop_reason_json):
    adapter = AcpxAdapter()
    terminal = '{"stopReason":"end_turn"}'
    replacement = f'{{"stopReason":{stop_reason_json}}}'
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON.replace(terminal, replacement),
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "unrecognized terminal stopReason schema" in result.stderr_excerpt


def test_parse_response_recognizes_max_tokens_stop_reason():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON.replace('"end_turn"', '"max_tokens"'),
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.response == "Hello world."
    assert result.stderr_excerpt is None


def test_parse_response_rejects_oversized_answer_before_authority_receipt():
    adapter = AcpxAdapter()
    oversized = "я" * (ACPX_PARSED_RESPONSE_LIMIT_BYTES // 2 + 1)
    stdout = (
        '{"jsonrpc":"2.0","method":"session/update","params":{"update":'
        '{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"'
        + oversized
        + '"}}}}\n'
        '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
    )

    result = adapter.parse_response(
        stdout=stdout,
        stderr="",
        returncode=0,
        output_file=None,
    )

    assert result.ok is False
    assert result.response == ""
    assert "parsed ACP response exceeds" in result.stderr_excerpt
    assert str(ACPX_PARSED_RESPONSE_LIMIT_BYTES) in result.stderr_excerpt
    assert result.failure_code == "protocol_output_limit"


def test_parse_response_multiple_stop_reason_results_fails_closed():
    adapter = AcpxAdapter()
    second_terminal = '{"jsonrpc":"2.0","id":3,"result":{"stopReason":"max_tokens"}}\n'
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON + second_terminal,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "multiple terminal stopReason responses" in result.stderr_excerpt


def test_parse_response_uses_last_valid_usage_total():
    adapter = AcpxAdapter()
    terminal = '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON.replace(terminal, _USAGE_BODY_NDJSON + _USAGE_META_NDJSON + terminal),
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.tokens == 24


def test_parse_response_sums_usage_input_and_output_tokens():
    adapter = AcpxAdapter()
    terminal = '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON.replace(terminal, _USAGE_BODY_NDJSON + terminal),
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.tokens == 7


def test_parse_response_reports_context_used_not_window_size():
    adapter = AcpxAdapter()
    terminal = '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON.replace(terminal, _USAGE_CONTEXT_NDJSON + terminal),
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.tokens == 321


def test_parse_response_invalid_usage_tokens_fail_closed():
    adapter = AcpxAdapter()
    terminal = '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}\n'
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON.replace(terminal, _INVALID_USAGE_NDJSON + terminal),
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "invalid totalTokens" in result.stderr_excerpt


# ---------------------------------------------------------------------------
# parse_response — cancellation
# ---------------------------------------------------------------------------


def test_parse_response_cancelled_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_CANCELLED_NDJSON,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "cancelled" in result.stderr_excerpt.lower()


# ---------------------------------------------------------------------------
# parse_response — timeout (byte-for-byte capture of the real 0.13.0 binary)
# ---------------------------------------------------------------------------


def test_parse_response_timeout_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_TIMEOUT_NDJSON,
        stderr="",
        returncode=3,  # EXIT_CODES.TIMEOUT captured from node_modules/acpx/dist
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "TIMEOUT" in result.stderr_excerpt
    assert result.rate_limited is False
    assert result.failure_code == "timeout"


# ---------------------------------------------------------------------------
# parse_response — crash / agent disconnect
# ---------------------------------------------------------------------------


def test_parse_response_crash_with_no_terminal_marker_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_CRASH_NO_TERMINAL_NDJSON,
        stderr="",
        returncode=-9,  # signaled: the runner killed the process
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "no terminal response" in result.stderr_excerpt or "rc=-9" in result.stderr_excerpt


def test_parse_response_agent_disconnected_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_AGENT_DISCONNECTED_NDJSON,
        stderr="",
        returncode=1,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert result.failure_code == "acp_agent_disconnected"
    assert "AGENT_DISCONNECTED" in result.stderr_excerpt


# ---------------------------------------------------------------------------
# parse_response — malformed / partial NDJSON
# ---------------------------------------------------------------------------


def test_parse_response_malformed_line_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_MALFORMED_LINE_NDJSON,
        stderr="",
        returncode=-9,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "malformed NDJSON" in result.stderr_excerpt


def test_parse_response_too_deep_line_fails_closed_with_the_depth_refusal():
    """Defect class: a bare json.loads accepts a 600-deep NDJSON line (CPython 3.12 and 3.14 alike)."""
    deep_line = '{"jsonrpc":"2.0","method":"session/update","params":' + "[" * 599 + "]" * 599 + "}"
    assert json.loads(deep_line)["method"] == "session/update"  # valid JSON: only its depth is refused
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_MALFORMED_LINE_NDJSON.splitlines(keepends=True)[0] + deep_line + "\n",
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert result.stderr_excerpt.startswith("malformed NDJSON at line 2: JSON nesting exceeds 512 levels")


def test_parse_response_unrecognized_schema_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_UNRECOGNIZED_SCHEMA_NDJSON,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "unrecognized NDJSON schema" in result.stderr_excerpt


@pytest.mark.parametrize(
    ("stdout", "schema"),
    [
        ('{"jsonrpc":"2.0","method":"session/update","params":[]}\n', "params"),
        ('{"jsonrpc":"2.0","method":"session/update","params":{"update":[]}}\n', "update"),
        (
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":'
            '{"sessionUpdate":"agent_message_chunk","content":[]}}}\n',
            "content",
        ),
        ('{"jsonrpc":"2.0","id":2,"result":[]}\n', "result"),
        ('{"jsonrpc":"2.0","id":null,"error":[]}\n', "error"),
        ('{"jsonrpc":"2.0","id":{},"result":{"stopReason":"end_turn"}}\n', "response id"),
        ('{"jsonrpc":"2.0","id":[],"result":{"stopReason":"end_turn"}}\n', "response id"),
    ],
    ids=["params", "update", "content", "result", "error", "object-id", "list-id"],
)
def test_parse_response_malformed_json_rpc_containers_fail_closed(stdout, schema):
    result = AcpxAdapter().parse_response(
        stdout=stdout,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert schema in result.stderr_excerpt


def test_parse_response_empty_stdout_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(stdout="", stderr="boom", returncode=1, output_file=None)
    assert result.ok is False
    assert result.response == ""
    assert "no NDJSON output" in result.stderr_excerpt
    assert "boom" in result.stderr_excerpt


# ---------------------------------------------------------------------------
# parse_response — duplicate terminal replay
# ---------------------------------------------------------------------------


def test_parse_response_duplicate_terminal_replay_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_DUPLICATE_REPLAY_NDJSON,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    excerpt = result.stderr_excerpt or ""
    assert "duplicate" in excerpt.lower()
    assert "request id 2" in excerpt
    assert "session/prompt" in excerpt


def test_parse_response_ignores_unmatched_agent_internal_replies():
    stdout = _SUCCESS_NDJSON + (
        '{"jsonrpc":"2.0","id":"skills-reload","result":{}}\n'
        '{"jsonrpc":"2.0","id":"skills-reload","result":{}}\n'
    )
    result = AcpxAdapter().parse_response(
        stdout=stdout,
        stderr="Got response to unknown request skills-reload",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.response == "Hello world."


@pytest.mark.parametrize("data", ["provider quota exhausted", ["quota exhausted"], 429])
def test_parse_response_unknown_error_data_keeps_provider_message(data):
    stdout = json.dumps(
        {"jsonrpc": "2.0", "id": None, "error": {"message": "provider quota exhausted", "data": data}}
    )
    result = AcpxAdapter().parse_response(
        stdout=stdout, stderr="", returncode=1, output_file=None
    )
    assert result.ok is False
    assert "provider quota exhausted" in (result.stderr_excerpt or "")
    assert "unrecognized ACPX error.data schema" not in (result.stderr_excerpt or "")


def test_parse_response_permission_id_reuse_is_not_replay():
    """Agent permission RPCs reuse client JSON-RPC ids; that is not a replay (#6916)."""
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_PERMISSION_ID_REUSE_NDJSON,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.response == "pong"
    assert "duplicate" not in (result.stderr_excerpt or "").lower()


def test_parse_response_fresh_request_supersedes_prior_receipt():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_FRESH_PROMPT_REUSES_ID_NDJSON,
        stderr="",
        returncode=0,
        output_file=None,
    )
    assert result.ok is True
    assert result.response == "ok"


def test_parse_response_permission_denied_exit_with_completed_prompt_succeeds():
    """ACPX rc=5 after deny-all is confinement, not a failed completed turn."""
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_PERMISSION_ID_REUSE_NDJSON,
        stderr="",
        returncode=ACPX_EXIT_PERMISSION_DENIED,
        output_file=None,
    )
    assert result.ok is True
    assert result.response == "pong"


# ---------------------------------------------------------------------------
# parse_response — authentication failure
# ---------------------------------------------------------------------------


def test_parse_response_auth_required_fails_closed():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_AUTH_REQUIRED_NDJSON,
        stderr="",
        returncode=1,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""
    assert "AUTH_REQUIRED" in result.stderr_excerpt
    assert result.rate_limited is False
    assert result.failure_code == "acp_auth_required"


@pytest.mark.parametrize(
    ("detail_code", "expected"),
    [
        ("AGENT_STARTUP_FAILED", "acp_agent_startup"),
        ("AGENT_DISCONNECTED", "acp_agent_disconnected"),
        ("CLAUDE_ACP_SESSION_CREATE_TIMEOUT", "acp_session_create_timeout"),
        ("AUTH_REQUIRED", "acp_auth_required"),
        ("PERMISSION_PROMPT_UNAVAILABLE", "acp_permission_unavailable"),
        ("PERMISSION_DENIED", "acp_permission_denied"),
        ("UNRECOGNIZED_UPSTREAM_CODE", "transport_error"),
    ],
)
def test_parse_response_preserves_body_free_acp_failure_class(detail_code, expected):
    stdout = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32603,
                "message": "provider-specific body must not become the persisted class",
                "data": {"acpxCode": "RUNTIME", "detailCode": detail_code},
            },
        }
    )
    result = AcpxAdapter().parse_response(
        stdout=f"{stdout}\n",
        stderr="",
        returncode=1,
        output_file=None,
    )
    assert result.ok is False
    assert result.failure_code == expected


def test_parse_response_classifies_acpx_turn_limit_without_persisting_body():
    stdout = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32603,
                "message": "Internal error: Reached maximum number of turns (1)",
                "data": {"acpxCode": "RUNTIME", "detailCode": "RUNTIME"},
            },
        }
    )

    result = AcpxAdapter().parse_response(
        stdout=f"{stdout}\n",
        stderr="",
        returncode=1,
        output_file=None,
    )

    assert result.ok is False
    assert result.failure_code == "acp_turn_limit"


def _acp_error_ndjson(*, message: str, data: object, code: int = -32603) -> str:
    """One terminal JSON-RPC error line, the shape acpx appends on failure."""
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "error": {"code": code, "message": message, "data": data},
        }
    ) + "\n"


def _parse_acp_error(*, message: str, data: object, code: int = -32603):
    return AcpxAdapter().parse_response(
        stdout=_acp_error_ndjson(message=message, code=code, data=data),
        stderr="",
        returncode=1,
        output_file=None,
    )


# Recorded from the provider ACP error object acpx merges into error.data.
# Messages deliberately omit quota / 429 / "rate limit" wording so a pass
# cannot come from free-text matching.
_RECORDED_RATE_LIMIT_PAYLOADS = [
    pytest.param(
        {
            "acpxCode": "RUNTIME",
            "origin": "acp",
            "retryable": True,
            "sessionId": "unknown",
            "errorKind": "rate_limit",
        },
        id="claude-errorKind-rate_limit",
    ),
    pytest.param(
        {
            "acpxCode": "RUNTIME",
            "origin": "acp",
            "message": "turn failed",
            "codexErrorInfo": "usageLimitExceeded",
        },
        id="codex-codexErrorInfo-usageLimitExceeded",
    ),
    pytest.param(
        {
            "acpxCode": "RUNTIME",
            "origin": "acp",
            "message": "turn failed",
            "codexErrorInfo": "rateLimitExceeded",
        },
        id="codex-codexErrorInfo-rateLimitExceeded",
    ),
    pytest.param(
        {
            "acpxCode": "RUNTIME",
            "origin": "acp",
            "codexErrorInfo": {
                "responseStreamDisconnected": {"httpStatusCode": 429, "detail": "upstream"},
            },
        },
        id="codex-httpStatusCode-429",
    ),
]


@pytest.mark.parametrize("data", _RECORDED_RATE_LIMIT_PAYLOADS)
def test_parse_response_typed_provider_rate_limit_sets_rate_limited(data):
    result = _parse_acp_error(message="Internal error: provider rejected the turn", data=data)

    assert result.ok is False
    assert result.response == ""
    assert result.rate_limited is True
    assert result.failure_code == "rate_limited"
    assert "provider rejected the turn" in (result.stderr_excerpt or "")


@pytest.mark.parametrize(
    "error_fields",
    [{}, {"data": {"poolId": "codex", "meterId": "weekly", "resetsAt": "2026-12-25T00:00:00Z"}}],
    ids=["no-data", "quota-data"],
)
def test_parse_response_acp_quota_code_is_rate_limited_without_provider_fields(error_fields):
    """Defect class: codex-acp 2.15.0 quota errors read as transport failures, so no seat substitution."""
    error = {"code": -32003, "message": "provider rejected the turn", **error_fields}
    result = AcpxAdapter().parse_response(
        stdout=json.dumps({"jsonrpc": "2.0", "id": 2, "error": error}) + "\n",
        stderr="",
        returncode=1,
        output_file=None,
    )

    assert result.ok is False
    assert result.rate_limited is True
    assert result.failure_code == "rate_limited"


@pytest.mark.parametrize(
    "data",
    [
        {"errorKind": "overloaded", "acpxCode": "RUNTIME"},
        {"errorKind": "billing_error", "acpxCode": "RUNTIME"},
        {"errorKind": "authentication_failed", "acpxCode": "RUNTIME"},
        {"errorKind": "rate_limit_event", "acpxCode": "RUNTIME"},
        {"codexErrorInfo": "contextWindowExceeded", "acpxCode": "RUNTIME"},
        {"codexErrorInfo": "serverOverloaded", "acpxCode": "RUNTIME"},
        {"codexErrorInfo": "unauthorized", "acpxCode": "RUNTIME"},
        {
            "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 500}},
            "acpxCode": "RUNTIME",
        },
        {
            "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": "429"}},
            "acpxCode": "RUNTIME",
        },
        {
            "codexErrorInfo": {
                "note": {"detail": "not a status"},
                "responseStreamDisconnected": {"httpStatusCode": 429},
            },
            "acpxCode": "RUNTIME",
        },
        {"errorName": "APIError", "service": "session", "acpxCode": "RUNTIME"},
        {"message": "HTTP 429 rate limit exceeded", "acpxCode": "RUNTIME"},
        "provider quota exhausted HTTP 429",
        429,
    ],
)
def test_parse_response_non_rate_limit_typed_fields_and_text_stay_generic(data):
    result = _parse_acp_error(
        message="provider quota exhausted HTTP 429 rate limit",
        data=data,
    )

    assert result.ok is False
    assert result.rate_limited is False
    assert result.failure_code == "transport_error"


# ---------------------------------------------------------------------------
# parse_response — never best-effort on a nonzero exit with an otherwise
# complete-looking stream (belt and suspenders on the fail-closed posture)
# ---------------------------------------------------------------------------


def test_parse_response_nonzero_exit_with_end_turn_still_fails():
    adapter = AcpxAdapter()
    result = adapter.parse_response(
        stdout=_SUCCESS_NDJSON,
        stderr="unexpected trailing crash",
        returncode=1,
        output_file=None,
    )
    assert result.ok is False
    assert result.response == ""


# ---------------------------------------------------------------------------
# AcpxGrokShadowAdapter — second bounded shadow seat (#6043)
# ---------------------------------------------------------------------------


def _stub_grok(
    monkeypatch,
    tmp_path: Path,
    *,
    version: str = "0.2.118",
    missing: tuple[str, ...] = (),
) -> Path:
    """Point the Grok seat at a fake binary + compatibility probe."""
    grok = tmp_path / "fake-grok-bin"
    grok.write_text("#!/bin/sh\necho stub-grok\n", encoding="utf-8")
    grok.chmod(0o755)
    monkeypatch.setattr(acpx_module, "_resolve_grok_binary", lambda: str(grok.resolve()))
    monkeypatch.setattr(
        acpx_module,
        "_probe_grok_cli_compatibility",
        lambda _binary: (version, missing),
    )
    return grok.resolve()


def _build_grok(
    adapter: AcpxGrokShadowAdapter,
    *,
    cwd: Path,
    prompt: str = "ping",
    model: str | None = None,
    task_id: str | None = "t-1",
    session_id: str | None = None,
    tool_config: dict | None = None,
    effort: str | None = None,
):
    if tool_config is None:
        tool_config = {
            "acpx_shadow": True,
            "target_agent": "grok",
            "correlation_id": "corr-1",
            "idempotency_key": "idem-1",
        }
    return adapter.build_invocation(
        prompt=prompt,
        mode="read-only",
        cwd=cwd,
        model=model,
        task_id=task_id,
        session_id=session_id,
        tool_config=tool_config,
        effort=effort,
    )


def test_grok_build_invocation_rejects_wrong_model(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    _stub_grok(monkeypatch, tmp_path)
    adapter = AcpxGrokShadowAdapter()

    with pytest.raises(AcpxShadowRefusalError, match="model="):
        _build_grok(adapter, cwd=tmp_path, model="grok-3")


def test_grok_build_invocation_accepts_rolling_cli_version(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    _stub_grok(monkeypatch, tmp_path, version="0.3.7")
    adapter = AcpxGrokShadowAdapter()

    plan = _build_grok(adapter, cwd=tmp_path)

    assert plan.metadata["grok_cli_version"] == "0.3.7"
    assert plan.metadata["grok_cli_compatibility"] == "agent-stdio-v1"


def test_grok_build_invocation_fixed_command_and_ordering(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    grok = _stub_grok(monkeypatch, tmp_path)
    adapter = AcpxGrokShadowAdapter()

    plan = _build_grok(adapter, cwd=tmp_path, prompt="shadow compare prompt")

    assert plan.cmd[0] == str(acpx_module._ACPX_BINARY)
    assert Path(plan.cmd[0]).is_absolute() or plan.cmd[0].startswith(str(tmp_path))
    assert "grok-build" not in plan.cmd
    assert "codex" not in plan.cmd
    assert plan.cmd[-3:] == ["exec", "-f", "-"]
    assert "--agent" in plan.cmd
    agent_idx = plan.cmd.index("--agent")
    agent_cmd = plan.cmd[agent_idx + 1]
    # Single --agent argument: absolute shell-safe binary + exact argv order.
    expected_agent = " ".join(
        [
            shlex.quote(str(grok)),
            "agent",
            "--model",
            "grok-4.7",
            "--reasoning-effort",
            "high",
            "--agent-profile",
            str(acpx_module._GROK_PROFILE_PATH),
            "--no-leader",
            "stdio",
        ]
    )
    assert agent_cmd == expected_agent
    tokens = shlex.split(agent_cmd)
    assert tokens[0] == str(grok)
    assert Path(tokens[0]).is_absolute()
    assert tokens[1:] == [
        "agent",
        "--model",
        "grok-4.7",
        "--reasoning-effort",
        "high",
        "--agent-profile",
        str(acpx_module._GROK_PROFILE_PATH),
        "--no-leader",
        "stdio",
    ]
    # --agent must not be combined with a positional agent name before exec.
    assert plan.cmd[agent_idx + 2] == "exec"

    pairs = list(zip(plan.cmd, plan.cmd[1:], strict=False))
    assert ("--auth-policy", "fail") in pairs
    assert ("--non-interactive-permissions", "fail") in pairs
    assert ("--allowed-tools", "") in pairs
    assert ("--max-turns", "8") in pairs
    assert ("--prompt-retries", "0") in pairs
    assert "--deny-all" in plan.cmd
    assert "--no-fs" in plan.cmd
    assert "--no-terminal" in plan.cmd
    assert "--model" not in plan.cmd  # model lives only inside --agent
    assert plan.stdin_payload == "shadow compare prompt"
    assert "shadow compare prompt" not in plan.cmd


def test_grok_sealed_review_selects_hash_pinned_tool_profile(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    grok = _stub_grok(monkeypatch, tmp_path)
    sealed_config = str(tmp_path / "sealed-config.json")
    monkeypatch.setattr(
        acpx_module,
        "_validate_sealed_review_mcp_config",
        lambda raw, *, adapter_label: str(raw),
    )

    plan = _build_grok(
        AcpxGrokShadowAdapter(),
        cwd=tmp_path,
        tool_config={
            "acpx_shadow": True,
            "target_agent": "grok",
            "correlation_id": "corr-1",
            "idempotency_key": "idem-1",
            "sealed_review_mcp_config": sealed_config,
        },
    )

    agent_command = plan.cmd[plan.cmd.index("--agent") + 1]
    assert shlex.split(agent_command) == [
        str(grok),
        "agent",
        "--model",
        "grok-4.7",
        "--reasoning-effort",
        "high",
        "--agent-profile",
        str(acpx_module._GROK_SEALED_REVIEW_PROFILE_PATH),
        "--no-leader",
        "stdio",
    ]
    pairs = list(zip(plan.cmd, plan.cmd[1:], strict=False))
    assert ("--mcp-config", sealed_config) in pairs
    assert ("--allowed-tools", ",".join(acpx_module._SEALED_REVIEW_TOOL_NAMES)) in pairs
    assert ("--max-turns", "1") in pairs
    assert ("--prompt-retries", "0") in pairs
    assert plan.metadata["grok_profile_sha256"] == acpx_module._GROK_SEALED_REVIEW_PROFILE_SHA256
    assert plan.metadata["tool_policy"] == "sealed-review-only"
    profile = acpx_module._GROK_SEALED_REVIEW_PROFILE_PATH.read_text(encoding="utf-8")
    assert "tools:\n  - search_tool\n  - use_tool\n" in profile
    assert "mcp__sealed_review__read_file" not in profile
    assert "do not call\n`sealed_review__read_required_all`" in profile
    assert "`max_bytes=16000`" in profile


def test_grok_build_invocation_auth_env_sets_cached_token_and_scrubs_xai_keys(tmp_path, monkeypatch):
    _shadow_env(monkeypatch)
    _stub_binary(monkeypatch, tmp_path)
    _stub_grok(monkeypatch, tmp_path)
    adapter = AcpxGrokShadowAdapter()
    credentials = {
        "XAI_API_KEY": "xai-fixture-credential",
        "GROK_API_KEY": "sk-fixture-credential",
        "ACPX_AUTH_XAI_API_KEY": "xai-fixture-acpx",
        "ACPX_AUTH_API_KEY": "sk-fixture-acpx",
    }
    for name, value in credentials.items():
        monkeypatch.setenv(name, value)

    plan = _build_grok(adapter, cwd=tmp_path)
    _assert_acpx_env_overrides(plan.env_overrides, expected={"ACPX_AUTH_CACHED_TOKEN": "1"})
    assert "XAI_API_KEY" in plan.env_unsets
    assert "GROK_API_KEY" in plan.env_unsets
    assert "ACPX_AUTH_XAI_API_KEY" in plan.env_unsets
    assert "ACPX_AUTH_API_KEY" in plan.env_unsets
    # Never forward credentials, including payloads embedded in other text.
    for blob in (plan.cmd, [plan.stdin_payload], list(plan.metadata.values()), list(plan.env_overrides.values())):
        serialized = " ".join(str(x) for x in blob)
        assert all(value not in serialized for value in credentials.values())
        assert re.search(r"\bsk-[A-Za-z0-9_-]+", serialized) is None
        assert "xai-" not in serialized.lower() or "xai_api_key" not in serialized.lower()


def test_grok_parse_response_cancel_crash_malformed_replay_fail_closed():
    adapter = AcpxGrokShadowAdapter()
    for stdout, rc, needle in (
        (_CANCELLED_NDJSON, 0, "cancelled"),
        (_CRASH_NO_TERMINAL_NDJSON, -9, "without a terminal"),
        (_MALFORMED_LINE_NDJSON, -9, "malformed"),
        (_DUPLICATE_REPLAY_NDJSON, 0, "duplicate"),
        (_AGENT_DISCONNECTED_NDJSON, 1, "AGENT_DISCONNECTED"),
    ):
        result = adapter.parse_response(stdout=stdout, stderr="", returncode=rc, output_file=None)
        assert result.ok is False
        assert result.response == ""
        assert needle.lower() in (result.stderr_excerpt or "").lower()


# Mechanism tests that need a pin other than the live wire pin install this stand-in.
CURSOR_STAND_IN_PIN = "stand-in-cursor-pin-high"


def _install_cursor_stand_in_pin(monkeypatch):
    monkeypatch.setattr("lu_machinery.review.model_catalog.CURSOR_APPROVED_WIRE_PINS", frozenset({CURSOR_STAND_IN_PIN}))
    monkeypatch.setattr(AcpxCursorShadowAdapter, "allowed_models", frozenset({CURSOR_STAND_IN_PIN}))
    monkeypatch.setattr(AcpxCursorShadowAdapter, "default_model", CURSOR_STAND_IN_PIN)
    return CURSOR_STAND_IN_PIN


@pytest.mark.parametrize(
    ("adapter_class", "participant", "acpx_agent", "fixed_model", "auth_env"),
    [
        (AcpxClaudeShadowAdapter, "claude", "claude", CURRENT_OPUS, None),
        (AcpxCursorShadowAdapter, "cursor", "cursor", CURSOR_STAND_IN_PIN, None),
        (AcpxPoolShadowAdapter, "pool", "pool", None, None),
    ],
)
def test_builtin_discussion_seats_are_fixed_active_only_and_confined(
    tmp_path, monkeypatch, adapter_class, participant, acpx_agent, fixed_model, auth_env
):
    _stub_binary(monkeypatch, tmp_path)
    if participant == "cursor":
        _install_cursor_stand_in_pin(monkeypatch)
    adapter = adapter_class()
    tool_config = {
        "acpx_discussion": True,
        "target_agent": acpx_agent,
        "correlation_id": "corr-1",
        "idempotency_key": "idem-1",
    }

    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    with pytest.raises(AcpxShadowRefusalError, match="discussion controller"):
        adapter.build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=fixed_model,
            task_id="t-1",
            session_id=None,
            tool_config=tool_config,
        )

    with acpx_module.active_discussion_scope():
        plan = adapter.build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=fixed_model,
            task_id="t-1",
            session_id=None,
            tool_config=tool_config,
        )

    assert adapter.name == f"acpx-{participant}-shadow"
    mode_args = ["--config-option", "mode=default"] if participant == "claude" else []
    assert plan.cmd[-(4 + len(mode_args)) :] == [acpx_agent, "exec", *mode_args, "-f", "-"]
    _assert_acpx_env_overrides(
        plan.env_overrides,
        expected=({} if auth_env is None else {auth_env: "1"}),
    )
    sanitized_env = build_agent_env(provider=adapter.name, overrides=plan.env_overrides)
    if auth_env is not None:
        assert sanitized_env[auth_env] == "1"
    assert plan.metadata["target_agent"] == acpx_agent
    assert plan.metadata["acpx_discussion"] is True
    assert "--deny-all" in plan.cmd
    assert "--no-fs" in plan.cmd
    assert "--no-terminal" in plan.cmd
    assert ("--allowed-tools", "") in zip(plan.cmd, plan.cmd[1:], strict=False)
    if fixed_model is None:
        assert "--model" not in plan.cmd
        assert "model" not in plan.metadata
    else:
        assert ("--model", fixed_model) in zip(plan.cmd, plan.cmd[1:], strict=False)
        assert plan.metadata["model"] == fixed_model
    if participant == "claude":
        assert "--system-prompt" not in plan.cmd
        assert plan.metadata["effort"] == "high"
        assert plan.metadata["claude_acp_adapter_version"] == "0.64.2"
        assert plan.metadata["claude_acp_compatibility"] == "installed>=0.64.2<1"
        assert plan.metadata["claude_acp_launch_source"] == "installed"
        assert plan.metadata["claude_code_executable"] == "/installed/claude/versions/2.1.296"
        assert sanitized_env["CLAUDE_CODE_EXECUTABLE"] == "/repo/claude_acp_exec.sh"
        assert sanitized_env["LU_CLAUDE_ACP_HOST"] == "/installed/claude/versions/2.1.296"
        assert sanitized_env["CLAUDE_CODE_EFFORT_LEVEL"] == "high"
    else:
        assert "CLAUDE_CODE_EXECUTABLE" not in plan.env_overrides


def test_cursor_acp_uses_existing_key_without_interactive_auth(tmp_path, monkeypatch):
    _stub_binary(monkeypatch, tmp_path)
    _install_cursor_stand_in_pin(monkeypatch)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    monkeypatch.setenv("CURSOR_API_KEY", "fixture-cursor-key")
    adapter = AcpxCursorShadowAdapter()
    with acpx_module.active_discussion_scope():
        plan = adapter.build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=None,
            task_id="t-1",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": "cursor",
                "correlation_id": "corr-1",
                "idempotency_key": "idem-1",
            },
        )
    assert ("--auth-policy", "skip") in zip(plan.cmd, plan.cmd[1:], strict=False)
    env = build_agent_env(provider=adapter.name, overrides=plan.env_overrides)
    assert env["CURSOR_API_KEY"] == "fixture-cursor-key"


@pytest.mark.parametrize("route", ["codex", "grok", "cursor"])
def test_acp_node_spawn_env_drops_node_resolution_controls(tmp_path, monkeypatch, route):
    """R95 (C-4952): NODE_OPTIONS/NODE_PATH leaking into ACP Node processes would load unauthenticated modules."""
    hostile = {"NODE_OPTIONS": "--conditions=react-native", "NODE_PATH": str(tmp_path / "planted")}
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    seat = acpx_module._acpx_runtime_env_overrides({**hostile, "CURSOR_API_KEY": "fixture-key"}, adapter_label="test")
    assert not set(hostile) & set(seat)
    assert seat["CURSOR_API_KEY"] == "fixture-key"
    _stub_binary(monkeypatch, tmp_path)
    if route == "codex":
        plan = _sealed_plan(tmp_path, monkeypatch)
    elif route == "grok":
        _shadow_env(monkeypatch)
        _stub_grok(monkeypatch, tmp_path)
        plan = _build_grok(AcpxGrokShadowAdapter(), cwd=tmp_path)
    else:
        # Cursor has no approved model pin (GROK-CANCEL-1110); the spawn-env mechanism runs on the stand-in.
        _install_cursor_stand_in_pin(monkeypatch)
        monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
        with acpx_module.active_discussion_scope():
            plan = AcpxCursorShadowAdapter().build_invocation(
                prompt="ping", mode="read-only", cwd=tmp_path, model=None, task_id="t-1", session_id=None,
                tool_config={"acpx_discussion": True, "target_agent": "cursor",
                             "correlation_id": "corr-1", "idempotency_key": "idem-1"},
            )
    # Every runner branch merges overrides, then removes env_unsets; hostile seat values get no carrier.
    env = {**os.environ, **plan.env_overrides, **hostile}
    for name in plan.env_unsets:
        env.pop(name, None)
    assert not set(hostile) & set(env)


@pytest.mark.parametrize("probe", ["codex-cli", "node-semver", "grok-version", "participant-version"])
def test_acp_preparation_probes_drop_node_resolution_controls(tmp_path, monkeypatch, probe):
    """R95 (C-4952): version probes run before any plan exists; an inherited NODE_OPTIONS would preload code."""
    hostile = {"NODE_OPTIONS": "--import=data:text/javascript,process.exit(9)", "NODE_PATH": str(tmp_path / "planted")}
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("R95_KEPT", "1")
    spawned: list[dict[str, str]] = []

    def fake_run(cmd, **kwargs):
        spawned.append(kwargs.get("env") or dict(os.environ))
        return subprocess.CompletedProcess(cmd, 0, stdout="codex-cli 0.159.2\n", stderr="")

    monkeypatch.setattr(acpx_module.subprocess, "run", fake_run)
    if probe == "codex-cli":
        monkeypatch.setattr(acpx_module, "resolve_agent_binary", lambda _name: "/installed/codex")
        assert _REAL_REQUIRE_CODEX_CLI() == ("/installed/codex", "0.159.2")
    elif probe == "node-semver":
        acpx_module._probe_node_semver(tmp_path / "node")
    elif probe == "grok-version":
        acpx_module._probe_grok_version("/installed/grok")
    else:
        acpx_module._probe_participant_cli_version("/installed/opencode", "opencode")
    assert spawned
    for env in spawned:
        assert not set(hostile) & set(env)
        assert env["R95_KEPT"] == "1"


def _cursor_acp_plan(tmp_path, monkeypatch, model):
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    with acpx_module.active_discussion_scope():
        return AcpxCursorShadowAdapter().build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=model,
            task_id="t-1",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": "cursor",
                "correlation_id": "corr-1",
                "idempotency_key": "idem-1",
            },
        )


@pytest.mark.parametrize(
    ("model", "sent", "stand_in"),
    [
        # C-5307 admits the exact wire pin. An omitted model uses that pin.
        # The bare catalog id is not an alias and stays refused.
        (None, "grok-4.7-high", False),
        ("grok-4.7", None, False),
        ("grok-4.7-high", "grok-4.7-high", False),
        ("composer-2.5", None, False),
        (None, CURSOR_STAND_IN_PIN, True),
        (CURSOR_STAND_IN_PIN, CURSOR_STAND_IN_PIN, True),
    ],
)
def test_cursor_acp_invocation_carries_a_concrete_pin(tmp_path, monkeypatch, model, sent, stand_in):
    """Operator decision 2026-09-30 (#9274): a Cursor consult or discussion never runs Auto."""
    if stand_in:
        _install_cursor_stand_in_pin(monkeypatch)
    if sent is None:
        with pytest.raises(AcpxShadowRefusalError, match="CURSOR_MODEL_NOT_APPROVED"):
            _cursor_acp_plan(tmp_path, monkeypatch, model)
        return
    plan = _cursor_acp_plan(tmp_path, monkeypatch, model)
    argv_model = acpx_module.CURSOR_ACP_ARGV_MODELS.get(sent, sent)
    assert ("--model", argv_model) in zip(plan.cmd, plan.cmd[1:], strict=False)
    assert plan.cmd.count("--model") == 1
    assert plan.metadata["model"] == argv_model
    if argv_model != sent:
        assert plan.metadata["fast"] is True
    else:
        assert "fast" not in plan.metadata


def test_cursor_acp_omitted_model_uses_allowlisted_wire_pin(tmp_path, monkeypatch):
    """Defect: a Cursor ACP default outside the allowlist refuses before spawn, and the CLI slug is not an ACP model id."""
    assert acpx_module.CURSOR_ACP_MODEL == "grok-4.7-high"
    assert acpx_module.CURSOR_ACP_MODEL in acpx_module.CURSOR_ACP_MODELS
    assert AcpxCursorShadowAdapter.default_model == acpx_module.CURSOR_ACP_MODEL
    assert AcpxCursorShadowAdapter.default_model in AcpxCursorShadowAdapter.allowed_models
    plan = _cursor_acp_plan(tmp_path, monkeypatch, None)
    assert ("--model", "grok-4.7") in zip(plan.cmd, plan.cmd[1:], strict=False)
    assert plan.metadata["model"] == "grok-4.7"
    assert plan.metadata["fast"] is True


def test_cursor_acp_records_executed_grok_id_and_fast_flag(tmp_path, monkeypatch):
    """Provenance defect: an omitted-model Cursor ACP ask records grok-4.7-high while argv runs grok-4.7."""
    from unittest.mock import patch

    from lu_machinery.agent_runtime.telemetry import resolve_invocation_telemetry

    plan = _cursor_acp_plan(tmp_path, monkeypatch, None)
    assert plan.metadata["model"] == "grok-4.7"
    assert plan.metadata["fast"] is True
    assert plan.cmd[plan.cmd.index("--model") + 1] == "grok-4.7"
    with patch("lu_machinery.agent_runtime.telemetry._probe_version", return_value="0.0.0-test"):
        telemetry = resolve_invocation_telemetry(
            agent_name="acpx-cursor-shadow",
            plan=plan,
            requested_model="grok-4.7-high",
            requested_effort=None,
        )
    assert telemetry.model == "grok-4.7"


@pytest.mark.parametrize(
    ("model", "code"),
    [
        ("auto", "adapter_refused"),
        ("Auto", "adapter_refused"),
        ("cursor:auto", "adapter_refused"),
        ("default", "adapter_refused"),
        ("grok-4.7-fast", "CURSOR_MODEL_NOT_APPROVED"),
    ],
)
def test_cursor_acp_refuses_auto_and_unpinned_models(tmp_path, monkeypatch, model, code):
    message = "allowed pins" if code == "adapter_refused" else code
    with pytest.raises(AcpxShadowRefusalError, match=message) as raised:
        _cursor_acp_plan(tmp_path, monkeypatch, model)
    assert raised.value.failure_code == "adapter_refused"


def test_cursor_acp_variant_refusal_writes_typed_usage_record(tmp_path, monkeypatch):
    from lu_machinery.agent_runtime import runner

    records = []
    monkeypatch.setattr(runner, "resolve_and_admit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "get_agent_entry", lambda _name: {"direct_only": True, "cli_available": False})
    monkeypatch.setattr(
        runner, "_invoke_impl", lambda *_args, **kwargs: _cursor_acp_plan(tmp_path, monkeypatch, kwargs["model"])
    )
    monkeypatch.setattr(runner, "write_record", records.append)

    with pytest.raises(AcpxShadowRefusalError, match="CURSOR_MODEL_NOT_APPROVED"):
        runner._invoke_direct_only(
            "acpx-cursor-shadow",
            "ping",
            cwd=tmp_path,
            model="grok-4.7-fast",
            task_id="t-cursor-refusal",
            tool_config={},
            initiator="codex",
        )

    assert len(records) == 1
    assert records[0]["failure_code"] == "adapter_refused"
    assert records[0]["outcome"] == "error"
    assert records[0]["model"] == "grok-4.7-fast"


@pytest.mark.parametrize("process_key", [None, "", " \t", "fixture-process-key", " fixture-process-key "])
def test_cursor_acp_blank_env_falls_back_and_nonblank_env_wins(monkeypatch, process_key):
    if process_key is None:
        monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    else:
        monkeypatch.setenv("CURSOR_API_KEY", process_key)
    monkeypatch.setattr(acpx_module, "_load_cursor_api_key_from_env_file", lambda: "fixture-file-key")
    overrides = AcpxCursorShadowAdapter()._env_overrides()
    if process_key and process_key.strip():
        assert "CURSOR_API_KEY" not in overrides
        expected_key = process_key
    else:
        assert overrides["CURSOR_API_KEY"] == "fixture-file-key"
        expected_key = "fixture-file-key"
    assert build_agent_env(provider="acpx-cursor-shadow", overrides=overrides)["CURSOR_API_KEY"] == expected_key


def test_claude_adapter_preflight_accepts_installed_rolling_dependency(tmp_path):
    binary = _fake_installed_claude_adapter(tmp_path)

    metadata = acpx_module._require_local_claude_acp_adapter(
        str(binary),
        adapter_label="AcpxClaudeShadowAdapter",
    )

    assert metadata == {
        "claude_acp_adapter_version": "0.64.2",
        "claude_acp_compatibility": "installed>=0.64.2<1",
        "claude_acp_launch_source": "installed",
    }


def test_claude_adapter_preflight_fixture_is_independent_of_host_umask(tmp_path):
    """#8289: pinned fixture modes keep the preflight green under umask 0002."""
    previous_umask = os.umask(0o002)
    try:
        binary = _fake_installed_claude_adapter(tmp_path)
    finally:
        os.umask(previous_umask)

    metadata = acpx_module._require_local_claude_acp_adapter(
        str(binary),
        adapter_label="AcpxClaudeShadowAdapter",
    )

    assert metadata == {
        "claude_acp_adapter_version": "0.64.2",
        "claude_acp_compatibility": "installed>=0.64.2<1",
        "claude_acp_launch_source": "installed",
    }


def test_claude_sealed_review_turn_budget_is_derived_from_required_chunks(tmp_path):
    snapshot = tmp_path / "lu-review-view-test"
    bundle = snapshot / ".review-bundle"
    bundle.mkdir(parents=True)
    (snapshot / "src").mkdir()
    (bundle / "patch.diff").write_bytes(b"p" * 70_000)
    (snapshot / "src" / "app.py").write_bytes(b"x" * 10)
    manifest = {"changed_paths": ["src/app.py"]}
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = {
        "mcpServers": [
            {
                "name": "sealed_review",
                "command": "/ignored",
                "args": ["-I", "-S", "/ignored", str(snapshot)],
                "env": [],
            }
        ]
    }
    config_path = tmp_path / "sealed.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    config["mcpServers"][0]["args"].append("change-evidence-only")
    config_path.write_text(json.dumps(config), encoding="utf-8")

    # Four bounded recovery turns + ToolSearch + four change-evidence chunks + verdict.
    assert acpx_module._claude_sealed_review_max_turns(str(config_path)) == 10
    assert AcpxClaudeShadowAdapter()._max_turns(None) == 8
    assert AcpxClaudeShadowAdapter()._max_turns(str(config_path)) == 10


@pytest.mark.parametrize(
    "participant,model",
    [
        ("claude", "claude-fable-5-1"),
        ("claude", "claude-fable-5-1-thinking-high"),
        ("cursor", "claude-fable-5-1-thinking-high"),
        ("cursor", "claude-fable-5-1"),
    ],
)
def test_acp_consult_route_refuses_a_fable_pin_before_dispatch(participant, model):
    """#9583: Fable lacks consult roles; its native-only transport also bars Cursor."""
    from lu_machinery.agent_runtime import runner

    reason = (
        "does not implement catalog transport 'cursor'"
        if participant == "cursor"
        else "holds no ACP ask, consult or discussion role"
    )
    with pytest.raises(runner.InterAgentTransportError, match=reason):
        runner.resolve_inter_agent_route(participant, model=model)


@pytest.mark.parametrize(
    "participant,model",
    # No cursor row: Cursor's only pin, grok-4.7, is retired (GROK-CANCEL-1110).
    [("claude", CURRENT_OPUS), ("codex", CURRENT_SOL), ("codex", "gpt-6-luna")],
)
def test_acp_consult_route_still_admits_opus_sol_and_recon_pins(participant, model):
    from lu_machinery.agent_runtime import runner

    assert runner.resolve_inter_agent_route(participant, model=model).model == model


@pytest.mark.parametrize("model", [CURRENT_OPUS])
def test_claude_sealed_review_exposes_only_required_stream(tmp_path, monkeypatch, model):
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    sealed_config = str(tmp_path / "sealed-config.json")
    monkeypatch.setattr(
        acpx_module,
        "_validate_sealed_review_mcp_config",
        lambda raw, *, adapter_label: str(raw),
    )
    monkeypatch.setattr(
        acpx_module,
        "_claude_sealed_review_max_turns",
        lambda _config: 9,
    )

    with acpx_module.active_discussion_scope():
        plan = AcpxClaudeShadowAdapter().build_invocation(
            prompt="review the sealed exact head",
            mode="read-only",
            cwd=tmp_path,
            model=model,
            task_id="t-claude-review",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": "claude",
                "correlation_id": "corr-claude",
                "idempotency_key": "idem-claude",
                "sealed_review_mcp_config": sealed_config,
            },
        )

    pairs = list(zip(plan.cmd, plan.cmd[1:], strict=False))
    allowed = "mcp__sealed_review__read_required"
    assert ("--allowed-tools", allowed) in pairs
    assert ("--model", model) in pairs
    assert ("--max-turns", "9") in pairs
    assert ("--system-prompt", acpx_module._CLAUDE_SEALED_REVIEW_SYSTEM_PROMPT) in pairs
    assert "Do not call ReportFindings" in acpx_module._CLAUDE_SEALED_REVIEW_SYSTEM_PROMPT
    assert "verbatim_note" in acpx_module._CLAUDE_SEALED_REVIEW_SYSTEM_PROMPT
    policy = json.loads(plan.cmd[plan.cmd.index("--permission-policy") + 1])
    assert policy["autoApprove"] == [
        allowed,
        "sealed_review__read_required",
    ]
    assert policy["defaultAction"] == "deny"
    assert plan.metadata["model"] == model


@pytest.mark.parametrize("sealed", [False, True], ids=["ask", "sealed-review"])
def test_claude_session_starts_in_manual_mode_not_the_adapter_auto_default(tmp_path, monkeypatch, sealed):
    """Defect class: a Claude ACP session left to the adapter default runs Auto,
    which approves tools without the ACP permission request --deny-all refuses."""
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    tool_config = {
        "acpx_discussion": True,
        "target_agent": "claude",
        "correlation_id": "corr-claude",
        "idempotency_key": "idem-claude",
    }
    if sealed:
        monkeypatch.setattr(acpx_module, "_validate_sealed_review_mcp_config", lambda raw, *, adapter_label: str(raw))
        monkeypatch.setattr(acpx_module, "_claude_sealed_review_max_turns", lambda _config: 9)
        tool_config["sealed_review_mcp_config"] = str(tmp_path / "sealed-config.json")

    with acpx_module.active_discussion_scope():
        plan = AcpxClaudeShadowAdapter().build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=CURRENT_OPUS,
            task_id="t-claude-mode",
            session_id=None,
            tool_config=tool_config,
        )

    exec_index = plan.cmd.index("exec")
    assert plan.cmd[exec_index:] == ["exec", "--config-option", "mode=default", "-f", "-"]
    assert plan.cmd.count("--config-option") == 1
    assert plan.metadata["session_mode"] == "default"


def test_claude_sealed_review_turn_budget_rejects_intermediate_symlink_escape(
    tmp_path,
):
    snapshot = tmp_path / "lu-review-view-test"
    bundle = snapshot / ".review-bundle"
    bundle.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escaped.py").write_text("secret = True\n", encoding="utf-8")
    (snapshot / "linked").symlink_to(outside, target_is_directory=True)
    (bundle / "patch.diff").write_text("patch\n", encoding="utf-8")
    (bundle / "manifest.json").write_text(
        json.dumps({"changed_paths": ["linked/escaped.py"]}), encoding="utf-8"
    )
    config_path = tmp_path / "sealed.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": [
                    {
                        "args": [
                            "-I",
                            "-S",
                            "/ignored",
                            str(snapshot),
                            "change-evidence-only",
                        ]
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(AcpxShadowRefusalError, match="escapes the snapshot") as raised:
        acpx_module._claude_sealed_review_max_turns(str(config_path))

    assert raised.value.failure_code == "acp_review_evidence_invalid"


def test_claude_adapter_preflight_refuses_missing_dynamic_package_fallback(tmp_path):
    binary = tmp_path / "node_modules" / ".bin" / "acpx"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")

    with pytest.raises(AcpxShadowRefusalError, match="is missing") as raised:
        acpx_module._require_local_claude_acp_adapter(
            str(binary),
            adapter_label="AcpxClaudeShadowAdapter",
        )

    assert raised.value.failure_code == "acp_adapter_missing"


@pytest.mark.parametrize("version", ["0.64.1", "1.0.0", "0.65.0-beta.1"])
def test_claude_adapter_preflight_refuses_incompatible_version(tmp_path, version):
    binary = _fake_installed_claude_adapter(tmp_path, version=version)

    with pytest.raises(AcpxShadowRefusalError) as raised:
        acpx_module._require_local_claude_acp_adapter(
            str(binary),
            adapter_label="AcpxClaudeShadowAdapter",
        )

    assert raised.value.failure_code == "acp_adapter_incompatible"


@pytest.mark.parametrize(
    ("adapter_class", "participant", "provider_binary", "version", "model"),
    [
        (AcpxAgyShadowAdapter, "agy", "agy", "1.1.9", "gemini-4-neon-high"),
        (AcpxGlmShadowAdapter, "glm", "opencode", "1.17.13", "glm-5.3"),
        (AcpxDeepSeekShadowAdapter, "deepseek", "opencode", "1.17.13", "deepseek-v4.1-flash"),
    ],
)
def test_new_fleet_discussion_seats_use_fixed_confined_commands(
    tmp_path, monkeypatch, adapter_class, participant, provider_binary, version, model
):
    _stub_binary(monkeypatch, tmp_path)
    monkeypatch.setattr(acpx_module, "validate_node_dependencies", lambda: tmp_path / "release")
    binaries = {}
    required = acpx_module._required_node_major(adapter_label="test")
    for name in ("node", provider_binary):
        path = tmp_path / name
        if name == "node":
            path = _fake_node_binary(tmp_path, version=f"v{required}.14.0")
        else:
            path.write_text("#!/bin/sh\n", encoding="utf-8")
            path.chmod(0o755)
        binaries[name] = str(path)
    _patch_path_binary_lookup(
        monkeypatch, lambda name, *_a, **_k: binaries.get(name)
    )
    _isolate_node_fallbacks(monkeypatch, path_dirs=(tmp_path,))
    monkeypatch.setattr(
        acpx_module,
        "_probe_participant_cli_compatibility",
        lambda _path, _executable: (version, ()),
    )
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    for name in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL"):
        monkeypatch.delenv(name, raising=False)

    adapter = adapter_class()
    with acpx_module.active_discussion_scope():
        plan = adapter.build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=model,
            task_id="t-1",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": participant,
                "correlation_id": "corr-1",
                "idempotency_key": "idem-1",
            },
        )

    assert adapter.name == f"acpx-{participant}-shadow"
    assert "--agent" in plan.cmd
    command = plan.cmd[plan.cmd.index("--agent") + 1]
    command_tokens = shlex.split(command)
    # AGY rides the project text ACP server via node; GLM and DeepSeek are
    # native ``opencode acp --pure`` participants (#6805).
    assert command_tokens[0] == binaries["node" if participant == "agy" else provider_binary]
    assert provider_binary in " ".join(command_tokens)
    assert plan.cmd[-3:] == ["exec", "-f", "-"]
    assert plan.metadata["model"] == model
    assert plan.metadata["provider_cli_version"] == version
    assert plan.metadata["provider_cli_compatibility"] == {
        "agy": "text-plan-sandbox-v1",
        "glm": "native-acp-pure-v1",
        "deepseek": "native-acp-pure-v1",
    }[participant]
    assert "--deny-all" in plan.cmd
    assert "--no-fs" in plan.cmd
    assert "--no-terminal" in plan.cmd
    if participant in ("glm", "deepseek"):
        invocation_model = {
            "glm": "zai-coding-plan/glm-5.3",
            "deepseek": "deepseek/deepseek-flash",
        }[participant]
        assert ("--model", invocation_model) in zip(
            plan.cmd, plan.cmd[1:], strict=False
        )
        _assert_acpx_env_overrides(
            plan.env_overrides,
            expected={
                "ACPX_AUTH_OPENCODE_LOGIN": "1",
                "OPENCODE_CONFIG_CONTENT": '{"permission":{"*":"deny"},"tools":{"*":false}}',
            },
        )
        assert build_agent_env(provider=adapter.name, overrides=plan.env_overrides)[
            "ACPX_AUTH_OPENCODE_LOGIN"
        ] == "1"
        assert build_agent_env(provider=adapter.name, overrides=plan.env_overrides)[
            "OPENCODE_CONFIG_CONTENT"
        ] == plan.env_overrides["OPENCODE_CONFIG_CONTENT"]
    else:
        assert "--model" not in plan.cmd
        expected_sdk = tmp_path / "release/node_modules/@agentclientprotocol/sdk/dist/v1/stable/acp.js"
        assert command_tokens[command_tokens.index("--sdk-url") + 1] == expected_sdk.as_uri()
        _assert_acpx_env_overrides(plan.env_overrides, expected={})


def test_deepseek_shadow_seat_refuses_first_party_egress_in_ci(tmp_path, monkeypatch):
    """#6805: first-party DeepSeek is China-hosted — the ACP seat keeps the
    same CI refusal as the dispatch adapter on its new opencode transport."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    _stub_binary(monkeypatch, tmp_path)

    with acpx_module.active_discussion_scope(), pytest.raises(
        AcpxShadowRefusalError, match=DEEPSEEK_FIRST_PARTY_FORBIDDEN_MARKER
    ):
        AcpxDeepSeekShadowAdapter().build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model="deepseek-v4.1-flash",
            task_id="t-1",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": "deepseek",
                "correlation_id": "corr-1",
                "idempotency_key": "idem-1",
            },
        )


def test_probe_participant_reachability_reports_only_missing_provider_binaries(monkeypatch):
    _patch_provider_binary_lookup(
        monkeypatch,
        lambda name, *_a, **_k: {"opencode": "/usr/local/bin/opencode"}.get(name),
    )

    assert acpx_module.probe_participant_reachability("gemma") is None
    assert acpx_module.probe_participant_reachability("glm") is None
    # DeepSeek shares the opencode transport (#6805).
    assert acpx_module.probe_participant_reachability("deepseek") is None
    # ACPX built-in seats resolve no external provider binary: unprobed.
    assert acpx_module.probe_participant_reachability("codex") is None
    assert acpx_module.probe_participant_reachability("unknown-seat") is None


def test_probe_participant_reachability_flags_deepseek_when_opencode_is_missing(monkeypatch):
    """#6805: the DeepSeek seat degrades on the opencode binary, with the
    opencode remediation."""
    _patch_provider_binary_lookup(monkeypatch, lambda _name, *_a, **_k: None)

    error = acpx_module.probe_participant_reachability("deepseek")

    assert error is not None
    assert "opencode binary not found on PATH" in error
    assert "docs/runbooks/agent-seat-onboarding.md" in error


def test_acpx_compatibility_probe_checks_global_and_builtin_exec_surfaces(monkeypatch):
    class _Proc:
        def __init__(self, stdout: str, returncode: int = 0):
            self.stdout = stdout
            self.stderr = ""
            self.returncode = returncode

    root_help = " ".join((*acpx_module._ACPX_REQUIRED_GLOBAL_FLAGS, "codex participant"))
    required = acpx_module._required_node_major(adapter_label="test")

    def _compatible(argv, **_kwargs):
        # Compatibility probes build a Node-bearing child PATH (#6953).
        if Path(argv[0]).name == "node" and argv[-1] == "--version":
            return _Proc(f"v{required}.14.0\n")
        if argv[-1] == "--version":
            return _Proc("0.14.7\n")
        if argv[1:] == ["--help"]:
            return _Proc(root_help)
        if argv[1:] == ["codex", "exec", "--help"]:
            return _Proc("one-shot --file input")
        raise AssertionError(argv)

    monkeypatch.setattr(acpx_module.subprocess, "run", _compatible)
    assert acpx_module._probe_acpx_cli_compatibility(
        "/tmp/acpx", builtin_agent="codex"
    ) == ("0.14.7", ())

    def _missing_json_strict(argv, **kwargs):
        proc = _compatible(argv, **kwargs)
        if argv[1:] == ["--help"]:
            proc.stdout = root_help.replace("--json-strict", "")
        return proc

    monkeypatch.setattr(acpx_module.subprocess, "run", _missing_json_strict)
    assert acpx_module._probe_acpx_cli_compatibility(
        "/tmp/acpx", builtin_agent="codex"
    ) == ("0.14.7", ("--json-strict",))


@pytest.mark.parametrize(
    ("executable", "help_args", "required_flag"),
    [
        ("agy", (), "--sandbox"),
        ("opencode", ("acp",), "--pure"),
    ],
)
def test_participant_compatibility_probes_exact_invoked_surface(
    monkeypatch, executable, help_args, required_flag
):
    required = {
        "agy": acpx_module._AGY_REQUIRED_FLAGS,
        "opencode": acpx_module._OPENCODE_REQUIRED_ACP_FLAGS,
    }[executable]
    monkeypatch.setattr(
        acpx_module,
        "_probe_participant_cli_version",
        lambda _binary, _executable: "9.9.9",
    )
    monkeypatch.setattr(
        acpx_module,
        "_probe_cli_help",
        lambda _binary, *args: " ".join(required) if args == help_args else "",
    )

    assert acpx_module._probe_participant_cli_compatibility(
        f"/tmp/{executable}", executable
    ) == ("9.9.9", ())

    monkeypatch.setattr(
        acpx_module,
        "_probe_cli_help",
        lambda _binary, *args: "usage "
        + " ".join(flag for flag in required if flag != required_flag),
    )
    assert acpx_module._probe_participant_cli_compatibility(
        f"/tmp/{executable}", executable
    ) == ("9.9.9", (required_flag,))


def test_text_agent_digest_mismatch_refuses_before_spawn(tmp_path, monkeypatch):
    text_agent = tmp_path / "acp_text_agent.mjs"
    text_agent.write_text("unreviewed confinement change\n", encoding="utf-8")
    monkeypatch.setattr(acpx_module, "_TEXT_AGENT_PATH", text_agent)

    with pytest.raises(AcpxShadowRefusalError, match="digest mismatch"):
        acpx_module._require_text_agent(adapter_label="AcpxAgyShadowAdapter")


def test_build_grok_agent_command_quotes_absolute_paths_with_spaces(tmp_path):
    abs_path = tmp_path / "path with spaces" / "grok"
    profile_path = tmp_path / "profile with spaces" / "read only.md"
    abs_path.parent.mkdir(parents=True)
    profile_path.parent.mkdir(parents=True)
    abs_path.write_text("#!/bin/sh\n", encoding="utf-8")
    profile_path.write_text("---\nname: read-only\n---\n", encoding="utf-8")
    cmd = acpx_module._build_grok_agent_command(str(abs_path), str(profile_path))
    tokens = shlex.split(cmd)
    assert tokens[0] == str(abs_path)
    assert tokens[1:] == [
        "agent",
        "--model",
        "grok-4.7",
        "--reasoning-effort",
        "high",
        "--agent-profile",
        str(profile_path),
        "--no-leader",
        "stdio",
    ]


def test_grok_profile_is_exact_and_digest_mismatch_fails_closed(tmp_path, monkeypatch):
    assert acpx_module._require_grok_profile() == str(acpx_module._GROK_PROFILE_PATH)
    assert acpx_module._require_grok_profile(sealed_review=True) == str(
        acpx_module._GROK_SEALED_REVIEW_PROFILE_PATH
    )

    changed = tmp_path / "changed-profile.md"
    changed.write_text("---\nname: changed\n---\n", encoding="utf-8")
    monkeypatch.setattr(acpx_module, "_GROK_PROFILE_PATH", changed)
    with pytest.raises(AcpxShadowRefusalError, match="digest mismatch"):
        acpx_module._require_grok_profile()


def test_probe_grok_version_parses_semver_or_returns_empty(monkeypatch, tmp_path):
    binary = tmp_path / "grok"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)

    class _Proc:
        def __init__(self, stdout: str, stderr: str = "", returncode: int = 0):
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    monkeypatch.setattr(
        acpx_module.subprocess,
        "run",
        lambda *_a, **_k: _Proc("grok 0.2.118 (1e1687c1cf6a)\n"),
    )
    assert acpx_module._probe_grok_version(str(binary)) == "0.2.118"

    monkeypatch.setattr(
        acpx_module.subprocess,
        "run",
        lambda *_a, **_k: _Proc("not a version string"),
    )
    assert acpx_module._probe_grok_version(str(binary)) == ""

    monkeypatch.setattr(
        acpx_module.subprocess,
        "run",
        lambda *_a, **_k: _Proc(
            "wrapper 9.9.9; grok 0.2.118 (1e1687c1cf6a)\n"
        ),
    )
    assert acpx_module._probe_grok_version(str(binary)) == ""

    monkeypatch.setattr(
        acpx_module.subprocess,
        "run",
        lambda *_a, **_k: _Proc(
            "grok 0.2.118 (1e1687c1cf6a)\n",
            "fatal: startup failed\n",
            returncode=1,
        ),
    )
    assert acpx_module._probe_grok_version(str(binary)) == ""

    def _boom(*_a, **_k):
        raise OSError("missing")

    monkeypatch.setattr(acpx_module.subprocess, "run", _boom)
    assert acpx_module._probe_grok_version(str(binary)) == ""


def test_probe_grok_cli_compatibility_checks_required_command_surface(monkeypatch):
    class _Proc:
        def __init__(self, stdout: str, returncode: int = 0):
            self.stdout = stdout
            self.stderr = ""
            self.returncode = returncode

    agent_help = " ".join(acpx_module._GROK_REQUIRED_AGENT_FLAGS)
    required = acpx_module._required_node_major(adapter_label="test")

    def _compatible(argv, **_kwargs):
        # Grok help rides ``_probe_cli_help`` → Node-bearing PATH (#6953).
        if Path(argv[0]).name == "node" and argv[-1] == "--version":
            return _Proc(f"v{required}.14.0\n")
        if argv[-1] == "--version":
            return _Proc("grok 0.3.7 (rolling)\n")
        if argv[1:] == ["agent", "--help"]:
            return _Proc(agent_help)
        if argv[1:] == ["agent", "stdio", "--help"]:
            return _Proc("Run the agent over stdio")
        raise AssertionError(argv)

    monkeypatch.setattr(acpx_module.subprocess, "run", _compatible)
    assert acpx_module._probe_grok_cli_compatibility("/tmp/grok") == ("0.3.7", ())

    def _missing_profile(argv, **kwargs):
        proc = _compatible(argv, **kwargs)
        if argv[1:] == ["agent", "--help"]:
            proc.stdout = agent_help.replace("--agent-profile", "")
        return proc

    monkeypatch.setattr(acpx_module.subprocess, "run", _missing_profile)
    assert acpx_module._probe_grok_cli_compatibility("/tmp/grok") == (
        "0.3.7",
        ("--agent-profile",),
    )

    def _missing_stdio(argv, **kwargs):
        if argv[1:] == ["agent", "stdio", "--help"]:
            return _Proc("", returncode=2)
        return _compatible(argv, **kwargs)

    monkeypatch.setattr(acpx_module.subprocess, "run", _missing_stdio)
    assert acpx_module._probe_grok_cli_compatibility("/tmp/grok") == (
        "0.3.7",
        ("agent stdio",),
    )


@pytest.mark.parametrize("model", ["gpt-5.6-terra", "gpt-5.5", "gpt-6-sol", "gpt-6-astra", "", "auto"])
def test_codex_rejects_unapproved_model_before_binary_probe(tmp_path, monkeypatch, model):
    def unexpected_probe(**kwargs):
        pytest.fail("unapproved model reached binary probe")
    monkeypatch.setattr(acpx_module, "_require_compatible_acpx_binary", unexpected_probe)
    with pytest.raises(AcpxShadowRefusalError, match=r"model=.*rejected"):
        _build(AcpxAdapter(), cwd=tmp_path, model=model)


# --- R75: Claude ACP launcher copy leases ------------------------------------
# Each launch holds a shared flock on its copy's lease: the runner from before
# the copy is exposed until release, the launcher on fd 9 for Claude and every
# descendant that keeps it. Removal needs an exclusive lock on a separate
# descriptor; no /proc scan decides anything.

_LEASE = acpx_module._CLAUDE_ACP_LAUNCHER_COPY_LEASE
_PACKAGED_LAUNCHER = Path(acpx_module.__file__).resolve().parents[1] / "claude_acp_exec.sh"
_UNIX_CHKPWD = Path("/usr/sbin/unix_chkpwd")
_OTHER_GIDS = sorted(set(os.getgroups()) - {os.getgid(), os.getegid()})


@pytest.fixture
def leased_copies(tmp_path, monkeypatch):
    """A running-package stand-in and a private copy base under one trusted test root."""
    root = tmp_path.resolve()
    root.chmod(0o700)
    package = root / "package"
    launcher = package / "agent_runtime" / "claude_acp_exec.sh"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(_PACKAGED_LAUNCHER.read_bytes())
    for path in (package, launcher.parent, launcher):
        path.chmod(0o755)
    monkeypatch.setattr(acpx_module, "machinery_root", lambda: package)
    monkeypatch.setattr(acpx_module, "_CLAUDE_CODE_TRUST_ROOT", root)
    monkeypatch.setattr(acpx_module, "_CLAUDE_ACP_LAUNCHER_COPY_BASE", root / "copies")
    children: list[subprocess.Popen] = []
    yield SimpleNamespace(root=root, copies=root / "copies", children=children)
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
    for name in list(acpx_module._CLAUDE_ACP_COPY_LEASES):
        acpx_module._drop_claude_acp_copy_lease(name)


def _leased_copy() -> Path:
    return Path(acpx_module._require_claude_acp_launcher(adapter_label="X"))


def _release(launcher: Path) -> str:
    return acpx_module._remove_claude_acp_launcher_copy(str(launcher))


def _exclusive_free(lease: Path) -> bool:
    """Whether a separate description could take the lease exclusively now (released at once)."""
    fd = os.open(lease, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


def _age(entry: Path) -> None:
    old = time.time() - acpx_module._CLAUDE_ACP_LAUNCHER_COPY_MAX_AGE_S - 60
    os.utime(entry, (old, old))


def _fake_host(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    host = directory / "claude"
    host.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    host.chmod(0o755)
    return host


def _launch_env(host: Path, **extra: str) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        acpx_module.CLAUDE_ACP_HOST_ENV: str(host),
        acpx_module.CLAUDE_ACP_HOST_IDENTITY_ENV: acpx_module._claude_code_launch_identity(host.stat()),
        **extra,
    }


def _process_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return Path(f"/proc/{pid}/stat").read_text(encoding="ascii").split(") ", 1)[1].startswith("Z")
    except (ProcessLookupError, FileNotFoundError):
        return True


def _kill_orphan(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    wait_until(lambda: _process_gone(pid), timeout=30, message=f"process {pid} to exit")


def test_r75_lease_is_held_shared_before_any_launcher_file_exists(leased_copies, monkeypatch):
    """Condition 2: no launchable copy is ever exposed without the runner's shared lease."""
    real_open = os.open
    checked: list[bool] = []

    def watching_open(path, flags, mode=0o777, *, dir_fd=None):
        if str(path).endswith("claude_acp_exec.sh") and flags & os.O_CREAT:
            copy_dir = Path(path).parents[1]
            assert copy_dir.name in acpx_module._CLAUDE_ACP_COPY_LEASES
            checked.append(_exclusive_free(copy_dir / _LEASE))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(acpx_module.os, "open", watching_open)
    launcher = _leased_copy()
    assert checked == [False]
    lease = launcher.parents[1] / _LEASE
    assert stat.S_IMODE(lease.stat().st_mode) == 0o600
    assert lease.stat().st_nlink == 1


def test_r75_release_closes_only_its_own_reference_and_never_unlocks(leased_copies, monkeypatch):
    """Condition 2: shared on creation, exclusive non-blocking on a separate descriptor; no LOCK_UN."""
    real_flock = fcntl.flock
    calls: list[tuple[int, int]] = []

    def recording_flock(fd, operation):
        calls.append((fd, operation))
        return real_flock(fd, operation)

    monkeypatch.setattr(acpx_module.fcntl, "flock", recording_flock)
    launcher = _leased_copy()
    runner_fd = acpx_module._CLAUDE_ACP_COPY_LEASES[launcher.parents[1].name]
    assert _release(launcher) == "removed"
    operations = [operation for _fd, operation in calls]
    assert operations == [
        fcntl.LOCK_SH | fcntl.LOCK_NB,  # the runner's lease
        fcntl.LOCK_EX | fcntl.LOCK_NB,  # the contention proof, refused
        fcntl.LOCK_EX | fcntl.LOCK_NB,  # the remover, on its own descriptor
    ]
    assert not any(operation & fcntl.LOCK_UN for operation in operations)
    assert calls[0][0] == runner_fd
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}
    with pytest.raises(OSError):
        os.fstat(runner_fd)  # closed, not unlocked


def test_r75_launcher_lease_survives_fork_exec_and_parent_exit(leased_copies, tmp_path):
    """Condition 1: the launcher's fd 9 reaches Claude's grandchild after Claude and the launcher exit."""
    launcher = _leased_copy()
    pidfile = tmp_path / "grandchild.pid"
    host = _fake_host(tmp_path / "host", f"(exec sleep 300) </dev/null >/dev/null 2>&1 &\necho $! > '{pidfile}'\n")
    proc = subprocess.run([str(launcher)], env=_launch_env(host), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    grandchild = int(wait_for_line(pidfile))
    try:
        assert _release(launcher) == "busy"
        assert launcher.exists()
    finally:
        _kill_orphan(grandchild)
    assert acpx_module._remove_claude_acp_copy_dir(launcher.parents[1].name, adapter_label="X") == "removed"
    assert not launcher.parents[1].exists()


@pytest.mark.skipif(
    os.geteuid() == 0 or not (_OTHER_GIDS or (_UNIX_CHKPWD.exists() and _UNIX_CHKPWD.stat().st_mode & stat.S_ISGID)),
    reason="needs a non-root caller and a supplementary group or setgid unix_chkpwd",
)
def test_r75_lease_survives_a_credential_transition(leased_copies, tmp_path):
    """Condition 1: Claude execs a setgid helper; the lease stays with the changed credentials."""
    launcher = _leased_copy()
    if _OTHER_GIDS and not os.statvfs(tmp_path).f_flag & os.ST_NOSUID:
        # A private copy can change effective GID without PAM or a new group membership.
        helper = tmp_path / "sleep"
        helper.write_bytes(Path("/bin/sleep").read_bytes())
        os.chown(helper, -1, _OTHER_GIDS[0])
        helper.chmod(stat.S_ISGID | 0o710)
        command = [str(helper), "300"]
    else:
        # Keep exercising the original transition on single-group and nosuid-scratch hosts.
        helper = _UNIX_CHKPWD
        command = [str(helper), pwd.getpwuid(os.getuid()).pw_name, "nullok"]
    target_gid = helper.stat().st_gid
    assert target_gid != os.getegid()
    host = _fake_host(tmp_path / "host", f"exec {shlex.join(command)}\n")
    child = subprocess.Popen(
        [str(launcher)], env=_launch_env(host), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    leased_copies.children.append(child)

    def transitioned() -> bool:
        assert child.poll() is None, child.stderr.read().decode()
        gids = Path(f"/proc/{child.pid}/status").read_text(encoding="ascii").split("\nGid:\t", 1)[1].split()[:4]
        return int(gids[1]) == target_gid

    wait_until(transitioned, timeout=30, message="the setgid helper to run")
    # Non-dumpable after the transition: the old /proc scan could not read it.
    with pytest.raises(PermissionError):
        os.listdir(f"/proc/{child.pid}/fd")
    assert _release(launcher) == "busy"
    assert launcher.exists()
    child.kill()
    child.wait(timeout=30)
    assert acpx_module._remove_claude_acp_copy_dir(launcher.parents[1].name, adapter_label="X") == "removed"
    assert not launcher.parents[1].exists()


_NON_DUMPABLE_SLEEPER = (
    "import ctypes, sys, time\n"
    "assert ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) == 0\n"  # PR_SET_DUMPABLE, 0
    "print('ready', flush=True)\n"
    "time.sleep(300)\n"
)


def _non_dumpable(leased_copies, *, pass_fds=()) -> subprocess.Popen:
    child = subprocess.Popen(
        [sys.executable, "-c", _NON_DUMPABLE_SLEEPER], stdout=subprocess.PIPE, text=True, pass_fds=pass_fds
    )
    leased_copies.children.append(child)
    assert child.stdout.readline() == "ready\n"
    with pytest.raises(PermissionError):
        os.listdir(f"/proc/{child.pid}/fd")
    return child


def test_r75_unrelated_unreadable_processes_do_not_block_release(leased_copies):
    """R75 regression: a same-account non-dumpable process unrelated to the copy no longer fails release."""
    _non_dumpable(leased_copies)
    launcher = _leased_copy()
    assert _release(launcher) == "removed"
    assert not launcher.parents[1].exists()


def test_r75_a_non_dumpable_lease_holder_still_blocks_release(leased_copies):
    launcher = _leased_copy()
    fd = os.open(launcher.parents[1] / _LEASE, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        holder = _non_dumpable(leased_copies, pass_fds=(fd,))
    finally:
        os.close(fd)
    assert _release(launcher) == "busy"
    holder.kill()
    holder.wait(timeout=30)
    assert acpx_module._remove_claude_acp_copy_dir(launcher.parents[1].name, adapter_label="X") == "removed"


_FD_RECEIVER = (
    "import os, socket, sys, time\n"
    "sock = socket.socket(fileno=int(sys.argv[1]))\n"
    "_msg, fds, _flags, _addr = socket.recv_fds(sock, 16, 1)\n"
    "sock.close()\n"
    "print(len(fds), flush=True)\n"
    "time.sleep(300)\n"
)


def test_r75_lease_descriptor_passed_over_scm_rights_keeps_the_lease(leased_copies):
    """Condition 1: the lease descriptor itself, passed with SCM_RIGHTS, carries the lease."""
    launcher = _leased_copy()
    lease = launcher.parents[1] / _LEASE
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = subprocess.Popen(
        [sys.executable, "-c", _FD_RECEIVER, str(theirs.fileno())],
        stdout=subprocess.PIPE,
        text=True,
        pass_fds=(theirs.fileno(),),
    )
    leased_copies.children.append(receiver)
    theirs.close()
    fd = os.open(lease, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)
    socket.send_fds(ours, [b"x"], [fd])
    os.close(fd)
    ours.close()
    assert receiver.stdout.readline() == "1\n"
    # The sender's descriptor and the runner's lease are closed; only the receiver holds it.
    assert _release(launcher) == "busy"
    receiver.kill()
    receiver.wait(timeout=30)
    assert acpx_module._remove_claude_acp_copy_dir(launcher.parents[1].name, adapter_label="X") == "removed"


def test_r75_the_launcher_refuses_while_a_remover_holds_the_lease(leased_copies, tmp_path):
    """Launch versus removal: an exclusive holder makes the launcher refuse before Claude runs."""
    launcher = _leased_copy()
    marker = tmp_path / "host-ran"
    host = _fake_host(tmp_path / "host", f": > '{marker}'\n")
    acpx_module._drop_claude_acp_copy_lease(launcher.parents[1].name)
    fd = os.open(launcher.parents[1] / _LEASE, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = subprocess.run([str(launcher)], env=_launch_env(host), capture_output=True, text=True, timeout=30)
    finally:
        os.close(fd)
    assert proc.returncode == 126
    assert "being removed" in proc.stderr
    assert not marker.exists()
    (launcher.parents[1] / _LEASE).unlink()
    proc = subprocess.run([str(launcher)], env=_launch_env(host), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 126
    assert "lease is missing" in proc.stderr
    assert not marker.exists()
    assert not (launcher.parents[1] / _LEASE).exists(), "the launcher must never create the lease"


def test_r75_a_fresh_aged_copy_is_kept_by_a_concurrent_sweep(leased_copies):
    """Launch versus sweep: a copy whose runner still holds the lease survives the sweep at any age."""
    launcher = _leased_copy()
    _age(launcher.parents[1])
    _leased_copy()
    assert launcher.exists()


def _lease_variant(copy_dir: Path, variant: str) -> None:
    lease = copy_dir / _LEASE
    if variant == "missing":
        lease.unlink()
    elif variant == "symlink":
        target = copy_dir / "elsewhere.lock"
        target.touch(mode=0o600)
        lease.unlink()
        lease.symlink_to(target)
    elif variant == "fifo":
        lease.unlink()
        os.mkfifo(lease, 0o600)
    elif variant == "directory":
        lease.unlink()
        lease.mkdir(mode=0o700)
    elif variant == "mode":
        lease.chmod(0o644)
    elif variant == "hardlink":
        os.link(lease, copy_dir / "second-name")
    elif variant == "unreadable":
        lease.chmod(0o000)


@pytest.mark.parametrize(
    "variant", ["missing", "symlink", "fifo", "directory", "mode", "hardlink", "unreadable"]
)
def test_r75_a_copy_without_a_provable_lease_is_refused_and_untouched(leased_copies, variant, caplog):
    """Condition 3: no lease, or one that is not this adapter's, never authorizes removal."""
    if variant == "unreadable" and os.geteuid() == 0:
        pytest.skip("root opens any file")
    launcher = _leased_copy()
    copy_dir = launcher.parents[1]
    acpx_module._drop_claude_acp_copy_lease(copy_dir.name)
    _lease_variant(copy_dir, variant)
    before = sorted(path.name for path in copy_dir.iterdir())
    assert _release(launcher) == "refused"
    assert sorted(path.name for path in copy_dir.iterdir()) == before
    assert launcher.exists()
    assert "refused the private launcher copy" in caplog.text
    if variant == "missing":
        assert not (copy_dir / _LEASE).exists(), "a missing lease is never recreated"
    _age(copy_dir)
    _leased_copy()
    assert launcher.exists(), "the sweep refuses it too"


def test_r75_a_lease_owned_by_another_account_is_not_this_adapters(tmp_path):
    lease = tmp_path / "lease"
    lease.touch(mode=0o600)
    real = lease.stat()
    assert acpx_module._claude_acp_lease_owned(real)
    fields = list(real)
    fields[stat.ST_UID] = real.st_uid + 1
    assert not acpx_module._claude_acp_lease_owned(os.stat_result(fields))


def test_r75_a_lock_error_refuses_removal(leased_copies, monkeypatch):
    launcher = _leased_copy()
    real_flock = fcntl.flock

    def failing_flock(fd, operation):
        if operation & fcntl.LOCK_EX:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, operation)

    monkeypatch.setattr(acpx_module.fcntl, "flock", failing_flock)
    assert _release(launcher) == "refused"
    assert launcher.exists() and (launcher.parents[1] / _LEASE).exists()


def _after_exclusive_lock(monkeypatch, action) -> None:
    """Run ``action`` once, right after the remover's exclusive lock is granted."""
    real_flock = fcntl.flock
    fired: list[bool] = []

    def hooked_flock(fd, operation):
        result = real_flock(fd, operation)
        if operation == fcntl.LOCK_EX | fcntl.LOCK_NB and not fired:
            fired.append(True)
            action()
        return result

    monkeypatch.setattr(acpx_module.fcntl, "flock", hooked_flock)


def test_r75_concurrent_sweep_and_release_remove_a_copy_once(leased_copies, monkeypatch):
    """Condition 3: a sweep racing a release sees the lease held and leaves the copy to the release."""
    launcher = _leased_copy()
    copy_dir = launcher.parents[1]
    _age(copy_dir)
    seen: list[str] = []

    def sweep() -> None:
        base_fd = os.open(leased_copies.copies, os.O_RDONLY | os.O_DIRECTORY)
        try:
            seen.append(acpx_module._remove_leased_claude_acp_copy(base_fd, copy_dir.name))
        finally:
            os.close(base_fd)

    _after_exclusive_lock(monkeypatch, sweep)
    assert _release(launcher) == "removed"
    assert seen == ["busy"]
    assert not copy_dir.exists()
    assert _release(launcher) == "absent"


def test_r75_a_directory_replaced_under_the_lock_is_refused(leased_copies, monkeypatch, tmp_path):
    launcher = _leased_copy()
    copy_dir = launcher.parents[1]
    moved = leased_copies.root / "moved-copy"

    def replace_directory() -> None:
        copy_dir.rename(moved)
        copy_dir.mkdir(mode=0o700)
        (copy_dir / "payload").write_text("keep", encoding="utf-8")

    _after_exclusive_lock(monkeypatch, replace_directory)
    assert _release(launcher) == "refused"
    assert (copy_dir / "payload").read_text(encoding="utf-8") == "keep"
    assert (moved / "agent_runtime" / "claude_acp_exec.sh").exists() and (moved / _LEASE).exists()


def test_r75_a_lease_replaced_under_the_lock_is_refused(leased_copies, monkeypatch):
    launcher = _leased_copy()
    copy_dir = launcher.parents[1]

    def replace_lease() -> None:
        replacement = copy_dir / "replacement"
        replacement.touch(mode=0o600)
        os.replace(replacement, copy_dir / _LEASE)

    _after_exclusive_lock(monkeypatch, replace_lease)
    assert _release(launcher) == "refused"
    assert launcher.exists() and (copy_dir / _LEASE).exists()


def test_r75_the_exclusive_lock_is_held_until_the_copy_is_gone(leased_copies, monkeypatch):
    """Condition 3: removal runs under the remover's exclusive lock, lease removed last."""
    launcher = _leased_copy()
    copy_dir = launcher.parents[1]
    real_rmdir = os.rmdir
    observed: list[tuple[bool, bool]] = []

    def watching_rmdir(path, *, dir_fd=None):
        if path == copy_dir.name:
            observed.append((launcher.exists(), (copy_dir / _LEASE).exists()))
        return real_rmdir(path, dir_fd=dir_fd)

    lease_fd = os.open(copy_dir / _LEASE, os.O_RDONLY)
    real_unlink = os.unlink
    contended: list[bool] = []

    def watching_unlink(path, *, dir_fd=None):
        if path == _LEASE:
            try:
                fcntl.flock(lease_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                contended.append(True)
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(acpx_module.os, "rmdir", watching_rmdir)
    monkeypatch.setattr(acpx_module.os, "unlink", watching_unlink)
    try:
        assert _release(launcher) == "removed"
    finally:
        os.close(lease_fd)
    assert contended == [True]
    assert observed == [(False, False)]


def test_r75_a_filesystem_without_lock_contention_refuses_the_launch(leased_copies, monkeypatch):
    """Condition 4: where a second description is granted the lease, the launch is refused."""
    real_flock = fcntl.flock

    def non_contending_flock(fd, operation):
        try:
            return real_flock(fd, operation)
        except BlockingIOError:
            return None

    monkeypatch.setattr(acpx_module.fcntl, "flock", non_contending_flock)
    with pytest.raises(acpx_module.ClaudeCodeExecutableRefusal) as raised:
        acpx_module._require_claude_acp_launcher(adapter_label="X")
    assert (raised.value.reason, raised.value.failure_code) == ("lock_unsupported", "acp_adapter_incompatible")
    assert not list(leased_copies.copies.iterdir())
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}


def test_r75_a_lock_failure_on_creation_refuses_the_launch(leased_copies, monkeypatch):
    def no_locks(_fd, _operation):
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(acpx_module.fcntl, "flock", no_locks)
    with pytest.raises(acpx_module.ClaudeCodeExecutableRefusal) as raised:
        acpx_module._require_claude_acp_launcher(adapter_label="X")
    assert raised.value.reason == "lock_unsupported"
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}
    # The unexposed copy's lease cannot be locked, so it is kept and reported rather than force-removed.
    assert [path.name for path in leased_copies.copies.iterdir()] != []


def test_r75_a_host_without_util_linux_flock_is_refused_before_a_copy(leased_copies, monkeypatch, tmp_path):
    monkeypatch.setattr(acpx_module, "_CLAUDE_ACP_FLOCK", tmp_path / "no-flock")
    with pytest.raises(acpx_module.ClaudeCodeExecutableRefusal) as raised:
        acpx_module._require_claude_acp_launcher(adapter_label="X")
    assert raised.value.reason == "lock_unsupported"
    assert not leased_copies.copies.exists()


def test_r75_the_lease_contends_on_the_test_filesystem(leased_copies):
    """Condition 4: flock contends between descriptions where these tests run."""
    launcher = _leased_copy()
    lease = launcher.parents[1] / _LEASE
    assert not _exclusive_free(lease)
    acpx_module._drop_claude_acp_copy_lease(launcher.parents[1].name)
    assert _exclusive_free(lease)


def _claude_plan(launcher: Path, host: Path, **env: str) -> InvocationPlan:
    return InvocationPlan(
        cmd=["acpx"],
        cwd=launcher.parent,
        stdin_payload="ping",
        output_file=None,
        env_overrides={
            "CLAUDE_CODE_EXECUTABLE": str(launcher),
            acpx_module.CLAUDE_ACP_HOST_ENV: str(host),
            acpx_module.CLAUDE_ACP_HOST_IDENTITY_ENV: acpx_module._claude_code_launch_identity(host.stat()),
            **env,
        },
        env_unsets=(),
        liveness_paths=(),
        metadata={
            "claude_code_launcher": str(launcher),
            "claude_code_executable": str(host),
            "claude_code_executable_identity": acpx_module._claude_code_identity(host.stat()),
        },
    )


def _claude_parse(plan: InvocationPlan, stdout: str, *, returncode: int = 0):
    return AcpxClaudeShadowAdapter().parse_response(
        stdout=stdout, stderr="", returncode=returncode, output_file=None, plan=plan
    )


def _held(launcher: Path):
    fd = os.open(launcher.parents[1] / _LEASE, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)
    return fd


@pytest.mark.parametrize("cleanup", ["busy", "refused", "failed"])
@pytest.mark.parametrize("stream", ["success", "failure", "host_changed"])
def test_r75_cleanup_never_changes_the_answer_status_or_attestation(
    leased_copies, monkeypatch, tmp_path, cleanup, stream
):
    """Condition 5: busy, refused and failed cleanup are recorded; the parsed result is untouched."""
    launcher = _leased_copy()
    host = _fake_host(tmp_path / "host", "exit 0\n")
    plan = _claude_plan(launcher, host)
    if stream == "host_changed":
        host.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stdout = _TIMEOUT_NDJSON if stream == "failure" else _SUCCESS_NDJSON
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    acpx_module._drop_claude_acp_copy_lease(launcher.parents[1].name)
    clean = acpx_module._attest_claude_code_child(
        AcpxAdapter().parse_response(stdout=stdout, stderr="", returncode=0, output_file=None, plan=plan),
        plan=plan,
        stdout=stdout,
    )
    attestation = plan.metadata.get("claude_code_child_attestation")
    held = None
    if cleanup == "busy":
        held = _held(launcher)
    elif cleanup == "refused":
        (launcher.parents[1] / _LEASE).chmod(0o644)
    else:
        monkeypatch.setattr(
            acpx_module, "_remove_claude_acp_copy_entry", lambda *_a: (_ for _ in ()).throw(OSError(errno.EIO, "x"))
        )
    try:
        parsed = _claude_parse(plan, stdout)
    finally:
        if held is not None:
            os.close(held)
    assert parsed == clean
    assert plan.metadata.get("claude_code_child_attestation") == attestation
    assert plan.metadata["claude_code_launcher_cleanup"] == cleanup
    assert launcher.exists()
    if stream == "success":
        assert (parsed.ok, parsed.response) == (True, "Hello world.")
    else:
        assert parsed.ok is False and parsed.failure_code
    if stream == "host_changed":
        assert attestation == "host_changed"


def test_r75_repeated_cleanup_releases_once(leased_copies, tmp_path):
    launcher = _leased_copy()
    plan = _claude_plan(launcher, _fake_host(tmp_path / "host", "exit 0\n"))
    adapter = AcpxClaudeShadowAdapter()
    adapter.cleanup_invocation(plan)
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
    adapter.cleanup_invocation(plan)
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
    assert _release(launcher) == "absent"
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}


# ACPX stand-in for the runner chain: it runs the adapter's launcher copy the way
# the Claude ACP adapter's SDK does (CLAUDE_CODE_EXECUTABLE), then prints the ACP
# stream. The host stand-in leaves a grandchild that outlives Claude and ACPX.
_CHAIN_ACPX = """#!/bin/sh
"$CLAUDE_CODE_EXECUTABLE" --output-format stream-json </dev/null >/dev/null 2>"$LU_TEST_STATE/launcher.err" || exit 3
lease="${CLAUDE_CODE_EXECUTABLE%/agent_runtime/claude_acp_exec.sh}/lease.lock"
/usr/bin/flock -x -n "$lease" true && echo free > "$LU_TEST_STATE/during" || echo held > "$LU_TEST_STATE/during"
cat "$LU_TEST_STATE/stream.ndjson"
[ -z "$LU_TEST_HANG" ] || exec sleep 300
"""
_CHAIN_HOST = """case $LU_TEST_GRANDCHILD in
keep) (exec sleep 300) </dev/null >/dev/null 2>&1 & echo $! > "$LU_TEST_STATE/grandchild.pid" ;;
close) (exec 9<&-; exec sleep 300) </dev/null >/dev/null 2>&1 & echo $! > "$LU_TEST_STATE/grandchild.pid" ;;
esac
"""


def _run_chain(leased_copies, tmp_path, monkeypatch, *, grandchild="", hang=False, cmd=None, hard_timeout=60):
    from lu_machinery.agent_runtime import runner

    state = tmp_path / "state"
    state.mkdir()
    (state / "stream.ndjson").write_text(_SUCCESS_NDJSON, encoding="utf-8")
    acpx = tmp_path / "fake-acpx"
    acpx.write_text(_CHAIN_ACPX, encoding="utf-8")
    acpx.chmod(0o755)
    host = _fake_host(tmp_path / "host", _CHAIN_HOST)
    launcher = _leased_copy()
    plan = _claude_plan(
        launcher,
        host,
        LU_TEST_STATE=str(state),
        LU_TEST_GRANDCHILD=grandchild,
        LU_TEST_HANG="1" if hang else "",
    )
    plan = replace(plan, cmd=cmd or [str(acpx)], cwd=tmp_path)
    monkeypatch.setattr(runner, "write_record", lambda _record: None)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    kwargs = dict(
        agent_name="acpx-claude-shadow",
        adapter=AcpxClaudeShadowAdapter(),
        plan=plan,
        prompt="ping",
        mode="read-only",
        cwd=tmp_path,
        model=CURRENT_OPUS,
        task_id="t-r75-chain",
        session_id=None,
        entrypoint="delegate",
        hard_timeout=hard_timeout,
        stall_timeout=hard_timeout,
    )
    return runner, kwargs, launcher, plan, state


@pytest.mark.parametrize("grandchild", ["keep", "close"])
def test_r75_runner_chain_keeps_the_answer_and_the_lease(leased_copies, tmp_path, monkeypatch, grandchild):
    """Conditions 1 and 5 through the runner: ACPX -> launcher -> Claude -> surviving grandchild.

    ``keep``: the grandchild keeps fd 9 after Claude, the launcher and ACPX exit, so release is busy
    and the answer stands. ``close``: the grandchild drops fd 9; the runner's own lease held the
    copy for the whole ask, and release then removes it.
    """
    runner, kwargs, launcher, plan, state = _run_chain(leased_copies, tmp_path, monkeypatch, grandchild=grandchild)
    outcome = runner._execute_invocation_once(**kwargs)
    grandchild_pid = int(wait_for_line(state / "grandchild.pid"))
    try:
        assert (outcome.parse.ok, outcome.parse.response) == (True, "Hello world."), (
            state / "launcher.err"
        ).read_text(encoding="utf-8")
        assert (state / "during").read_text(encoding="utf-8") == "held\n"
        if grandchild == "keep":
            assert plan.metadata["claude_code_launcher_cleanup"] == "busy"
            assert launcher.exists()
        else:
            assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
            assert not launcher.parents[1].exists()
    finally:
        _kill_orphan(grandchild_pid)
    if grandchild == "keep":
        _age(launcher.parents[1])
        _leased_copy()
        assert not launcher.parents[1].exists()


def test_r75_runner_timeout_releases_the_copy_and_keeps_the_failure(leased_copies, tmp_path, monkeypatch):
    runner, kwargs, launcher, plan, _state = _run_chain(leased_copies, tmp_path, monkeypatch, hang=True)
    kwargs.update(hard_timeout=2, stall_timeout=2)
    outcome = runner._execute_invocation_once(**kwargs)
    assert outcome.kill_reason == "hard_timeout"
    # The timeout's own failure stands: the copy's release did not rewrite it.
    unreleased = AcpxAdapter().parse_response(
        stdout=outcome.stdout_text, stderr=outcome.stderr_text, returncode=outcome.returncode, output_file=None, plan=plan
    )
    assert (outcome.parse.ok, outcome.parse.failure_code) == (unreleased.ok, unreleased.failure_code)
    assert outcome.parse.ok is False
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
    assert not launcher.parents[1].exists()


def test_r75_runner_cancellation_releases_the_copy(leased_copies, tmp_path, monkeypatch):
    runner, kwargs, launcher, plan, state = _run_chain(leased_copies, tmp_path, monkeypatch, hang=True)
    real_sleep = time.sleep
    cancelled: list[bool] = []

    def cancel(seconds):
        """One interrupt, as from a single Ctrl-C, once the runner waits on a launched child."""
        if not cancelled and threading.current_thread() is threading.main_thread() and (state / "during").exists():
            cancelled.append(True)
            raise KeyboardInterrupt
        real_sleep(seconds)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(runner.time, "sleep", cancel)
        runner._execute_invocation_once(**kwargs)
    assert cancelled == [True]
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
    assert not launcher.parents[1].exists()
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}


def test_r75_runner_spawn_failure_releases_the_copy(leased_copies, tmp_path, monkeypatch):
    runner, kwargs, launcher, plan, _state = _run_chain(
        leased_copies, tmp_path, monkeypatch, cmd=[str(tmp_path / "no-such-acpx")]
    )
    with pytest.raises(runner.AgentUnavailableError):
        runner._execute_invocation_once(**kwargs)
    assert plan.metadata["claude_code_launcher_cleanup"] == "removed"
    assert not launcher.parents[1].exists()
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}


# Deterministic interleaving for the launcher (review F1): ptrace stops the
# launch at the exec of util-linux flock, after the launcher opened fd 9 and
# before the lock is taken, so a removal can complete in exactly that window.
_PTRACE_TRACEME, _PTRACE_CONT, _PTRACE_SETOPTIONS = 0, 7, 0x4200
_PTRACE_OPTIONS = 0x2 | 0x4 | 0x8 | 0x10  # trace fork, vfork, clone and exec
_PTRACE_EVENT_EXEC = 4
_WAIT_ALL = 0x40000000  # __WALL: also report traced processes that are not our children


def _ptrace(request: int, pid: int, data: int = 0) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.ptrace.restype = ctypes.c_long
    libc.ptrace.argtypes = (ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    if libc.ptrace(request, pid, None, ctypes.c_void_p(data)) == -1:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _launch_pausing_at_flock(argv: list[str], env: dict[str, str], tmp_path: Path, at_flock) -> tuple[int, str]:
    """Run ``argv`` traced; call ``at_flock()`` once /usr/bin/flock is exec'd, before it runs."""
    flock_binary = os.path.realpath(acpx_module._CLAUDE_ACP_FLOCK)
    stderr_path = tmp_path / "launcher.stderr"
    with stderr_path.open("wb") as stderr:
        proc = subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
            preexec_fn=lambda: _ptrace(_PTRACE_TRACEME, 0),
        )
    _pid, status = os.waitpid(proc.pid, _WAIT_ALL)
    assert os.WIFSTOPPED(status), status  # stopped at its own exec
    _ptrace(_PTRACE_SETOPTIONS, proc.pid, _PTRACE_OPTIONS)
    _ptrace(_PTRACE_CONT, proc.pid)
    paused = False
    while True:
        pid, status = os.waitpid(-1, _WAIT_ALL)
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            if pid == proc.pid:
                proc.returncode = os.waitstatus_to_exitcode(status)
                break
            continue
        signal_number, event = os.WSTOPSIG(status), status >> 16
        if event == _PTRACE_EVENT_EXEC and not paused and os.path.realpath(f"/proc/{pid}/exe") == flock_binary:
            paused = True
            at_flock()
        deliver = 0 if event or signal_number in (signal.SIGTRAP, signal.SIGSTOP) else signal_number
        _ptrace(_PTRACE_CONT, pid, deliver)
    assert paused, "the launcher never ran util-linux flock"
    return proc.returncode, stderr_path.read_text(encoding="utf-8")


def test_r75_a_launch_whose_lease_is_removed_before_it_locks_refuses(leased_copies, tmp_path):
    """Review F1: the launcher opened fd 9, then the copy was released and removed before flock ran.

    flock then succeeds on the unlinked inode; the launcher must see that fd 9 is no longer the
    lease and refuse before Claude runs.
    """
    launcher = _leased_copy()
    marker = tmp_path / "host-ran"
    host = _fake_host(tmp_path / "host", f": > '{marker}'\n")
    outcomes: list[str] = []

    def remove_now() -> None:
        outcomes.append(_release(launcher))

    returncode, stderr = _launch_pausing_at_flock([str(launcher)], _launch_env(host), tmp_path, remove_now)
    assert outcomes == ["removed"]
    assert not launcher.parents[1].exists()
    assert returncode == 126, stderr
    assert "removed while this launch started" in stderr
    assert not marker.exists(), "Claude ran from a copy that was already removed"


def test_r75_an_undisturbed_traced_launch_still_runs_claude(leased_copies, tmp_path):
    """Control for the interleaving test: the same tracing without a removal launches Claude."""
    launcher = _leased_copy()
    marker = tmp_path / "host-ran"
    host = _fake_host(tmp_path / "host", f": > '{marker}'\n")
    returncode, stderr = _launch_pausing_at_flock([str(launcher)], _launch_env(host), tmp_path, lambda: None)
    assert returncode == 0, stderr
    assert marker.exists()


@pytest.mark.parametrize("target", ["directory", "lease"])
def test_r75_a_metadata_error_during_cleanup_keeps_the_answer(leased_copies, tmp_path, monkeypatch, caplog, target):
    """Review F2: an fstat error inside removal is a recorded ``failed``, never a lost answer."""
    launcher = _leased_copy()
    plan = _claude_plan(launcher, _fake_host(tmp_path / "host", "exit 0\n"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    real_fstat = os.fstat

    victim = (launcher.parents[1] / _LEASE if target == "lease" else launcher.parents[1]).stat()

    def failing_fstat(fd):
        result = real_fstat(fd)
        if (result.st_dev, result.st_ino) == (victim.st_dev, victim.st_ino):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return result

    monkeypatch.setattr(acpx_module.os, "fstat", failing_fstat)
    parsed = _claude_parse(plan, _SUCCESS_NDJSON)
    monkeypatch.setattr(acpx_module.os, "fstat", real_fstat)
    assert (parsed.ok, parsed.response) == (True, "Hello world.")
    assert plan.metadata["claude_code_launcher_cleanup"] == "failed"
    assert launcher.exists() and (launcher.parents[1] / _LEASE).exists()
    assert acpx_module._CLAUDE_ACP_COPY_LEASES == {}
    assert "could not remove the private launcher copy" in caplog.text


def test_r75_an_unexpected_cleanup_exception_keeps_the_answer(leased_copies, tmp_path, monkeypatch, caplog):
    launcher = _leased_copy()
    plan = _claude_plan(launcher, _fake_host(tmp_path / "host", "exit 0\n"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def broken(*_args, **_kwargs):
        raise RuntimeError("fixture")

    monkeypatch.setattr(acpx_module, "_remove_claude_acp_launcher_copy", broken)
    parsed = _claude_parse(plan, _SUCCESS_NDJSON)
    assert (parsed.ok, parsed.response) == (True, "Hello world.")
    assert plan.metadata["claude_code_launcher_cleanup"] == "failed"
    AcpxClaudeShadowAdapter().cleanup_invocation(plan)
    assert plan.metadata["claude_code_launcher_cleanup"] == "failed"
    assert "cleanup raised" in caplog.text
