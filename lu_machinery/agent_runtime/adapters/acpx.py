"""ACPX bounded read-only transport (#6027, #6043, #6078, #6130, #6158).

Wraps the project-local ``acpx`` headless CLI
(https://www.npmjs.com/package/acpx) for the Agent Client Protocol (ACP).

Direct-only seats in this module cover the fixed participant registry:

- ``AcpxAdapter`` / ``acpx-codex-shadow`` (#6027) — fixed Codex participant
  via ``acpx … codex exec``
- ``AcpxGrokShadowAdapter`` / ``acpx-grok-shadow`` (#6043) — fixed Grok
  participant via a custom ``--agent`` command that forces native Grok
  ``agent … --agent-profile <hash-pinned-no-tool-profile> --no-leader stdio``
  (never the built-in ``grok-build`` name, which cannot place parent flags
  before ``stdio``)
- built-in ACP participants for Claude, Cursor, and Pool
- source-blind project ACP wrappers for AGY and DeepSeek
- native OpenCode ACP for the Z.AI GLM subscription route

No seat is registered for model selection, catalog, review eligibility, or
failover (``cli_available: False``). They are not a second coordination plane:
fleet-comms remains the durable authority and shadow comparison stays optional.

Contract captured empirically from the local ``acpx@0.13.0`` install
(``node_modules/acpx``), not guessed:

- ``exec`` is always one-shot and never reuses a saved session or queue
  owner — confirmed by reading ``handleExec`` in ``dist/cli.js``, which calls
  ``runOnce()`` directly instead of the queue-owner path ``prompt`` uses.
  This is what makes ``codex exec`` / custom-agent ``exec`` structurally safe
  for a stateless, no-queue, non-persistent shadow call: we never need to
  reject "queue" or "session" behavior at our own layer because the CLI
  subcommand itself has none.
- Exit codes (``src/types.ts`` EXIT_CODES): SUCCESS=0, ERROR=1, USAGE=2,
  TIMEOUT=3, NO_SESSION=4, PERMISSION_DENIED=5, INTERRUPTED=130.
- ``--format json --json-strict`` streams the raw ACP JSON-RPC exchange as
  NDJSON on stdout, one message per line, and suppresses non-JSON noise on
  stderr. On failure the CLI's own top-level handler appends one final
  ``{"jsonrpc":"2.0","id":null,"error":{...,"data":{"acpxCode":...}}}`` line
  (verified live against the compatibility-probed binary: a ``--timeout`` breach produced
  exactly this shape with ``data.acpxCode == "TIMEOUT"``, exit code 3; a bad
  ``--agent`` path produced ``data.acpxCode == "RUNTIME"``, exit code 1).
  ``data.acpxCode``/``data.detailCode`` are drawn from
  ``OUTPUT_ERROR_CODES``/free-form detail codes in
  ``live-checkpoint-*.js`` (e.g. ``AUTH_REQUIRED``, ``AGENT_DISCONNECTED``,
  ``QUEUE_PROTOCOL_INVALID_JSON``).
- ACP wire shapes (``@agentclientprotocol/sdk`` schema, a direct acpx
  dependency): agent text arrives as ``session/update`` notifications with
  ``params.update.sessionUpdate == "agent_message_chunk"`` and
  ``params.update.content == {"type": "text", "text": "..."}``; the terminal
  ``session/prompt`` response carries ``result.stopReason`` in
  ``{"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"}``.
  Chunks of one assistant message are concatenated. A new ``messageId`` on
  the update, or a new ``params._meta.streamStartMs`` when ``messageId`` is
  absent, starts another message and is separated by a newline (#10005).
  ``chunkId`` is not a message boundary. Grok 1.0.46 ACP chunks omit
  ``messageId`` and carry the boundary on ``streamStartMs``.
- Auth method selection under ``--auth-policy fail`` is explicit via non-secret
  per-process selectors such as ``ACPX_AUTH_CHAT_GPT=1`` (Codex ChatGPT login)
  and ``ACPX_AUTH_CACHED_TOKEN=1`` (Grok cached native login). Never invent
  additional selectors; never read/store/log credentials. The Grok selector
  was verified live against the fixed custom ``--agent`` command: the
  selector produced a successful one-shot response, while the same runtime
  path with the selector stripped failed closed as ``AUTH_REQUIRED``.

Ordinary Codex calls are refused before spawn. ACPX client controls alone
cannot disable provider-side tools. Other ordinary calls pass
``--deny-all --no-fs --no-terminal --allowed-tools ""``. The one formal-review
exception retains ``--no-fs`` and ``--no-terminal`` while admitting only five
exact ``mcp__sealed_review__*`` tools from a parent-owned config and a
content-verified helper; its permission policy defaults every other request to
deny. The adapter rejects any different config, helper, interpreter, snapshot
mode, or tool-config key before spawn.

Issues: #6027, #6043, #6078, #6130, #6158.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import grp
import hashlib
import json
import logging
import os
import platform
import pwd
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
from collections import ChainMap
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache, partial
from importlib.metadata import version as distribution_version
from pathlib import Path, PurePosixPath
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import (
    machinery_path,
    machinery_root,
    project_interpreter,
)
from lu_machinery.config_layer.agent_defaults import (
    LiveDefault,
    LiveMapping,
    load_agent_defaults,
)
from lu_machinery.guardrails import worktree_containment as _worktree_containment

from ..binary_resolve import resolve_agent_binary
from ..jsonl import jsonl_lines
from ..result import ParseResult
from ..routes import deepseek_first_party_error, is_deepseek_first_party_forbidden_in_ci
from .base import InvocationPlan
from .cursor import _load_cursor_api_key_from_env_file
from .glm import assert_glm_egress_allowed

_logger = logging.getLogger(__name__)

# Deepest JSON this module reads (json_depth): free-form provider output.
_JSON_MAX_DEPTH = 512

# Env var gating the transport. ``shadow`` is the comparison path; ``active``
# is accepted only inside the controller-owned context below. Unset, ``off``,
# and unrecognized values refuse to spawn.
TRANSPORT_ENV = "LU_ACPX_TRANSPORT"

# Rolling compatibility contracts. Versions are observed for telemetry only;
# every executable is admitted from the exact command/flag surface this module
# will invoke. A compatible in-place upgrade is accepted immediately, while a
# changed surface fails before prompt delivery.
ACPX_CLI_COMPATIBILITY_CONTRACT = "json-one-shot-v1"
CLAUDE_ACP_ADAPTER_COMPATIBILITY_CONTRACT = "installed>=0.64.2<1"
AGY_CLI_COMPATIBILITY_CONTRACT = "text-plan-sandbox-v1"
OPENCODE_CLI_COMPATIBILITY_CONTRACT = "native-acp-pure-v1"
# Sealed reviewers retain their deliberately constrained baseline unless their
# adapter derives a reviewed evidence-reading budget. Ordinary advisory asks
# need enough turns for a model to consult and return a complete response.
ACPX_DEFAULT_MAX_TURNS = 1
ACPX_ORDINARY_ASK_MAX_TURNS = 8
_CLAUDE_ACP_SEALED_READ_CHUNK_BYTES = 24 * 1024
_CLAUDE_ACP_INLINE_RESULT_CHARS = 48 * 1024
_CLAUDE_ACP_FALLBACK_READ_CHUNK_BYTES = 8 * 1024
_CLAUDE_ACP_MAX_SEALED_READ_CHUNKS = 96
_CLAUDE_ACP_SEALED_REVIEW_TURN_OVERHEAD = 6

_ACPX_REQUIRED_GLOBAL_FLAGS: tuple[str, ...] = (
    "--agent",
    "--cwd",
    "--format",
    "--json-strict",
    "--auth-policy",
    "--deny-all",
    "--non-interactive-permissions",
    "--no-fs",
    "--no-terminal",
    "--allowed-tools",
    "--max-turns",
    "--prompt-retries",
    "--model",
)
_AGY_REQUIRED_FLAGS: tuple[str, ...] = (
    "--print",
    "--mode",
    "--sandbox",
    "--disable-slash-commands",
    "--print-timeout",
    "--output-format",
    "--model",
    "--log-file",
)
_OPENCODE_REQUIRED_ACP_FLAGS: tuple[str, ...] = ("--pure",)


_INVOCATION_DEFAULTS: ContextVar[dict[str, Any] | None] = ContextVar("acp_defaults", default=None)


def _settings() -> dict[str, Any]:
    return _INVOCATION_DEFAULTS.get() or load_agent_defaults()


@contextmanager
def _pin_settings() -> Iterator[None]:
    """Use one revision for admission, CLI probes, argv, environment and telemetry."""
    with _INVOCATION_DEFAULTS.set(_settings()):
        yield


def _acp_model(agent: str) -> str:
    row = _settings()["acpx"][f"acpx-{agent}-shadow"]
    model: str = row["adapter_default_model"] if "adapter_default_model" in row else row["default_model"]
    return model


def _acp_effort(agent: str) -> str:
    effort: str = _settings()["acpx"][f"acpx-{agent}-shadow"]["fixed_effort"]
    return effort


def _acp_wire_model(agent: str) -> str:
    routes: dict[str, str] = _settings()["agents"][agent]["wire_models"]
    return routes[_acp_model(agent)]


def _acp_allowed_models(agent: str) -> frozenset[str]:
    return frozenset({_acp_model(agent)})


def _claude_cli_floors() -> dict[str, tuple[int, int, int]]:
    return {_acp_model("claude"): (2, 1, 328)}


def _cursor_argv_models() -> dict[str, str]:
    row = _settings()["acpx"]["acpx-cursor-shadow"]
    return {_acp_model("cursor"): row["argv_model"]}


# Compatibility exports for tools that import a pin. Adapters resolve live.
CLAUDE_ACP_MODEL = CLAUDE_ACP_OPUS_MODEL = _acp_model("claude")
CURSOR_ACP_MODEL = _acp_model("cursor")
CURSOR_ACP_MODELS = frozenset({CURSOR_ACP_MODEL})
# The ACP Claude seat launches the host Claude Code executable (#10500). This is
# the single per-model floor table: a pinned executable below its model's floor
# is refused before prompt delivery. Models without an entry use the global
# CLAUDE_MIN_SUPPORTED_CLI_VERSION. Opus 5.6 needs Claude Code 2.1.280+, and
# claude-agent-acp 0.117.1 needs 2.1.328+: it sends MCP servers and settings
# over stdin, and an older executable fails the session at startup.
CLAUDE_ACP_MIN_CLAUDE_CODE_VERSIONS = LiveMapping(_claude_cli_floors)
# Cursor accepts only the CLI selector at admission but executes a bare ID.
CURSOR_ACP_ARGV_MODELS = LiveMapping(_cursor_argv_models)
# OpenCode advertises its existing local login as ACP auth method
# ``opencode-login``. ACPX maps that method ID deterministically to this
# non-secret selector; the value is never a credential.
GLM_AUTH_OPENCODE_LOGIN_ENV = "ACPX_AUTH_OPENCODE_LOGIN"

# Private overrides for hermetic tests, never environment configuration.
_ACPX_BINARY: Path | None = None
_NODE_PREFIX: Path | None = None
_NODE_CONTRACT: Path | None = None

# Fixed host install locations for Node. Ambient PATH alone is not enough:
# Cursor sandboxes / review jails often set PATH=/usr/bin:/bin, and the
# project-local acpx shim is ``#!/usr/bin/env node`` (#6953). Linked
# Homebrew ``node`` is often newer than ``.nvmrc``; keg-only
# ``node@<major>`` paths are appended at resolve time from that contract.
_NODE_HOST_BIN_DIRS = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)
# ``node --version`` prints a single line like ``v22.23.2``.
_NODE_VERSION_LINE_RE = re.compile(r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")
_CLAUDE_ACP_PACKAGE = "@agentclientprotocol/claude-agent-acp"
_CLAUDE_ACP_MIN_VERSION = (0, 64, 2)
_CLAUDE_ACP_MAX_VERSION = (1, 0, 0)
_CLAUDE_ACP_MANIFEST_LIMIT_BYTES = 64 * 1024
_STRICT_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_TEXT_AGENT_PATH = machinery_path("agent_runtime/acp_text_agent.mjs")
_TEXT_AGENT_SHA256 = "df357d04e33a15efce1c436ac6a9655586073c48f77677109f34bb249d797116"
# OpenCode takes an ACP prompt that starts with "/" as a command, and then runs the
# !`shell` parts and reads the @paths of its text without asking any permission. This
# first line keeps every prompt ordinary text, where OpenCode does neither (#3410).
_OPENCODE_PROMPT_HEAD = "Message:\n"


def _opencode_text_only_env() -> dict[str, str]:
    """OpenCode settings that leave a text-only ask no tool, whatever the user or the working folder configures.

    The rules of the active agent come after the top-level ones, so the ask runs
    as its own agent with its own deny. User settings for an agent of the same name
    would still win (``mode``, ``disable``, an earlier ``*``), so each launch takes
    a new name, and OpenCode reads no settings from the working folder (#3410).
    """
    agent = f"acp-text-only-{secrets.token_hex(16)}"
    config = {
        "permission": {"*": "deny"},
        "tools": {"*": False},
        "agent": {agent: {"mode": "primary", "permission": {"*": "deny"}}},
        "default_agent": agent,
    }
    return {
        "OPENCODE_CONFIG_CONTENT": json.dumps(config, separators=(",", ":"), sort_keys=True),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    }


_OPENCODE_SEALED_REVIEW_CONFIG = json.dumps(
    {
        # OpenCode normalizes MCP tools to <server>_<tool>. Keep every
        # built-in and every other MCP server denied while making only the
        # parent-pinned sealed reader visible to the provider.
        "permission": {"*": "deny", "sealed_review_*": "allow"},
        # OpenCode otherwise replaces tool results above 50 KiB with a path in
        # its local tool-output directory. The sealed reviewer cannot read
        # that directory by design, so keep each bounded required-read result
        # inline. The MCP itself still enforces the tighter 384 KiB streamed
        # response and 2 MiB complete-evidence ceilings; 3 MiB leaves bounded
        # room for the authenticated chunks' JSON envelope.
        "tool_output": {"max_bytes": 3 * 1024 * 1024, "max_lines": 100_000},
    },
    separators=(",", ":"),
    sort_keys=True,
)

# Rolling native Grok CLI compatibility contract for the Grok ACPX seat.
# Built-in acpx ``grok-build`` is intentionally unused: it expands to
# ``grok agent stdio`` without a place for the parent flags required by this
# adapter. The CLI version is observed for telemetry, but compatibility is
# decided from the command and flags we actually invoke rather than semver.
GROK_CLI_COMPATIBILITY_CONTRACT = "agent-stdio-v1"
_GROK_REQUIRED_AGENT_FLAGS: tuple[str, ...] = (
    "--model",
    "--reasoning-effort",
    "--agent-profile",
    "--no-leader",
)
GROK_SHADOW_MODEL = _acp_model("grok")
GROK_SHADOW_EFFORT = _acp_effort("grok")
_GROK_PROFILE_PATH = machinery_path("agent_runtime/profiles/acpx-grok-read-only.md")
_GROK_PROFILE_SHA256 = "5831398f7204be279e908371b5f0990d5e5e725a323091232e184083649d7158"
_GROK_SEALED_REVIEW_PROFILE_PATH = machinery_path("agent_runtime/profiles/acpx-grok-sealed-review.md")
_GROK_SEALED_REVIEW_PROFILE_SHA256 = "e6527f1f0f4b67f8b52fed9f7ca74f7ecd35e0e76920c54f23639465ddac5605"
# Non-secret acpx 0.13.0 auth-method selector for a cached native Grok login.
GROK_AUTH_CACHED_TOKEN_ENV = "ACPX_AUTH_CACHED_TOKEN"
# Ambient XAI API-key selectors that would compete with cached_token under
# --auth-policy fail. Scrubbed from the child env so the only accepted path
# is the cached native login selector above. Never read as credential values.
_GROK_XAI_API_KEY_ENV_UNSETS: tuple[str, ...] = (
    "XAI_API_KEY",
    "GROK_API_KEY",
    "ACPX_AUTH_XAI_API_KEY",
    "ACPX_AUTH_API_KEY",
)

# Node module-resolution controls never reach an ACP Node process, whether
# inherited or seat-supplied (C-4952, R95): NODE_OPTIONS can preload code or
# add export conditions, and NODE_PATH adds unauthenticated module folders.
_ACP_NODE_ENV_UNSETS: tuple[str, ...] = ("NODE_OPTIONS", "NODE_PATH")


def _acp_probe_env() -> dict[str, str]:
    """The caller's environment without Node resolution controls, for direct preparation probes.

    Version probes run before any plan exists, so plan ``env_unsets`` cannot cover them.
    """
    return {name: value for name, value in os.environ.items() if name not in _ACP_NODE_ENV_UNSETS}

# tool_config allowlist. Anything outside this set is rejected before spawn
# — this is the enforcement point for "unsupported permission/tool config"
# in the approved reject-before-spawn list. No key here can loosen
# confinement; each seat re-affirms its own fixed target_agent.
# "correlation_id"/"idempotency_key" are local runtime metadata only
# (see _require_local_metadata_field): never forwarded to the ACP wire protocol.
_ALLOWED_TOOL_CONFIG_KEYS = frozenset(
    {
        "acpx_shadow",
        "acpx_discussion",
        "acpx_transport",
        "target_agent",
        "correlation_id",
        "idempotency_key",
        "sealed_review_mcp_config",
    }
)

_SEALED_REVIEW_TOOL_NAMES = (
    "mcp__sealed_review__list_files",
    "mcp__sealed_review__read_file",
    "mcp__sealed_review__read_required",
    "mcp__sealed_review__read_required_all",
    "mcp__sealed_review__search_text",
)
_CLAUDE_SEALED_REVIEW_TOOL_NAMES = ("mcp__sealed_review__read_required",)
_CLAUDE_SEALED_REVIEW_SYSTEM_PROMPT = (
    "You are a stateless read-only formal code reviewer. Follow the user's "
    "parent-authenticated sealed-evidence and output-schema instructions literally. "
    "Use ToolSearch only to load mcp__sealed_review__read_required, then call that "
    "reader from the requested cursor until eof=true. Do not call ReportFindings or "
    "any other built-in or MCP tool. Return the requested canonical JSON object as "
    "the final assistant message with no prose, markdown, or trailing text. Each "
    "finding must contain exactly the requested canonical keys; do not add provider "
    "annotations such as verbatim_note, even when null."
)


def _normalize_grok_sealed_result(result: object, *, tool_name: str) -> object:
    """Unwrap Grok's authenticated MCP envelope into the provider-neutral result."""
    if not tool_name.startswith("sealed_review__") or not isinstance(result, dict):
        return result
    if (
        result.get("type") != "MCP"
        or result.get("server_name") != "sealed_review"
        or result.get("tool_name") != tool_name.removeprefix("sealed_review__")
    ):
        return result
    output = result.get("output")
    if not isinstance(output, dict) or set(output) != {"OkayOutput"}:
        return result
    serialized = output.get("OkayOutput")
    if not isinstance(serialized, str):
        return result
    try:
        decoded = json_depth.loads(serialized, max_depth=_JSON_MAX_DEPTH)
    except (json.JSONDecodeError, RecursionError):
        return result
    return decoded if isinstance(decoded, dict) else result


def _validate_sealed_review_mcp_config(raw: object, *, adapter_label: str) -> str | None:
    """Validate the exact parent-owned MCP config before enabling any tool."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP config must be an absolute path")
    config_path = Path(raw)
    try:
        config_stat = config_path.lstat()
        payload = config_path.read_bytes()
    except OSError as exc:
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP config is unreadable: {exc}") from exc
    if (
        not stat.S_ISREG(config_stat.st_mode)
        or config_stat.st_uid != os.getuid()
        or config_stat.st_mode & 0o077
        or len(payload) > 16 * 1024
    ):
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP config ownership/mode/size is unsafe")
    try:
        config = json_depth.loads(payload, max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP config is malformed") from exc
    if not isinstance(config, dict) or set(config) != {"mcpServers"}:
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP config has unsupported keys")
    servers = config.get("mcpServers")
    if not isinstance(servers, list) or len(servers) != 1 or not isinstance(servers[0], dict):
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP config must define exactly one server")
    server = servers[0]
    if set(server) != {"name", "command", "args", "env"} or server.get("name") != "sealed_review":
        raise AcpxShadowRefusalError(f"{adapter_label}: only the sealed_review server is permitted")
    try:
        expected_python = str(project_interpreter())
    except FileNotFoundError:
        expected_python = ""
    args = server.get("args")
    if server.get("command") != expected_python or server.get("env") != []:
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP runtime is not parent-pinned")
    claude_change_profile = adapter_label == "AcpxClaudeShadowAdapter"
    expected_arg_count = 5 if claude_change_profile else 4
    if (
        not isinstance(args, list)
        or len(args) != expected_arg_count
        or args[:2] != ["-I", "-S"]
        or (claude_change_profile and args[4] != "change-evidence-only")
    ):
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP arguments are invalid")
    helper = Path(args[2]) if isinstance(args[2], str) else Path()
    snapshot = Path(args[3]) if isinstance(args[3], str) else Path()
    try:
        helper_stat = helper.lstat()
        snapshot_stat = snapshot.lstat()
        config_parent_stat = config_path.parent.lstat()
        helper_parent_stat = helper.parent.lstat()
        from lu_machinery.review.isolation import _SEALED_READ_MCP_SOURCE, _has_review_temp_root_marker

        expected_helper = hashlib.sha256(_SEALED_READ_MCP_SOURCE.encode("utf-8")).hexdigest()
        observed_helper = hashlib.sha256(helper.read_bytes()).hexdigest()
    except (ImportError, OSError) as exc:
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP roots are invalid") from exc
    if (
        not helper.is_absolute()
        or not snapshot.is_absolute()
        or not stat.S_ISREG(helper_stat.st_mode)
        or not stat.S_ISDIR(snapshot_stat.st_mode)
        or not stat.S_ISDIR(config_parent_stat.st_mode)
        or not stat.S_ISDIR(helper_parent_stat.st_mode)
        or helper_stat.st_uid != os.getuid()
        or snapshot_stat.st_uid != os.getuid()
        or config_parent_stat.st_uid != os.getuid()
        or helper_parent_stat.st_uid != os.getuid()
        or helper_stat.st_mode & 0o022
        or snapshot_stat.st_mode & 0o022
        or config_parent_stat.st_mode & 0o022
        or helper_parent_stat.st_mode & 0o022
        or observed_helper != expected_helper
        or not config_path.parent.name.startswith("lu-review-write-")
        or not helper.parent.name.startswith("lu-review-exec-")
        or not snapshot.name.startswith("lu-review-view-")
        or not _has_review_temp_root_marker(config_path.parent)
        or not _has_review_temp_root_marker(helper.parent)
        or not _has_review_temp_root_marker(snapshot)
    ):
        raise AcpxShadowRefusalError(f"{adapter_label}: sealed review MCP helper/snapshot failed validation")
    return str(config_path)


def _claude_sealed_review_max_turns(config_path: str) -> int:
    """Derive Claude's exact sealed-read turn budget from parent-owned bytes.

    Claude Agent SDK defers MCP discovery behind one ToolSearch round-trip and
    externalizes large single tool results to a provider-private file.  The
    sealed protocol therefore streams one serialized-result-bounded UTF-8
    chunk per model round-trip; one final round-trip remains for the canonical
    verdict. Refuse scopes above the reviewed 96-chunk ceiling instead of
    granting an unbounded agent loop. Four additional turns cover bounded
    smaller-chunk recovery without enabling retries at the prompt layer.
    """
    try:
        config = json_depth.loads(Path(config_path).read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
        server = config["mcpServers"][0]
        server_args = server["args"]
        change_evidence_only = len(server_args) == 5 and server_args[4] == "change-evidence-only"
        snapshot = Path(server_args[3]).resolve(strict=True)
        manifest = json_depth.loads((snapshot / ".review-bundle" / "manifest.json").read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
        changed_paths = manifest["changed_paths"]
    except (IndexError, KeyError, OSError, TypeError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AcpxShadowRefusalError(
            "AcpxClaudeShadowAdapter: sealed review evidence manifest is invalid",
            failure_code="acp_review_evidence_invalid",
        ) from exc
    if not isinstance(changed_paths, list) or not all(isinstance(item, str) for item in changed_paths):
        raise AcpxShadowRefusalError(
            "AcpxClaudeShadowAdapter: sealed review changed paths are invalid",
            failure_code="acp_review_evidence_invalid",
        )

    required = [".review-bundle/manifest.json", ".review-bundle/patch.diff"]
    seen = set(required)
    for raw in changed_paths:
        parsed = PurePosixPath(raw)
        if not raw or "\\" in raw or parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
            raise AcpxShadowRefusalError(
                "AcpxClaudeShadowAdapter: sealed review changed path is unsafe",
                failure_code="acp_review_evidence_invalid",
            )
        candidate = snapshot.joinpath(*parsed.parts)
        try:
            candidate.resolve(strict=False).relative_to(snapshot)
        except (OSError, ValueError) as exc:
            raise AcpxShadowRefusalError(
                "AcpxClaudeShadowAdapter: sealed review changed path escapes the snapshot",
                failure_code="acp_review_evidence_invalid",
            ) from exc
        if change_evidence_only:
            continue
        if candidate.is_symlink() or not candidate.exists():
            continue
        if not candidate.is_file() or raw in seen:
            raise AcpxShadowRefusalError(
                "AcpxClaudeShadowAdapter: sealed review changed path is invalid",
                failure_code="acp_review_evidence_invalid",
            )
        seen.add(raw)
        required.append(raw)

    chunk_count = 0
    try:
        for index, raw in enumerate(required):
            target = snapshot.joinpath(*PurePosixPath(raw).parts)
            metadata = target.lstat()
            if not stat.S_ISREG(metadata.st_mode) or target.is_symlink():
                raise OSError("required evidence is not a regular file")
            chunk_count += _claude_inline_chunk_count(
                raw,
                target.read_bytes(),
                index=index,
                required_path_count=len(required),
            )
    except OSError as exc:
        raise AcpxShadowRefusalError(
            "AcpxClaudeShadowAdapter: sealed review evidence is unreadable",
            failure_code="acp_review_evidence_invalid",
        ) from exc
    if chunk_count > _CLAUDE_ACP_MAX_SEALED_READ_CHUNKS:
        raise AcpxShadowRefusalError(
            "AcpxClaudeShadowAdapter: sealed review evidence exceeds the bounded Claude ACP chunk budget",
            failure_code="acp_review_evidence_too_large",
        )
    return chunk_count + _CLAUDE_ACP_SEALED_REVIEW_TURN_OVERHEAD


def _claude_inline_chunk_count(
    raw_path: str,
    data: bytes,
    *,
    index: int,
    required_path_count: int,
) -> int:
    """Mirror the sealed helper's serialized-result-bounded chunking."""
    file_sha256 = hashlib.sha256(data).hexdigest()
    offset = 0
    count = 0
    while offset < len(data) or (not data and count == 0):
        max_bytes = _CLAUDE_ACP_SEALED_READ_CHUNK_BYTES
        while True:
            end = min(len(data), offset + max_bytes)
            while end > offset:
                try:
                    content = data[offset:end].decode("utf-8", errors="strict")
                    break
                except UnicodeDecodeError as exc:
                    if exc.reason != "unexpected end of data":
                        raise AcpxShadowRefusalError(
                            "AcpxClaudeShadowAdapter: sealed review evidence is not UTF-8",
                            failure_code="acp_review_evidence_invalid",
                        ) from exc
                    end -= 1
            else:
                content = ""
            chunk = {
                "path": raw_path,
                "offset": offset,
                "total_bytes": len(data),
                "chunk_bytes": end - offset,
                "next_offset": end,
                "eof": end == len(data),
                "sha256": file_sha256,
                "chunk_sha256": hashlib.sha256(data[offset:end]).hexdigest(),
                "content": content,
            }
            payload = {
                "index": index,
                "offset": offset,
                "next_index": index + 1 if end == len(data) else index,
                "next_offset": 0 if end == len(data) else end,
                "required_path_count": required_path_count,
                "eof": end == len(data) and index + 1 == required_path_count,
                "chunks": [chunk],
            }
            inner = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            outer = json.dumps(
                {"content": [{"type": "text", "text": inner}], "isError": False},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if len(outer) <= _CLAUDE_ACP_INLINE_RESULT_CHARS:
                break
            max_bytes //= 2
            if max_bytes < _CLAUDE_ACP_FALLBACK_READ_CHUNK_BYTES:
                raise AcpxShadowRefusalError(
                    "AcpxClaudeShadowAdapter: sealed review chunk cannot fit the bounded inline result",
                    failure_code="acp_review_evidence_too_large",
                )
        count += 1
        if end == len(data):
            break
        if end <= offset:
            raise AcpxShadowRefusalError(
                "AcpxClaudeShadowAdapter: sealed review chunk cursor stalled",
                failure_code="acp_review_evidence_invalid",
            )
        offset = end
    return count


# The adapter registry is the only source of ACP provider/model selection.
# These values describe routes that are already implemented above; they do
# not advertise an ACP route for a provider merely because it appears in the
# broader fleet catalog.  A caller may request only the exact pinned model or
# effort for a participant that has one.  Unpinned ACP built-ins intentionally
# retain their adapter-owned defaults and reject model/effort overrides.
ACPX_PARTICIPANT_CATALOG_TRANSPORTS: dict[str, str] = {
    "codex": "native_codex",
    "grok": "native_grok",
    "claude": "native_claude",
    "cursor": "cursor",
    "pool": "opencode",
    "agy": "agy",
    "glm": "opencode",
    "gemma": "opencode",
    "deepseek": "opencode",
}
# Seats whose provider cannot be started without tools, and why. Text-only talk
# with them is refused before the prompt is sent, and health never offers them (#3410).
ACPX_TEXT_ONLY_REFUSALS: dict[str, str] = {
    "codex": "the bridge cannot disable provider tools",
    "agy": "the AGY CLI runs its web search even when its settings deny every tool",
    "cursor": "no way to start the Cursor CLI without its tools is proven",
    "pool": "no way to start the Pool CLI without its tools is proven",
}


def _participants() -> dict[str, dict[str, str | None]]:
    # Admission and serialization require plain dictionary rows. The runner
    # advertises a model only for participants that reject all other pins.
    agents = _settings()["acpx"]
    routes = {}
    for agent in ACPX_PARTICIPANT_CATALOG_TRANSPORTS:
        seat = f"acpx-{agent}-shadow"
        row = agents[seat]
        model = None
        if agent == "grok":
            model = row["adapter_default_model"]
        elif agent in {"agy", "glm", "gemma", "deepseek"}:
            model = row["default_model"]
        routes[agent] = {"seat": seat, "agent": agent, "model": model}
    return routes


# Keep the existing mutable registry interface. ChainMap writes only to the
# first dictionary, so the lower mapping can be a read-only live view.
ACPX_SUPPORTED_PARTICIPANTS: ChainMap[str, dict[str, str | None]] = ChainMap(
    {}, LiveMapping(_participants),  # type: ignore[arg-type]
)


def _participant_efforts() -> dict[str, str]:
    agents = _settings()["acpx"]
    return {
        name: agents[f"acpx-{name}-shadow"]["fixed_effort"]
        for name in ("claude", "grok", "agy", "glm", "deepseek")
    }


ACPX_PARTICIPANT_EFFORTS = LiveMapping(_participant_efforts)

# Raw ACPX JSON-RPC traffic has a separate, larger bound in runner.py because
# provider protocol envelopes can be much larger than their final answer.
# Never let that envelope allowance become an answer/body allowance: this cap
# is applied after strict NDJSON parsing and before a Result can reach the
# fleet-authority receipt.
ACPX_PARSED_RESPONSE_LIMIT_BYTES = 512 * 1024
ACPX_TOOL_CALL_LIMIT = 2048


# Leaked provider tool syntax is not an answer. Match complete outer blocks,
# rather than searching for tokens that legitimate prose may quote. XML-like
# formats cover DeepSeek DSML, Claude antml, and GLM; special-token
# formats cover retired Kimi tokens, Gemma tokens, and DeepSeek's earlier
# tool-call encoding.
_TOOL_CALL_MARKUP = re.compile(
    r"<(?P<xml_tag>｜DSML｜(?:function_calls|tool_calls|invoke)"
    r"|antml:(?:function_calls|invoke)|function_calls|tool_calls|tool_call)"
    r"(?:\s[^>]*)?>.*?</(?P=xml_tag)\s*>"
    r"|<\|tool_calls_section_begin\|>.*?<\|tool_calls_section_end\|>"
    r"|<\|tool_call_begin\|>.*?<\|tool_call_end\|>"
    r"|<start_function_call>.*?<end_function_call>"
    r"|<\|tool_call>.*?<tool_call\|>(?:<\|tool_response>)?"
    r"|<｜tool▁calls▁begin｜>.*?<｜tool▁calls▁end｜>"
    r"|<｜tool▁call▁begin｜>.*?<｜tool▁call▁end｜>",
    re.DOTALL,
)
_MARKUP_FENCE = re.compile(r"(?P<fence>`{3,}|~{3,})[^\n]*\n(?P<body>.*?)\n(?P=fence)", re.DOTALL)


def _is_tool_call_only_reply(response: str) -> bool:
    """Recognize only a whole reply made of known tool-call blocks."""
    remaining = response.strip()
    fenced = _MARKUP_FENCE.fullmatch(remaining)
    if fenced is not None:
        remaining = fenced["body"].strip()
    if not remaining:
        return False
    position = 0
    while position < len(remaining):
        block = _TOOL_CALL_MARKUP.match(remaining, position)
        if block is None:
            return False
        position = block.end()
        while position < len(remaining) and remaining[position].isspace():
            position += 1
    return True


@dataclass(frozen=True)
class AcpxTransportProvenance:
    """Runner-sealed provenance for one ACP inter-agent invocation.

    It is intentionally held in a process-local context rather than caller
    supplied ``tool_config``.  The latter is adapter input and therefore must
    never be able to forge the Source/Agent/Via fields attached to the plan,
    result, or usage record.
    """

    source: str
    agent: str
    target_agent: str
    via: str = "acp"

    def metadata(self) -> dict[str, str]:
        return {"source": self.source, "agent": self.agent, "via": self.via}


# Active ACPX is deliberately not a generally selectable adapter mode.  The
# bounded discussion controller and the normal runner-owned communication
# boundary enter distinct process-local scopes immediately around a direct-only
# invocation; all ordinary runner routing continues to receive the refusal.
_ACTIVE_DISCUSSION_SCOPE: ContextVar[bool] = ContextVar("acpx_active_discussion", default=False)
_ACTIVE_COMMUNICATION_PROVENANCE: ContextVar[AcpxTransportProvenance | None] = ContextVar(
    "acpx_active_communication_provenance",
    default=None,
)


@contextmanager
def active_discussion_scope():
    """Permit exactly one controller-owned active ACPX call in this context."""
    token = _ACTIVE_DISCUSSION_SCOPE.set(True)
    try:
        yield
    finally:
        _ACTIVE_DISCUSSION_SCOPE.reset(token)


@contextmanager
def active_communication_scope(*, source: str, agent: str, target_agent: str):
    """Authorize one runner-owned normal ACP communication invocation.

    This scope does not grant filesystem, terminal, session, queue, or
    execution lifecycle access.  It only proves that the runner selected a
    fixed ACP participant and seals its provenance for the adapter plan.
    """
    validated_source = _require_local_metadata_field(
        "source",
        source,
        adapter_label="AcpxTransport",
        pattern=_SOURCE_METADATA_FIELD_RE,
    )
    if validated_source == "unknown":
        raise AcpxShadowRefusalError("AcpxTransport: Source must resolve to a trusted non-unknown initiator")
    validated_agent = _require_local_metadata_field("agent", agent, adapter_label="AcpxTransport")
    validated_target_agent = _require_local_metadata_field("target_agent", target_agent, adapter_label="AcpxTransport")
    token = _ACTIVE_COMMUNICATION_PROVENANCE.set(
        AcpxTransportProvenance(
            source=validated_source,
            agent=validated_agent,
            target_agent=validated_target_agent,
        )
    )
    try:
        yield
    finally:
        _ACTIVE_COMMUNICATION_PROVENANCE.reset(token)


def current_communication_provenance() -> AcpxTransportProvenance | None:
    """Return runner-sealed ACP provenance, never a caller-provided value."""
    return _ACTIVE_COMMUNICATION_PROVENANCE.get()


# Bounds for task_id/correlation_id/idempotency_key: opaque local identifiers
# used only for this adapter's own InvocationPlan.metadata (telemetry/dedup
# bookkeeping upstream of this seat). Never sent as ACP protocol flags, argv,
# or stdin, and never published to fleet-comms/dispatch authority/review
# evidence. Restricted to a safe identifier charset and a bounded length so
# a caller cannot smuggle newlines or oversized payloads into process
# metadata via these fields.
_METADATA_FIELD_MAX_LEN = 200
_METADATA_FIELD_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_SOURCE_METADATA_FIELD_RE = re.compile(r"^[A-Za-z0-9._:-]+(?:/[A-Za-z0-9._:-]+)*$")

# Real ACP `StopReason` values (agentclientprotocol/sdk schema.json
# `$defs.StopReason`). "cancelled" is recognized but handled as its own
# failure path.
_STOP_REASONS = frozenset({"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"})
_STOP_REASON_CANCELLED = "cancelled"
_MISSING_STOP_REASON = object()
# acpx EXIT_CODES.PERMISSION_DENIED: deny-all refused a tool/permission
# request. The prompt can still complete with a valid stopReason.
ACPX_EXIT_PERMISSION_DENIED = 5

# Typed rate-limit fields on the ACP JSON-RPC error payload (#8865).
# Message text is never consulted. acpx itself has no rate-limit output
# code; it only adds a free-text hint, which this parser ignores.
#
# Mapped, from the provider's own error object (merged into ``error.data``
# by acpx ``buildErrorObject``):
# - claude: ``data.errorKind == "rate_limit"``
#   (@agentclientprotocol/claude-agent-acp ``errorKindData``;
#   SDKAssistantMessageError includes ``rate_limit``)
# - codex: ``data.codexErrorInfo`` is ``usageLimitExceeded`` or
#   ``rateLimitExceeded``, or a structured value whose first entry has
#   numeric ``httpStatusCode == 429``
#   (@agentclientprotocol/codex-acp 2.12.1 ``createTurnErrorData`` /
#   ``getHttpStatusCode``; acpx does not advertise JetBrains AIR session
#   failures, so the legacy error-object path is the one that arrives)
# - any agent: ``code == -32003``, "Quota exceeded" in the unstable ACP schema.
#   codex-acp 2.15.0 sends it for usage and spend limits, without
#   ``codexErrorInfo`` and sometimes without its own data; claude-agent-acp
#   0.117.1 keeps ``errorKind`` beside it
#
# Unmapped — the ACP error payload acpx forwards has no typed rate-limit
# field, so these stay generic transport failures (owner: claude-infra):
# - retired kimi, kimicc: historical only. ``provider.rate_limit`` stayed
#   inside the turn and the prompt resolved ``stopReason: end_turn``; only
#   auth became an error. No live seat.
# - cursor: connect enums (RATE_LIMITED and siblings) are not copied into
#   JSON-RPC ``error.data``; the SDK wraps the message as ``details`` text
# - agy: the text-only agent rejects with an ``Error`` string, no typed data
# - glm, gemma, deepseek (opencode acp): ``error.data.errorName`` is the
#   message-error name; a 429 is ``APIError`` and ``statusCode`` is not
#   forwarded, so the name is not rate-limit-specific
# - grok: internal kinds such as ``rate_limited`` are not a proven field
#   on the JSON-RPC error object
# - pool: no installed agent schema exposes a typed field
_ACP_QUOTA_EXCEEDED_CODE = -32003
_CLAUDE_RATE_LIMIT_ERROR_KIND = "rate_limit"
_CODEX_RATE_LIMIT_ERROR_INFO = frozenset({"usageLimitExceeded", "rateLimitExceeded"})


def _codex_structured_http_status(info: Mapping[str, Any]) -> int | None:
    """Return the HTTP status codex-acp reads from a structured ``codexErrorInfo``.

    ``getHttpStatusCode`` inspects only the first object value's numeric
    ``httpStatusCode``. A boolean is not a status.
    """
    if not info:
        return None
    details = next(iter(info.values()))
    if not isinstance(details, dict):
        return None
    status = details.get("httpStatusCode")
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    return status


def _acp_error_is_rate_limited(error: Mapping[str, Any]) -> bool:
    """True when ``error`` carries ACP's quota code or a mapped provider's typed rate-limit field."""
    if error.get("code") == _ACP_QUOTA_EXCEEDED_CODE:
        return True
    data = error.get("data")
    if not isinstance(data, dict):
        return False
    if data.get("errorKind") == _CLAUDE_RATE_LIMIT_ERROR_KIND:
        return True
    info = data.get("codexErrorInfo")
    if isinstance(info, str):
        return info in _CODEX_RATE_LIMIT_ERROR_INFO
    if isinstance(info, dict):
        return _codex_structured_http_status(info) == 429
    return False


def _acp_metadata_is_provider_failure(payload: Mapping[str, Any]) -> bool:
    """Recognize provider-owned failure metadata, never assistant text.

    codex-acp's legacy interface renders provider errors as ordinary text but
    also reports a systemError thread status. Its typed interface uses the
    JetBrains Air sessionFailure extension. Neither signal can be inferred
    from a model quoting error JSON in an answer (#9273).
    """
    meta = payload.get("_meta")
    if not isinstance(meta, dict):
        return False
    codex = meta.get("codex")
    if isinstance(codex, dict):
        status = codex.get("threadStatus")
        if isinstance(status, dict) and status.get("type") == "systemError":
            return True
        error = codex.get("error")
        if isinstance(error, dict) and error.get("willRetry") is False:
            return True
    jetbrains = meta.get("jetbrains")
    air = jetbrains.get("air") if isinstance(jetbrains, dict) else None
    failure = air.get("sessionFailure") if isinstance(air, dict) else None
    return isinstance(failure, dict) and failure.get("severity") == "error"


def _require_codex_cli() -> tuple[str, str]:
    """Resolve the installed Codex CLI, avoiding codex-acp's bundled copy."""
    binary = resolve_agent_binary("codex")
    if not binary:
        raise AcpxShadowRefusalError("AcpxAdapter: installed codex CLI unavailable; install the current Codex CLI")
    try:
        # A resolved CLI path and a literal flag in an argv list; no shell runs.
        probe = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [binary, "--version"], capture_output=True, text=True, timeout=5, check=False, env=_acp_probe_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcpxShadowRefusalError("AcpxAdapter: installed codex CLI version probe failed") from exc
    match = re.fullmatch(r"codex-cli ([0-9]+\.[0-9]+\.[0-9]+(?:[-+][\w.-]+)?)", probe.stdout.strip())
    if probe.returncode != 0 or match is None:
        raise AcpxShadowRefusalError("AcpxAdapter: installed codex CLI returned an unrecognized version")
    return binary, match[1]


def _is_jsonrpc_id(value: object) -> bool:
    """JSON-RPC request ids are string | number; JSON ``true``/``false`` are not."""
    return value is not None and not isinstance(value, bool) and isinstance(value, (str, int, float))


def _jsonrpc_id_text(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def _duplicate_replay_reason(request_id: object, method: str | None) -> str:
    """Name the colliding request so the operator can see which receipt is stuck."""
    labelled = f"request id {_jsonrpc_id_text(request_id)}"
    if method:
        labelled = f"{labelled} ({method})"
    return f"duplicate terminal response replay detected for {labelled}"


_USAGE_TOTAL_FIELDS = ("total_tokens", "totalTokens")
_USAGE_INPUT_FIELDS = ("input_tokens", "inputTokens")
_USAGE_OUTPUT_FIELDS = ("output_tokens", "outputTokens")
_USAGE_CONTEXT_FIELDS = ("used", "size")


def _usage_total_from_update(update: dict[str, Any]) -> tuple[int | None, str | None]:
    """Return a usage total, or an error for an invalid exposed token field.

    ACPX exposes usage either under ``update._meta.usage`` or directly on
    the ``usage_update`` body. An explicit total is authoritative; when it
    is absent, both input and output token counts are required to calculate
    one. Standard ACP ``UsageUpdate`` instead carries ``used`` (tokens
    currently in context) and ``size`` (the total context-window capacity);
    report ``used`` and never mistake ``size`` for consumed tokens. Updates
    without any usable token count are ignored by the caller, while a present
    but non-integer or negative recognized field fails closed.
    """
    meta = update.get("_meta")
    usage: object = update
    if isinstance(meta, dict) and "usage" in meta:
        usage = meta["usage"]

    if not isinstance(usage, dict):
        return None, "usage_update carried a non-object usage payload"

    fields = _USAGE_TOTAL_FIELDS + _USAGE_INPUT_FIELDS + _USAGE_OUTPUT_FIELDS + _USAGE_CONTEXT_FIELDS
    for field in fields:
        if field not in usage:
            continue
        value = usage[field]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None, f"usage_update carried invalid {field}={value!r}"

    for field in _USAGE_TOTAL_FIELDS:
        if field in usage:
            return usage[field], None

    input_tokens = next((usage[field] for field in _USAGE_INPUT_FIELDS if field in usage), None)
    output_tokens = next((usage[field] for field in _USAGE_OUTPUT_FIELDS if field in usage), None)
    if input_tokens is not None and output_tokens is not None:
        return input_tokens + output_tokens, None

    has_used = "used" in usage
    has_size = "size" in usage
    if has_used or has_size:
        if not (has_used and has_size):
            return None, "usage_update must carry both used and size for standard ACP usage"
        return usage["used"], None

    return None, None


class AcpxShadowRefusalError(ValueError):
    """Raised when an ACPX shadow invocation is refused before spawn.

    Subclasses ValueError so it satisfies the AgentAdapter protocol's
    documented ``build_invocation`` contract (callers that only catch
    ValueError still work), while giving tests a precise type to assert on.
    """

    def __init__(self, message: str, *, failure_code: str = "adapter_refused") -> None:
        super().__init__(message)
        self.failure_code = failure_code


def _node_contract() -> Path:
    """Read only the running release's contract, never a product checkout."""
    if _NODE_CONTRACT is not None:
        return _NODE_CONTRACT
    source = Path(__file__).parents[3]
    if (source / ".git").exists() and (source / "pyproject.toml").is_file():
        return source
    return Path(sys.prefix) / "share" / "lu-machinery" / "node-contract"


def node_prefix() -> Path:
    """One prefix per wheel version and exact lock; no runtime install fallback."""
    if _NODE_PREFIX is not None:
        return _NODE_PREFIX
    contract = _node_contract()
    lock_digest = hashlib.sha256((contract / "package-lock.json").read_bytes()).hexdigest()
    release = json_depth.loads((contract / "package.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)["version"]
    if (
        contract == Path(sys.prefix) / "share" / "lu-machinery" / "node-contract"
        and release != distribution_version("lu-machinery")
    ):
        raise AcpxShadowRefusalError("Node contract does not match the installed wheel version")
    return Path(sys.prefix) / "share" / "lu-machinery" / "node" / f"{release}-{lock_digest}"


def _check_node_artifact(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not correct_type or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise AcpxShadowRefusalError(f"Unsafe Node dependency artifact: {path}", failure_code="acp_adapter_incompatible")


def _node_file_signature(path: Path) -> tuple[int, ...]:
    info = path.stat(follow_symlinks=False)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode, info.st_uid)


@lru_cache(maxsize=16384)
def _node_file_digest(path: Path, signature: tuple[int, ...]) -> bytes:
    # ctime binds cache reuse to unchanged bytes/metadata, even if mtime is restored.
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").digest()
    if _node_file_signature(path) != signature:
        raise AcpxShadowRefusalError(f"Node dependency changed during admission: {path}")
    return digest


@lru_cache(maxsize=512)
def _node_archive_hashes(archive_path: Path, integrity: str, signature: tuple[int, ...]) -> dict[str, bytes]:
    """Authenticate expected file hashes from the lock's retained archive."""
    algorithm, encoded = integrity.split("-", 1)
    if algorithm != "sha512":
        raise AcpxShadowRefusalError("Node lock requires sha512 integrity")
    with archive_path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha512").digest() != base64.b64decode(encoded, validate=True):
            raise AcpxShadowRefusalError("Node dependency archive integrity mismatch", failure_code="acp_adapter_incompatible")
    expected = {}
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive:
            relative = PurePosixPath(member.name)
            if not relative.parts or relative.parts[0] != "package" or ".." in relative.parts or relative.is_absolute():
                raise AcpxShadowRefusalError("Unsafe dependency archive path")
            if member.isdir():
                continue
            if not member.isfile():
                raise AcpxShadowRefusalError("Unsupported dependency archive entry")
            content = archive.extractfile(member)
            assert content is not None
            digest = hashlib.sha256()
            while chunk := content.read(1024 * 1024):
                digest.update(chunk)
            expected[PurePosixPath(*relative.parts[1:]).as_posix()] = digest.digest()
    if _node_file_signature(archive_path) != signature:
        raise AcpxShadowRefusalError("Node dependency archive changed during admission")
    return expected


def _check_node_prefix_contract(prefix: Path) -> None:
    _check_node_artifact(prefix, directory=True)
    for name in ("package.json", "package-lock.json", ".nvmrc"):
        path = prefix / name
        _check_node_artifact(path)
        if path.read_bytes() != (_node_contract() / name).read_bytes():
            raise AcpxShadowRefusalError(f"Node dependency contract mismatch: {name}")


def _node_host_target() -> tuple[str, str]:
    # npm filters: https://docs.npmjs.com/cli/v10/configuring-npm/package-json#os
    # Names: https://nodejs.org/docs/latest-v22.x/api/process.html#processarch
    # and https://nodejs.org/docs/latest-v22.x/api/process.html#processplatform
    systems = {
        "Linux": "linux", "Darwin": "darwin", "Windows": "win32", "AIX": "aix",
        "FreeBSD": "freebsd", "OpenBSD": "openbsd", "SunOS": "sunos", "Android": "android",
    }
    architectures = {
        "x86_64": "x64", "amd64": "x64", "x64": "x64",
        "i386": "ia32", "i486": "ia32", "i586": "ia32", "i686": "ia32", "x86": "ia32",
        "aarch64": "arm64", "arm64": "arm64",
        "arm": "arm", "armv6l": "arm", "armv7l": "arm", "armv8l": "arm",
        "ppc": "ppc", "ppc64": "ppc64", "ppc64le": "ppc64",
        "s390": "s390", "s390x": "s390x", "riscv64": "riscv64",
        "loongarch64": "loong64", "loong64": "loong64", "mips": "mips", "mipsel": "mipsel",
    }
    try:
        return systems[platform.system()], architectures[platform.machine().lower()]
    except KeyError as exc:
        raise AcpxShadowRefusalError(
            "Unknown Node dependency host platform or architecture", failure_code="acp_adapter_incompatible",
        ) from exc


def _node_target_allows(constraints: Any, target: str) -> bool:
    """npm-install-checks checkList: explicit negatives win; positives must match."""
    if constraints is None:
        return True
    entries = [constraints] if isinstance(constraints, str) else constraints
    if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
        raise AcpxShadowRefusalError("Invalid Node dependency platform constraint")
    if entries == ["any"]:
        return True
    if "!" + target in entries:
        return False
    positives = [entry for entry in entries if not entry.startswith("!")]
    return not positives or target in positives


def _node_runtime_libc() -> str:
    """Read the libc loaded by the selected Node, independent of Python's libc."""
    node = _resolve_host_node_binary(adapter_label="Node dependency admission")
    # Read the same report fields npm-install-checks uses when ldd is unavailable.
    # ldd can describe the host or shell rather than this Node executable.
    script = r"""
        process.report.excludeEnv = true;
        process.report.excludeNetwork = true;
        const { header, sharedObjects } = process.report.getReport();
        if (header.glibcVersionRuntime) {
            process.stdout.write("glibc");
        } else if (sharedObjects.some(path => /(?:^|\/)(?:ld-musl-|libc\.musl-)[^/]+\.so\.1$/.test(path))) {
            process.stdout.write("musl");
        }
    """
    try:
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [str(node), "--eval", script],
            capture_output=True,
            timeout=5,
            check=False,
            env=_acp_probe_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcpxShadowRefusalError(
            "Could not probe the selected Node runtime's libc", failure_code="acp_adapter_incompatible",
        ) from exc
    if result.returncode == 0 and result.stdout in {b"glibc", b"musl"}:
        return result.stdout.decode("ascii")
    raise AcpxShadowRefusalError("Unknown Node runtime libc", failure_code="acp_adapter_incompatible")


def _node_package_applies(
    package: Mapping[str, Any], host_os: str, host_cpu: str, host_libc: str | None,
) -> bool:
    if not _node_target_allows(package.get("os"), host_os) or not _node_target_allows(package.get("cpu"), host_cpu):
        return False
    if package.get("libc") is not None:
        if host_libc is None:
            raise AcpxShadowRefusalError("Unknown Node runtime libc", failure_code="acp_adapter_incompatible")
        return _node_target_allows(package["libc"], host_libc)
    return True


# The only peer the lock may leave without a provider (C-4952). b4a selects
# react-native-b4a solely under the user "react-native" export condition, and
# every release of that package requires react and react-native as peers. The
# exemption covers this exact lock entry; any change to it refuses admission
# until the exemption is reviewed again.
_NODE_PEER_EXEMPTIONS: dict[tuple[str, str], dict[str, Any]] = {
    ("node_modules/b4a", "react-native-b4a"): {
        "version": "1.9.0",
        "resolved": "https://registry.npmjs.org/b4a/-/b4a-1.9.0.tgz",
        "integrity": "sha512-dpfcF9fDNR6++cthXR67iyhgqWy9CBouAvIWhIntzBG6cvK/cnIPiZQjBwi/ZqjjBEDGfoNDtmB0kTjroOJ3pQ==",
        "license": "Apache-2.0",
        "peerDependencies": {"react-native-b4a": "*"},
        "peerDependenciesMeta": {"react-native-b4a": {"optional": True}},
    },
}


def _node_canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _node_lookup_locations(importer: str, name: str) -> Iterator[str]:
    """Lock locations Node searches for ``name`` from ``importer``, nearest first.

    Node's node_modules walk, confined to the prefix:
    https://nodejs.org/docs/latest-v22.x/api/modules.html#all-together
    """
    parts = importer.split("/")
    for end in range(len(parts), -1, -1):
        if end and parts[end - 1] == "node_modules":
            continue
        yield "/".join([*parts[:end], "node_modules", name])


def _check_node_peer_providers(
    prefix: Path, packages: Mapping[str, Any], host_os: str, host_cpu: str, host_libc: str | None,
) -> None:
    """Every peer a present package declares must resolve inside the prefix.

    A peer absent from the prefix makes Node continue into ancestor and global
    module directories, which admission does not authenticate. The nearest lock
    entry on the importer's own lookup path must exist and apply to this host;
    an entry elsewhere in the lock is not what Node loads. Declared peers come
    from both the lock entry and the package's authenticated manifest, so a lock
    edit cannot hide one.
    """
    for (location, _name), pinned in _NODE_PEER_EXEMPTIONS.items():
        # Type-sensitive whole-entry comparison: True and 1 differ.
        if location in packages and _node_canonical(packages[location]) != _node_canonical(pinned):
            raise AcpxShadowRefusalError(
                f"Node lock entry {location} differs from its reviewed peer exemption",
                failure_code="acp_adapter_incompatible",
            )
    for location, package in packages.items():
        if not location or not (prefix / location).exists():
            # Validation has already refused an absent package that applies to this host.
            continue
        manifest = json_depth.loads((prefix / location / "package.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
        declared: set[str] = set()
        for source in (package, manifest):
            for field in ("peerDependencies", "peerDependenciesMeta"):
                names = source.get(field) or {}
                if not isinstance(names, dict):
                    raise AcpxShadowRefusalError(f"Invalid Node peer declaration in {location}")
                declared.update(names)
        for name in sorted(declared):
            provider = next((path for path in _node_lookup_locations(location, name) if path in packages), None)
            if provider is not None and _node_package_applies(packages[provider], host_os, host_cpu, host_libc):
                continue
            if provider is None and (location, name) in _NODE_PEER_EXEMPTIONS:
                continue
            raise AcpxShadowRefusalError(
                f"Node lock leaves peer {name} of {location} without an applicable provider in the prefix",
                failure_code="acp_adapter_incompatible",
            )


def validate_node_dependencies() -> Path:
    """Verify all installed package bytes against retained, lock-authenticated tarballs.

    Only the host Node binary can run here, to report its libc. Extra files,
    symlinks in packages, foreign owners and writable files are refused before
    any installed dependency can run.
    """
    try:
        prefix = node_prefix()
        _check_node_prefix_contract(prefix)
        modules = prefix / "node_modules"
        _check_node_artifact(modules, directory=True)
        _check_node_artifact(prefix / "archives", directory=True)
        lock = json_depth.loads((prefix / "package-lock.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
        packages = lock["packages"]
        direct = json_depth.loads((prefix / "package.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)["dependencies"]
        host_os, host_cpu = _node_host_target()
        host_libc = None
        if host_os == "linux" and any(package.get("libc") is not None for package in packages.values()):
            host_libc = _node_runtime_libc()
        expected: set[Path] = set()
        for location, package in packages.items():
            if not location:
                continue
            root = prefix / location
            if not _node_package_applies(package, host_os, host_cpu, host_libc):
                if package.get("optional") and not root.exists():
                    continue
                raise AcpxShadowRefusalError(
                    f"Node dependency {location} does not match the runtime platform",
                    failure_code="acp_adapter_incompatible",
                )
            _check_node_artifact(root, directory=True)
            digest = base64.b64decode(package["integrity"].removeprefix("sha512-"), validate=True).hex()
            archive_path = prefix / "archives" / (digest + ".tgz")
            _check_node_artifact(archive_path)
            hashes = _node_archive_hashes(archive_path, package["integrity"], _node_file_signature(archive_path))
            for relative, expected_digest in hashes.items():
                target = root / relative
                _check_node_artifact(target)
                expected.add(target)
                if _node_file_digest(target, _node_file_signature(target)) != expected_digest:
                    raise AcpxShadowRefusalError(f"Node dependency integrity mismatch: {target}", failure_code="acp_adapter_incompatible")
            manifest = json_depth.loads((root / "package.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
            if manifest.get("version") != package["version"]:
                raise AcpxShadowRefusalError(f"Node dependency version mismatch: {location}")
        for name, required in direct.items():
            if json_depth.loads((modules / name / "package.json").read_bytes(), max_depth=_JSON_MAX_DEPTH).get("version") != required:
                raise AcpxShadowRefusalError(f"Incompatible Node dependency: {name}")
        _check_node_peer_providers(prefix, packages, host_os, host_cpu, host_libc)
        for path in modules.rglob("*"):
            if path.is_symlink():
                # npm creates only executable shims. Their targets must be verified files.
                if path.parent.name != ".bin" or path.resolve(strict=True) not in expected:
                    raise AcpxShadowRefusalError(f"Unsafe Node dependency link: {path}")
            elif path.is_dir():
                _check_node_artifact(path, directory=True)
            elif path not in expected and path != modules / ".package-lock.json":
                raise AcpxShadowRefusalError(f"Unexpected Node dependency artifact: {path}")
        return prefix
    except (OSError, ValueError, KeyError, RecursionError, tarfile.TarError) as exc:
        raise AcpxShadowRefusalError(
            f"Machinery Node dependency admission refused: {exc}; "
            "run the Node dependency install and seal commands in docs/release.md",
            failure_code=exc.failure_code if isinstance(exc, AcpxShadowRefusalError) else "acp_adapter_missing",
        ) from exc


def prepare_node_dependencies() -> Path | None:
    """Prepare a new release prefix, or validate/reuse an intact existing one.

    None means the existing prefix is complete: the release command must not
    run npm against it. A partial prefix refuses rather than being repaired.
    """
    prefix = node_prefix()
    if prefix.exists():
        validate_node_dependencies()
        return None
    prefix.parent.mkdir(parents=True, exist_ok=True)
    prefix.mkdir(mode=0o755)
    for name in ("package.json", "package-lock.json", ".nvmrc"):
        shutil.copyfile(_node_contract() / name, prefix / name)
    return prefix


def node_toolchain() -> tuple[Path, Path]:
    """The prefix-pinned host Node and its own contained npm CLI, for release install."""
    node = _resolve_host_node_binary(adapter_label="Node provisioning")
    try:
        npm = (node.parent / "npm").resolve(strict=True)
        if not npm.is_file() or not npm.is_relative_to(node.parent.parent):
            raise ValueError("npm does not belong to the selected Node installation")
    except (OSError, RuntimeError, ValueError) as exc:
        raise AcpxShadowRefusalError(
            "Install npm beside the selected Node binary, then run the Node dependency install step in docs/release.md"
        ) from exc
    return node, npm


def seal_node_dependencies(*, cache: Path) -> Path:
    """Retain lock-authenticated npm archives after the explicit shell install.

    This never runs npm or any other dependency. An existing seal is validated,
    never overwritten, including when it is incomplete or tampered. Files that another
    installed release already holds become hard links to it; stderr gets one line on it.
    """
    prefix = node_prefix()
    _check_node_prefix_contract(prefix)
    archives = prefix / "archives"
    if archives.exists():
        return validate_node_dependencies()
    cache = cache.resolve(strict=True)
    archives.mkdir(mode=0o755)
    lock = json_depth.loads((prefix / "package-lock.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
    for location, package in lock["packages"].items():
        if not location or not (prefix / location).exists():
            continue
        digest = base64.b64decode(package["integrity"].removeprefix("sha512-"), validate=True).hex()
        source = cache / "_cacache" / "content-v2" / "sha512" / digest[:2] / digest[2:4] / digest[4:]
        shutil.copyfile(source, archives / (digest + ".tgz"))
    validate_node_dependencies()
    print(_share_node_files(prefix), file=sys.stderr)
    return validate_node_dependencies()


def _share_node_files(prefix: Path) -> str:
    """Hard-link a validated prefix's files to identical ones of other installed releases.

    Only new names in ``prefix`` change; a file that cannot be shared keeps its own
    copy. link() moves the ctime of the shared inode, so an admission in another release
    that is reading that file at that moment refuses once.
    """
    prefix = prefix.resolve(strict=True)
    releases = prefix.parents[3].parent.parent  # <releases>/<kind>/<release>/share/lu-machinery/node/<prefix>
    siblings = []
    if releases.name == ".releases":  # dot names are staging and prune leftovers
        siblings = [path for path in sorted(releases.glob("[!.]*/[!.]*/share/lu-machinery/node/*")) if path != prefix]
    reason = "" if siblings else "no other installed release"
    donors: dict[str, list[tuple[Path, str]]] = {}
    for sibling in siblings:
        try:
            lock = json_depth.loads((sibling / "package-lock.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
            for location, package in lock["packages"].items():
                if location:
                    donors.setdefault(package["integrity"], []).append((sibling, location))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            reason = reason or f"unreadable release lock: {exc!r}"
    files: dict[Path, list[Path]] = {}
    lock = json_depth.loads((prefix / "package-lock.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
    for location, package in lock["packages"].items():
        if not location or not (prefix / location).exists():
            continue
        integrity = package["integrity"]
        name = base64.b64decode(integrity.removeprefix("sha512-"), validate=True).hex() + ".tgz"
        archive = prefix / "archives" / name
        same = donors.get(integrity, [])
        files[archive] = [sibling / "archives" / name for sibling, _ in same]
        for relative in _node_archive_hashes(archive, integrity, _node_file_signature(archive)):
            files[prefix / location / relative] = [sibling / place / relative for sibling, place in same]

    def identity(path: Path) -> tuple[int, ...]:
        _check_node_artifact(path)
        info = path.lstat()
        return (info.st_size, info.st_mode, info.st_uid, info.st_gid)

    linked = saved = 0
    temporary = prefix / ".sharing"  # outside node_modules; replaces the final name in one step
    for target, sources in files.items():
        for source in sources:
            try:
                own = identity(target)
                if source.resolve(strict=True) != source or not source.is_relative_to(releases):
                    raise ValueError(f"not a plain file of a release: {source}")
                if identity(source) != own:
                    raise ValueError(f"size, mode or owner differs: {source}")
                os.link(source, temporary, follow_symlinks=False)
                # Decide on the inode that is now ours by name, not on the source path.
                if identity(temporary) != own or _node_file_digest(
                    temporary, _node_file_signature(temporary)
                ) != _node_file_digest(target, _node_file_signature(target)):
                    raise ValueError(f"content differs: {source}")
                os.replace(temporary, target)
            except (OSError, ValueError) as exc:
                reason = reason or str(exc)
            else:
                linked += 1
                saved += own[0]
                break
            finally:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)
    return (
        f"Node files shared with other releases: {linked} linked, {saved} bytes saved, "
        f"{len(files) - linked} own copies{f' ({reason})' if reason else ''}"
    )


def _required_node_major(*, adapter_label: str = "ACPX") -> int:
    """Read the release prefix's Node pin, requiring equality to the shipped contract."""
    try:
        contract = _node_contract() / ".nvmrc"
        pin = node_prefix() / ".nvmrc"
        _check_node_artifact(pin)
        data = pin.read_bytes()
        if data != contract.read_bytes():
            raise ValueError("prefix Node pin differs from the release contract")
        raw = data.decode("ascii").strip()
        if not raw.isdigit():
            raise ValueError("expected an integer Node major")
        return int(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: cannot read machinery Node major: {exc}; "
            "run the Node dependency install and seal commands in docs/release.md"
        ) from exc


def _versioned_node_keg_dirs(required_major: int) -> tuple[Path, ...]:
    """Homebrew keg-only ``node@<major>`` bins (not linked into ``*/bin``)."""
    return (
        Path(f"/opt/homebrew/opt/node@{required_major}/bin"),
        Path(f"/usr/local/opt/node@{required_major}/bin"),
    )


def _probe_node_semver(candidate: Path) -> tuple[int, int, int] | None:
    """Run ``<candidate> --version`` once; return semver if it is Node-shaped."""
    try:
        # A resolved Node candidate and a literal flag in an argv list; no shell runs.
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [str(candidate), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=_acp_probe_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    observed = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    if not observed:
        return None
    first = observed.splitlines()[0].strip()
    match = _NODE_VERSION_LINE_RE.fullmatch(first)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _resolve_host_node_binary(*, adapter_label: str = "ACPX") -> Path:
    """Resolve an absolute highest matching-major ``node`` for ACPX shebang scripts.

    Collect every ``node`` on PATH (each PATH directory, in order — not only
    the first ``shutil.which`` hit), then Homebrew keg-only ``node@<major>``
    (from ``.nvmrc``), then the fixed host install locations. A candidate
    counts only when ``node --version`` reports a Node semver whose major
    equals the ``.nvmrc`` major. Among those, return the highest semver;
    equal versions keep the earlier candidate so ordering stays deterministic.

    Highest matching-major is required because Node 22.14 lacks
    ``zlib.createZstdDecompress``, which the retired Kimi ACP CLI imported (#8287).
    Never invent a Node runtime or consult an unreviewed global acpx install
    as a substitute.
    """
    required_major = _required_node_major(adapter_label=adapter_label)
    candidates: list[Path] = []
    for part in os.environ.get("PATH", "").split(os.pathsep):
        if not part:
            # Unlike shutil.which, empty PATH parts are not the cwd — never exec untrusted ./node.
            continue
        candidates.append(Path(part) / "node")
    for root in (*_versioned_node_keg_dirs(required_major), *_NODE_HOST_BIN_DIRS):
        candidates.append(root / "node")
    seen: set[str] = set()
    best: Path | None = None
    best_version: tuple[int, int, int] | None = None
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            # Python 3.12 raises RuntimeError on symlink loops; 3.13+ uses OSError(ELOOP).
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        if not (resolved.is_file() and os.access(resolved, os.X_OK)):
            continue
        version = _probe_node_semver(resolved)
        if version is None:
            continue
        if version[0] != required_major:
            continue
        if best_version is None or version > best_version:
            best = resolved
            best_version = version
    if best is None:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: no Node {required_major}.x binary found on PATH or "
            f"fixed host install locations (Homebrew node@{required_major} keg, "
            "/opt/homebrew/bin, /usr/local/bin); each candidate "
            "must report a Node semver via --version matching .nvmrc "
            f"(required major {required_major}); required by the project-local acpx "
            "``#!/usr/bin/env node`` shim (#6953)",
            failure_code="node_runtime_unavailable",
        )
    return best


def _shebang_uses_env_node(path: Path) -> bool:
    """True when ``path`` is a script that resolves Node via ``/usr/bin/env``."""
    try:
        with path.open("rb") as handle:
            first = handle.readline(120)
    except OSError:
        return False
    if not first.startswith(b"#!"):
        return False
    text = first[2:].decode("ascii", errors="ignore").strip()
    parts = text.split()
    if len(parts) < 2 or not parts[0].endswith("env"):
        return False
    # ``#!/usr/bin/env node`` or ``#!/usr/bin/env -S node --…``
    return "node" in parts[1:]


def _acpx_spawn_argv(binary: str, *, adapter_label: str = "ACPX") -> list[str]:
    """Return argv that can exec ``binary`` even when PATH lacks ``node``.

    Project-local ``node_modules/.bin/acpx`` is a Node shebang script. Spawning
    it under a jail PATH of ``/usr/bin:/bin`` fails with
    ``env: node: No such file or directory`` (#6953). Pin absolute ``node`` +
    the script path so the shebang is never consulted. Non-Node stubs (hermetic
    tests) keep a single-element argv.
    """
    path = Path(binary)
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return [binary]
    if not _shebang_uses_env_node(resolved):
        return [str(resolved)]
    node = _resolve_host_node_binary(adapter_label=adapter_label)
    return [str(node), str(resolved)]


def _acpx_path_with_node(node: Path, existing: str | None = None) -> str:
    """Prepend Node's directory so ACPX child shebangs can still find ``node``."""
    node_dir = str(node.parent)
    parts = [node_dir]
    for part in (existing or os.environ.get("PATH", "")).split(os.pathsep):
        if part and part not in parts:
            parts.append(part)
    # Always keep the minimal system dirs so PATH never collapses to node-only.
    for system in ("/usr/bin", "/bin"):
        if system not in parts:
            parts.append(system)
    return os.pathsep.join(parts)


def _acpx_runtime_env_overrides(
    extra: Mapping[str, str] | None = None,
    *,
    adapter_label: str = "ACPX",
) -> dict[str, str]:
    """Merge seat env overrides with a Node-bearing PATH for ACPX children.

    Seat-supplied Node resolution controls are dropped; plans also unset the
    inherited ones (``_ACP_NODE_ENV_UNSETS``).
    """
    node = _resolve_host_node_binary(adapter_label=adapter_label)
    env: dict[str, str] = {"PATH": _acpx_path_with_node(node)}
    if extra:
        for key, value in extra.items():
            if key in _ACP_NODE_ENV_UNSETS:
                continue
            if key == "PATH":
                env["PATH"] = _acpx_path_with_node(node, value)
            else:
                env[key] = value
    return env


def _probe_acpx_version(binary: str) -> str:
    """Return ``<binary> --version`` output, or ``"unknown"`` on failure."""
    try:
        proc = subprocess.run(
            [*_acpx_spawn_argv(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_acpx_runtime_env_overrides(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    observed = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    return observed.splitlines()[0][:100] if proc.returncode == 0 and observed else "unknown"


def _probe_cli_help(binary: str, *args: str) -> str:
    """Return one exact command's help surface, or an empty string."""
    try:
        proc = subprocess.run(
            [*_acpx_spawn_argv(binary), *args, "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_acpx_runtime_env_overrides(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()


def _probe_acpx_cli_compatibility(
    binary: str,
    *,
    builtin_agent: str | None,
) -> tuple[str, tuple[str, ...]]:
    """Probe the ACPX flags and one-shot surface used by one adapter seat."""
    version = _probe_acpx_version(binary)
    root_help = _probe_cli_help(binary)
    exec_args = (builtin_agent, "exec") if builtin_agent else ("exec",)
    exec_help = _probe_cli_help(binary, *exec_args)
    missing: list[str] = []
    if not root_help:
        missing.append("root help")
    else:
        missing.extend(flag for flag in _ACPX_REQUIRED_GLOBAL_FLAGS if flag not in root_help)
        if builtin_agent and f"{builtin_agent} " not in root_help:
            missing.append(f"built-in {builtin_agent}")
    if not exec_help:
        missing.append(f"{builtin_agent + ' ' if builtin_agent else ''}exec")
    elif "--file" not in exec_help:
        missing.append("exec --file")
    return version, tuple(missing)


def _require_local_metadata_field(
    name: str,
    value: str | None,
    *,
    adapter_label: str = "AcpxAdapter",
    pattern: re.Pattern[str] = _METADATA_FIELD_RE,
) -> str:
    """Validate a local runtime-metadata identifier, or refuse before spawn.

    Applies to ``task_id``, ``correlation_id``, and ``idempotency_key``:
    each must be non-empty, bounded, and restricted to a safe local
    identifier charset. These values never leave this adapter as ACP
    protocol flags, argv, or stdin — see ``_ALLOWED_TOOL_CONFIG_KEYS``.
    """
    if value is None or not value.strip():
        raise AcpxShadowRefusalError(f"{adapter_label}: {name} must be a non-empty local identifier")
    stripped = value.strip()
    if len(stripped) > _METADATA_FIELD_MAX_LEN:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: {name} exceeds the {_METADATA_FIELD_MAX_LEN}-char bound for local metadata"
        )
    if not pattern.fullmatch(stripped):
        raise AcpxShadowRefusalError(
            f"{adapter_label}: {name} must match a bounded local identifier "
            f"pattern ({pattern.pattern}); refusing to forward unsafe metadata"
        )
    return stripped


def _require_shadow_transport(*, adapter_label: str) -> None:
    transport = os.environ.get(TRANSPORT_ENV, "off").strip().lower()
    if transport != "shadow":
        raise AcpxShadowRefusalError(
            f"{adapter_label}: refusing to spawn ({TRANSPORT_ENV} is not shadow); "
            f"set {TRANSPORT_ENV}=shadow to enable the experimental ACPX shadow seat "
            "(default is off)"
        )


def _require_discussion_transport(*, adapter_label: str) -> None:
    transport = os.environ.get(TRANSPORT_ENV, "off").strip().lower()
    if transport != "active" or not _ACTIVE_DISCUSSION_SCOPE.get():
        raise AcpxShadowRefusalError(
            f"{adapter_label}: active ACPX is accepted only by the explicit discussion controller"
        )


def _require_shadow_tool_config(
    tool_config: dict | None,
    *,
    adapter_label: str,
    required_target: str,
) -> dict[str, Any]:
    tc = dict(tool_config or {})
    unsupported_keys = set(tc) - _ALLOWED_TOOL_CONFIG_KEYS
    if unsupported_keys:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: unsupported tool_config keys {sorted(unsupported_keys)!r}; "
            f"only {sorted(_ALLOWED_TOOL_CONFIG_KEYS)!r} are recognized"
        )
    discussion = tc.get("acpx_discussion") is True
    communication = tc.get("acpx_transport") is True
    if discussion and communication:
        raise AcpxShadowRefusalError(f"{adapter_label}: acpx_discussion and acpx_transport are mutually exclusive")
    if discussion:
        _require_discussion_transport(adapter_label=adapter_label)
    elif communication:
        _require_communication_transport(adapter_label=adapter_label)
    else:
        _require_shadow_transport(adapter_label=adapter_label)
        if tc.get("acpx_shadow") is not True:
            raise AcpxShadowRefusalError(
                f"{adapter_label}: tool_config must set acpx_shadow=True as an explicit "
                "per-call marker of shadow intent; the feature flag alone is not enough"
            )
    target_agent = tc.get("target_agent", required_target)
    if target_agent != required_target:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: tool_config target_agent rejected; this seat supports "
            f"exactly one ACP participant: {required_target}"
        )
    if communication:
        _require_communication_target(
            adapter_label=adapter_label,
            required_target=required_target,
        )
    return tc


def _require_active_discussion_tool_config(
    tool_config: dict | None,
    *,
    adapter_label: str,
    required_target: str,
) -> dict[str, Any]:
    """Require one controller-owned active ACP marker before spawn.

    ``acpx_discussion`` remains accepted for the existing durable discussion
    controller.  ``acpx_transport`` is the reusable normal communication
    route and additionally requires runner-sealed provenance.
    """
    tc = dict(tool_config or {})
    unsupported_keys = set(tc) - _ALLOWED_TOOL_CONFIG_KEYS
    if unsupported_keys:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: unsupported tool_config keys {sorted(unsupported_keys)!r}; "
            f"only {sorted(_ALLOWED_TOOL_CONFIG_KEYS)!r} are recognized"
        )
    discussion = tc.get("acpx_discussion") is True
    communication = tc.get("acpx_transport") is True
    if discussion == communication:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: this direct-only seat requires exactly one of "
            "acpx_discussion=True or acpx_transport=True"
        )
    if discussion:
        _require_discussion_transport(adapter_label=adapter_label)
    else:
        _require_communication_transport(adapter_label=adapter_label)
    target_agent = tc.get("target_agent", required_target)
    if target_agent != required_target:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: tool_config target_agent rejected; this seat supports "
            f"exactly one ACP participant: {required_target}"
        )
    if communication:
        _require_communication_target(
            adapter_label=adapter_label,
            required_target=required_target,
        )
    return tc


def _require_communication_transport(*, adapter_label: str) -> None:
    """Refuse normal ACP communication unless the runner sealed provenance."""
    transport = os.environ.get(TRANSPORT_ENV, "off").strip().lower()
    if transport != "active" or current_communication_provenance() is None:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: active ACPX communication requires the runner-owned transport selection boundary"
        )


def _require_communication_target(*, adapter_label: str, required_target: str) -> None:
    """Bind runner-sealed logical provenance to this adapter's fixed target."""
    provenance = current_communication_provenance()
    if provenance is None or provenance.target_agent != required_target:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: runner-sealed ACP target provenance does not match required target {required_target!r}"
        )


def _communication_metadata() -> dict[str, str]:
    """Return immutable-by-construction provenance for plan metadata."""
    provenance = current_communication_provenance()
    return {} if provenance is None else provenance.metadata()


def _require_non_primary_worktree(cwd: Path, *, adapter_label: str) -> None:
    if _worktree_containment.classify_repo_path(cwd, cwd=cwd) == "primary_checkout":
        raise AcpxShadowRefusalError(
            f"{adapter_label}: refusing to spawn against the protected primary checkout "
            f"({cwd}); run ACPX calls from a worktree"
        )


def _resolve_acpx_binary(
    *,
    adapter_label: str,
) -> str:
    """Resolve ACPX only from the validated machinery release prefix."""
    candidate = _ACPX_BINARY
    if candidate is None:
        prefix = validate_node_dependencies()
        candidate = prefix / "node_modules" / ".bin" / "acpx"
        if candidate.is_file() and candidate.resolve(strict=True) != prefix / "node_modules" / "acpx" / "dist" / "cli.js":
            raise AcpxShadowRefusalError(f"{adapter_label}: ACPX shim does not target its locked package")
    if not candidate.is_file():
        raise AcpxShadowRefusalError(f"{adapter_label}: project-local acpx binary not found at {candidate}; provision machinery dependencies")
    return str(candidate)


def _node_adapter_command(participant: str) -> str:
    prefix = validate_node_dependencies()
    package = prefix / "node_modules" / "@agentclientprotocol" / f"{participant}-agent-acp"
    if participant == "codex":
        package = prefix / "node_modules" / "@agentclientprotocol" / "codex-acp"
    manifest = json_depth.loads((package / "package.json").read_bytes(), max_depth=_JSON_MAX_DEPTH)
    executable = package / manifest["bin"]["codex-acp" if participant == "codex" else "claude-agent-acp"]
    if not executable.resolve(strict=True).is_relative_to(package):
        raise AcpxShadowRefusalError("ACP adapter escapes its locked package")
    return shlex.join([str(_resolve_host_node_binary()), str(executable)])


def _require_compatible_acpx_binary(
    *,
    adapter_label: str,
    builtin_agent: str | None,
) -> tuple[str, str]:
    """Require the resolved binary's exact one-shot command contract."""
    binary = _resolve_acpx_binary(adapter_label=adapter_label)
    observed_version, missing = _probe_acpx_cli_compatibility(
        binary,
        builtin_agent=builtin_agent,
    )
    if missing:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: resolved acpx binary is incompatible with "
            f"{ACPX_CLI_COMPATIBILITY_CONTRACT!r}; missing capabilities: "
            f"{', '.join(missing)}; refusing to spawn",
            failure_code="cli_incompatible",
        )
    return binary, observed_version


def _require_local_claude_acp_adapter(
    acpx_binary: str,
    *,
    adapter_label: str,
) -> dict[str, str]:
    """Require ACPX to resolve Claude from its installed dependency tree.

    The adapter is a direct machinery dependency in the validated prefix
    alongside ACPX. Its absolute launch command bypasses ACPX's npm-exec
    fallback. Retain the package ownership and writable-mode checks before
    prompt delivery.
    """
    binary_path = Path(acpx_binary)
    if binary_path.parent.name != ".bin" or binary_path.parent.parent.name != "node_modules":
        raise AcpxShadowRefusalError(
            f"{adapter_label}: ACPX binary is not inside a project node_modules/.bin tree",
            failure_code="acp_adapter_missing",
        )
    node_modules = binary_path.parent.parent
    package_root = node_modules / "@agentclientprotocol" / "claude-agent-acp"
    manifest_path = package_root / "package.json"
    try:
        package_stat = package_root.lstat()
        manifest_stat = manifest_path.lstat()
        manifest_bytes = manifest_path.read_bytes()
    except OSError as exc:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local {_CLAUDE_ACP_PACKAGE} is missing",
            failure_code="acp_adapter_missing",
        ) from exc

    def _check_artifact(
        name: str,
        artifact_path: Path,
        artifact_stat: os.stat_result,
        expected_dir: bool,
        size_limit: int | None = None,
        actual_size: int | None = None,
    ) -> None:
        try:
            rel_path = artifact_path.relative_to(node_modules.parent).as_posix()
        except ValueError:
            rel_path = artifact_path.name

        mode_oct = oct(stat.S_IMODE(artifact_stat.st_mode))

        if expected_dir and not stat.S_ISDIR(artifact_stat.st_mode):
            reason = "not a directory"
        elif not expected_dir and not stat.S_ISREG(artifact_stat.st_mode):
            reason = "not a regular file"
        elif artifact_stat.st_uid != os.getuid():
            reason = "owner"
        elif artifact_stat.st_mode & 0o022:
            reason = "group-or-world writable"
        elif size_limit is not None and actual_size is not None and actual_size > size_limit:
            reason = "size"
        else:
            return

        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local {_CLAUDE_ACP_PACKAGE} {name} failed check: {reason} ({rel_path}, mode {mode_oct}) - clear group/other write bits on this path; reinstall under umask 022",
            failure_code="acp_adapter_incompatible",
        )

    _check_artifact("package directory", package_root, package_stat, expected_dir=True)
    _check_artifact(
        "manifest",
        manifest_path,
        manifest_stat,
        expected_dir=False,
        size_limit=_CLAUDE_ACP_MANIFEST_LIMIT_BYTES,
        actual_size=len(manifest_bytes),
    )

    try:
        manifest = json_depth.loads(manifest_bytes, max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local {_CLAUDE_ACP_PACKAGE} manifest is malformed",
            failure_code="acp_adapter_incompatible",
        ) from exc
    if not isinstance(manifest, dict) or manifest.get("name") != _CLAUDE_ACP_PACKAGE:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local Claude ACP package identity is incompatible",
            failure_code="acp_adapter_incompatible",
        )
    version = manifest.get("version")
    version_match = _STRICT_SEMVER_RE.fullmatch(version) if isinstance(version, str) else None
    if version_match is None:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local Claude ACP adapter version is not stable semver",
            failure_code="acp_adapter_incompatible",
        )
    version_tuple = tuple(int(part) for part in version_match.groups())
    if not (_CLAUDE_ACP_MIN_VERSION <= version_tuple < _CLAUDE_ACP_MAX_VERSION):
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local Claude ACP adapter version {version!r} "
            f"is outside {CLAUDE_ACP_ADAPTER_COMPATIBILITY_CONTRACT}",
            failure_code="acp_adapter_incompatible",
        )
    package_bin = manifest.get("bin")
    relative_bin = package_bin.get("claude-agent-acp") if isinstance(package_bin, dict) else None
    if (
        not isinstance(relative_bin, str)
        or not relative_bin
        or Path(relative_bin).is_absolute()
        or ".." in Path(relative_bin).parts
    ):
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local Claude ACP adapter bin mapping is incompatible",
            failure_code="acp_adapter_incompatible",
        )
    bin_path = package_root / relative_bin
    try:
        bin_stat = bin_path.lstat()
        resolved_bin = bin_path.resolve(strict=True)
        resolved_root = package_root.resolve(strict=True)
    except OSError as exc:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local Claude ACP adapter executable is missing",
            failure_code="acp_adapter_missing",
        ) from exc

    _check_artifact("executable", bin_path, bin_stat, expected_dir=False)

    if not resolved_bin.is_relative_to(resolved_root):
        raise AcpxShadowRefusalError(
            f"{adapter_label}: project-local Claude ACP adapter executable resolves outside package",
            failure_code="acp_adapter_incompatible",
        )

    return {
        "claude_acp_adapter_version": version,
        "claude_acp_compatibility": CLAUDE_ACP_ADAPTER_COMPATIBILITY_CONTRACT,
        "claude_acp_launch_source": "installed",
    }


# The installed claude-agent-acp reads this variable as the SDK's
# ``pathToClaudeCodeExecutable`` (it takes precedence over ACP session
# ``_meta`` options), so the adapter never runs its bundled Claude Code (#10500).
CLAUDE_CODE_EXECUTABLE_ENV = "CLAUDE_CODE_EXECUTABLE"
# Claude Code reads this variable as the session effort; ACPX has no effort flag.
CLAUDE_CODE_EFFORT_ENV = "CLAUDE_CODE_EFFORT_LEVEL"
# Claude Code switches that remove CronCreate and Workflow (verified on 2.1.296);
# defense in depth beside the launcher's deny flags.
_CLAUDE_ACP_BACKGROUND_TOOL_ENV = {"CLAUDE_CODE_DISABLE_CRON": "1", "CLAUDE_CODE_DISABLE_WORKFLOWS": "1"}
# The package-owned launcher CLAUDE_CODE_EXECUTABLE names. ACPX cannot pass a
# tool deny and --deny-all never covers tools that run without asking, so it
# execs the pinned host binary with the background denies (#9690, #10500).
# Checkout and installed-wheel launches read from the running package. Every
# ancestor through / is checked for ownership, mode and symlinks. Captured bytes
# execute from a private per-launch copy, so later edits cannot change that run.
# There is no runtime content-drift detection: wheel hashes bind installation
# inputs, not subsequent edits. Deliberate same-user replacement is outside the
# threat model; that user already controls the host binary and configuration.
_CLAUDE_ACP_LAUNCHER_RELPATH = PurePosixPath("agent_runtime/claude_acp_exec.sh")
# Package-relative files the self-contained launcher runs, sources or execs.
_CLAUDE_ACP_LAUNCHER_CLOSURE = (_CLAUDE_ACP_LAUNCHER_RELPATH,)
# Closure files are short shell scripts; larger files are refused before copying.
_CLAUDE_ACP_LAUNCHER_MAX_BYTES = 64 * 1024
# Private copies live under the caller's cache directory, named from the account
# database rather than HOME. None selects that default; tests use their tree.
_CLAUDE_ACP_LAUNCHER_COPY_BASE: Path | None = None
_CLAUDE_ACP_LAUNCHER_COPY_PREFIX = "launch-"
# Eight-character suffix accepts new hex names and older tempfile names.
_CLAUDE_ACP_LAUNCHER_COPY_NAME_RE = re.compile(rf"{_CLAUDE_ACP_LAUNCHER_COPY_PREFIX}[a-z0-9_]{{8}}")
# A copy outlives its ask only when its release found the lease still held, or
# the runner never reached release; such copies are swept once older than any
# ask can run and only when their lease is free.
_CLAUDE_ACP_LAUNCHER_COPY_MAX_AGE_S = 2 * 24 * 3600
# Each copy's lease (R75). Every launch holds a shared flock on it: the runner
# from before the copy is exposed until release, and the launcher, which takes
# its own shared lock on fd 9 before it execs Claude, so Claude and every
# descendant that keeps fd 9 hold it too. A copy is removed only while the
# remover holds an exclusive lock on a separately opened descriptor. The
# launcher derives the path from its own location; the names must agree.
_CLAUDE_ACP_LAUNCHER_COPY_LEASE = "lease.lock"
# The launcher takes its shared lock with util-linux flock(1).
_CLAUDE_ACP_FLOCK = Path("/usr/bin/flock")
# Runner-held shared lease descriptors by copy name; released only by closing.
_CLAUDE_ACP_COPY_LEASES: dict[str, int] = {}
_CLAUDE_ACP_COPY_LEASES_LOCK = threading.Lock()
CLAUDE_ACP_HOST_ENV = "LU_CLAUDE_ACP_HOST"
CLAUDE_ACP_HOST_IDENTITY_ENV = "LU_CLAUDE_ACP_HOST_IDENTITY"
# "1" lets the launcher keep the read tools; any other value starts Claude Code without tools (#3410).
CLAUDE_ACP_SEALED_REVIEW_ENV = "LU_CLAUDE_ACP_SEALED_REVIEW"
_CLAUDE_CODE_PROBE_TIMEOUT_S = 10
_CLAUDE_SESSION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CLAUDE_TRANSCRIPT_MAX_LINES = 64
_CLAUDE_TRANSCRIPT_LINE_LIMIT_BYTES = 1024 * 1024
# Ancestors are checked up to and including this directory: every one in
# production. Tests point it at their private tree, whose system parents
# (sticky world-writable temp roots) are outside the subject.
_CLAUDE_CODE_TRUST_ROOT = Path("/")


class ClaudeCodeExecutableRefusal(AcpxShadowRefusalError):
    """The host Claude Code executable cannot be pinned for an ACP launch.

    ``reason`` is one of ``missing``, ``untrusted_path``, ``unreadable``,
    ``copy_failed``, ``lock_unsupported``, ``vanished``, ``probe_failed``,
    ``unparseable`` or ``too_old``; ``failure_code`` stays in the runtime's
    closed failure-code set. Messages name no absolute host path: they can reach
    receipts, issues and PRs.
    """

    def __init__(self, message: str, *, reason: str, failure_code: str = "acp_adapter_incompatible") -> None:
        super().__init__(message, failure_code=failure_code)
        self.reason = reason


def _claude_code_group_write_permitted(gid: int) -> bool:
    """Whether a group-writable ancestor directory is acceptable (#10500).

    Operator decision: only when the group is the caller's primary group and
    no other account belongs to it (no supplementary member in the group
    database, no other account with it as primary group), checked live on
    every launch. This follows the user-private-group convention that
    Debian's OpenSSH ``StrictModes`` patch accepts.
    """
    if gid != os.getgid():
        return False
    uid = os.getuid()
    try:
        caller = pwd.getpwuid(uid).pw_name
        members = set(grp.getgrgid(gid).gr_mem)
    except KeyError:
        return False
    if not members <= {caller}:
        return False
    return all(entry.pw_uid == uid for entry in pwd.getpwall() if entry.pw_gid == gid)


def _claude_code_path_refusal(label: str, path_stat: os.stat_result, *, expect_dir: bool) -> str | None:
    """Return why one component of the pinned executable path is unsafe, or None."""
    if stat.S_ISLNK(path_stat.st_mode):
        return f"{label} is a symlink"
    if expect_dir and not stat.S_ISDIR(path_stat.st_mode):
        return f"{label} is not a directory"
    if not expect_dir and not stat.S_ISREG(path_stat.st_mode):
        return f"{label} is not a regular file"
    if path_stat.st_uid not in {os.getuid(), 0}:
        return f"{label} is owned by uid {path_stat.st_uid}, neither the caller nor root"
    mode = stat.S_IMODE(path_stat.st_mode)
    if mode & stat.S_IWOTH:
        return f"{label} is world-writable (mode {oct(mode)})"
    # The executable itself is never group-writable; ancestors follow the rule.
    if mode & stat.S_IWGRP and not (expect_dir and _claude_code_group_write_permitted(path_stat.st_gid)):
        return f"{label} is group-writable (mode {oct(mode)})"
    return None


def _claude_code_ancestor_label(parent: Path, level: int, relative_to: Path | None) -> str:
    """Name an ancestor without its absolute host path (resource-relative when known)."""
    if relative_to is not None and parent.is_relative_to(relative_to):
        relative = parent.relative_to(relative_to).as_posix()
        return "the resource root" if relative == "." else relative
    return f"its ancestor directory {level} level{'s' if level > 1 else ''} up"


def _claude_code_identity(path_stat: os.stat_result) -> str:
    """Full-precision identity; any write, replacement or metadata change alters it."""
    return f"{path_stat.st_dev}:{path_stat.st_ino}:{path_stat.st_size}:{path_stat.st_mtime_ns}:{path_stat.st_ctime_ns}"


def _nanosecond_time(ns: int) -> str:
    seconds, fraction = divmod(ns, 1_000_000_000)
    return f"{seconds}.{fraction:09d}"


def _claude_code_launch_identity(path_stat: os.stat_result) -> str:
    """The identity the launcher rechecks with GNU ``stat -c %d:%i:%s:%.9Y:%.9Z``.

    Device, inode, size and nanosecond mtime and ctime, as in the full
    identity. Only GNU ``stat`` prints exact nanoseconds; the launcher uses it.
    """
    return (
        f"{path_stat.st_dev}:{path_stat.st_ino}:{path_stat.st_size}:"
        f"{_nanosecond_time(path_stat.st_mtime_ns)}:{_nanosecond_time(path_stat.st_ctime_ns)}"
    )


def _require_unshared_claude_code_path(
    executable: Path,
    *,
    adapter_label: str,
    subject: str = "host Claude Code",
    require_executable: bool = True,
    expect_dir: bool = False,
    relative_to: Path | None = None,
) -> os.stat_result:
    """Check that no other account can write the path or any ancestor up to the check root; return its stat.

    ``expect_dir`` checks a directory, which follows the ancestor rule.
    """
    root = _CLAUDE_CODE_TRUST_ROOT
    try:
        executable_stat = executable.lstat()
        ancestors = []
        for parent in executable.parents:
            ancestors.append((parent, parent.lstat()))
            if parent == root:
                break
    except FileNotFoundError as exc:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: {subject} vanished before launch (an auto-update may have removed it); retry the ask",
            reason="vanished",
            failure_code="acp_adapter_missing",
        ) from exc
    except OSError as exc:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: cannot inspect {subject}: {exc.strerror}",
            reason="untrusted_path",
        ) from exc
    refusal = _claude_code_path_refusal(
        "the directory" if expect_dir else "the file", executable_stat, expect_dir=expect_dir
    )
    if refusal is None and require_executable and not expect_dir and not os.access(executable, os.X_OK):
        refusal = "the file is not executable"
    for level, (parent, parent_stat) in enumerate(ancestors, start=1):
        if refusal is not None:
            break
        label = _claude_code_ancestor_label(parent, level, relative_to)
        refusal = _claude_code_path_refusal(label, parent_stat, expect_dir=True)
    if refusal is not None:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: refusing to launch {subject}: {refusal}",
            reason="untrusted_path",
        )
    return executable_stat


def _read_verified_claude_acp_file(
    path: Path, checked: os.stat_result, relpath: PurePosixPath, *, adapter_label: str
) -> bytes:
    """Return the bytes of the file checked at ``path``, read once without following links."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
                raise ClaudeCodeExecutableRefusal(
                    f"{adapter_label}: {relpath} in the running machinery package changed while it was checked",
                    reason="untrusted_path",
                )
            data = handle.read(_CLAUDE_ACP_LAUNCHER_MAX_BYTES + 1)
    except OSError as exc:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: cannot read {relpath} in the running machinery package: {exc.strerror}",
            reason="unreadable",
        ) from exc
    if len(data) > _CLAUDE_ACP_LAUNCHER_MAX_BYTES:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: {relpath} in the running machinery package exceeds "
            f"{_CLAUDE_ACP_LAUNCHER_MAX_BYTES} bytes",
            reason="untrusted_path",
        )
    return data


def _read_claude_acp_launcher_closure(package: Path, *, adapter_label: str) -> dict[PurePosixPath, bytes]:
    """Capture every closure file from the running package.

    Ownership, mode and no-symlink checks include every ancestor through /.
    Only the bytes read here are executed; there are no stored content pins.
    """
    verified: dict[PurePosixPath, bytes] = {}
    for relpath in _CLAUDE_ACP_LAUNCHER_CLOSURE:
        path = package.joinpath(*relpath.parts)
        if not os.path.lexists(path):
            raise ClaudeCodeExecutableRefusal(
                f"{adapter_label}: the running machinery package has no {relpath}; reinstall the release",
                reason="missing",
                failure_code="acp_adapter_missing",
            )
        checked = _require_unshared_claude_code_path(
            path,
            adapter_label=adapter_label,
            subject=f"the Claude ACP launcher closure file {relpath}",
            require_executable=relpath == _CLAUDE_ACP_LAUNCHER_RELPATH,
            relative_to=package,
        )
        data = _read_verified_claude_acp_file(path, checked, relpath, adapter_label=adapter_label)
        verified[relpath] = data
    return verified


def _claude_acp_launcher_copy_base() -> Path:
    if _CLAUDE_ACP_LAUNCHER_COPY_BASE is not None:
        return _CLAUDE_ACP_LAUNCHER_COPY_BASE
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "lu-claude-acp-launcher"


def _open_claude_acp_copy_base(base: Path, *, adapter_label: str) -> int:
    """Check the copy base and return a directory fd anchored to the checked directory.

    The base must be a real directory owned by the caller that no other
    account can write, with every ancestor passing the same checks. It is
    opened without following a symlink and must be the directory that was
    checked. Nothing in the base is read or removed before this passes.
    """
    subject = "the private launcher copy directory"
    checked = _require_unshared_claude_code_path(base, adapter_label=adapter_label, subject=subject, expect_dir=True)
    if checked.st_uid != os.getuid():
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: refusing {subject}: it is owned by uid {checked.st_uid}, not the caller",
            reason="untrusted_path",
        )
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    opened = os.fstat(fd)
    if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
        os.close(fd)
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: refusing {subject}: it changed while it was checked",
            reason="untrusted_path",
        )
    return fd


def _claude_acp_copy_owned(entry_stat: os.stat_result) -> bool:
    """Whether a base entry is a copy directory as this adapter creates it: the caller's, mode ``0700``."""
    return (
        stat.S_ISDIR(entry_stat.st_mode)
        and entry_stat.st_uid == os.getuid()
        and stat.S_IMODE(entry_stat.st_mode) == 0o700
    )


def _claude_acp_lease_owned(lease_stat: os.stat_result) -> bool:
    """Whether a lease is the file this adapter creates: regular, single-link, the caller's, mode ``0600``."""
    return (
        stat.S_ISREG(lease_stat.st_mode)
        and lease_stat.st_nlink == 1
        and lease_stat.st_uid == os.getuid()
        and stat.S_IMODE(lease_stat.st_mode) == 0o600
    )


def _same_inode(first: os.stat_result, second: os.stat_result) -> bool:
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _drop_claude_acp_copy_lease(name: str) -> None:
    """Close this process's own shared lease on copy ``name``, if it holds one.

    The descriptor is closed, never unlocked with ``LOCK_UN``: an unlock acts
    on a whole open file description, and descendants' leases are their own.
    """
    with _CLAUDE_ACP_COPY_LEASES_LOCK:
        lease_fd = _CLAUDE_ACP_COPY_LEASES.pop(name, None)
    if lease_fd is not None:
        with contextlib.suppress(OSError):
            os.close(lease_fd)


def _prove_claude_acp_lease_contention(dir_fd: int, lease_fd: int) -> None:
    """Raise OSError unless another descriptor is refused the lease while ``lease_fd`` holds it shared.

    flock conflicts between open file descriptions on local filesystems.
    Where a second description is granted an exclusive lock, no lease on that
    filesystem proves anything, so the launch is refused.
    """
    probe = os.open(_CLAUDE_ACP_LAUNCHER_COPY_LEASE, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        if not _same_inode(os.fstat(probe), os.fstat(lease_fd)):
            raise OSError(errno.ESTALE, "the lease changed while it was created")
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        raise OSError(errno.ENOLCK, "the copy filesystem does not enforce flock between descriptors")
    finally:
        os.close(probe)


def _lease_claude_acp_copy(base_fd: int, name: str, *, adapter_label: str) -> None:
    """Create copy ``name``'s lease and hold this process's shared lock on it.

    Runs before any launcher file exists, so no launchable copy is ever
    unleased. The lease is opened writable (NFS grants exclusive locks only to
    writable descriptors) and must contend with a second description.
    """
    dir_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=base_fd)
    try:
        lease_fd = os.open(
            _CLAUDE_ACP_LAUNCHER_COPY_LEASE,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        with _CLAUDE_ACP_COPY_LEASES_LOCK:
            _CLAUDE_ACP_COPY_LEASES[name] = lease_fd
        os.fchmod(lease_fd, 0o600)
        try:
            fcntl.flock(lease_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            _prove_claude_acp_lease_contention(dir_fd, lease_fd)
        except OSError as exc:
            raise ClaudeCodeExecutableRefusal(
                f"{adapter_label}: cannot hold a reliable lease on the private Claude ACP launcher copy: "
                f"{exc.strerror or type(exc).__name__}",
                reason="lock_unsupported",
            ) from exc
    finally:
        os.close(dir_fd)


def _remove_claude_acp_copy_entry(base_fd: int, name: str) -> None:
    """Remove one copy directory relative to the anchored base; raise the first OSError."""
    errors: list[OSError] = []

    def record(_function: object, _path: object, exc: BaseException) -> None:
        if isinstance(exc, OSError):
            errors.append(exc)

    shutil.rmtree(name, dir_fd=base_fd, onexc=record)
    if errors:
        raise errors[0]
    try:
        os.stat(name, dir_fd=base_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY))


def _remove_leased_claude_acp_copy(base_fd: int, name: str) -> str:
    """Remove copy ``name`` while holding its lease exclusively; return the cleanup outcome.

    ``removed``; ``absent`` when it is already gone; ``busy`` when a launch
    still holds the lease; ``refused`` when it is not provably a leased copy
    this adapter made (not a ``0700`` directory the caller owns; a missing,
    symlinked, unreadable or foreign lease; a lock error; a directory or lease
    replaced while checked); ``failed`` when any other call raised, removal
    included. Nothing here raises an ``OSError``. A missing lease is never
    recreated, so copies made before leases existed stay untouched. The lease
    goes last, so a failed removal keeps it for a later sweep, and the
    exclusive lock is held until the copy is gone.
    """
    try:
        return _remove_locked_claude_acp_copy(base_fd, name)
    except OSError:
        return "failed"


def _remove_locked_claude_acp_copy(base_fd: int, name: str) -> str:
    """The body of :func:`_remove_leased_claude_acp_copy`; an unexpected ``OSError`` propagates to it."""
    try:
        entry_stat = os.stat(name, dir_fd=base_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "failed"
    if not _claude_acp_copy_owned(entry_stat):
        return "refused"
    try:
        dir_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=base_fd)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "refused"
    try:
        dir_stat = os.fstat(dir_fd)
        if not (_same_inode(dir_stat, entry_stat) and _claude_acp_copy_owned(dir_stat)):
            return "refused"
        try:
            lease_fd = os.open(
                _CLAUDE_ACP_LAUNCHER_COPY_LEASE,
                os.O_RDWR | os.O_NOFOLLOW | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=dir_fd,
            )
        except OSError:
            return "refused"
        try:
            lease_stat = os.fstat(lease_fd)
            if not _claude_acp_lease_owned(lease_stat):
                return "refused"
            try:
                fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            except OSError:
                return "refused"
            # Held: no launch holds the lease or can take it. Neither path may have moved.
            try:
                unmoved = _same_inode(os.stat(name, dir_fd=base_fd, follow_symlinks=False), dir_stat) and _same_inode(
                    os.stat(_CLAUDE_ACP_LAUNCHER_COPY_LEASE, dir_fd=dir_fd, follow_symlinks=False), lease_stat
                )
            except OSError:
                unmoved = False
            if not unmoved:
                return "refused"
            try:
                with os.scandir(dir_fd) as entries:
                    children = [entry.name for entry in entries if entry.name != _CLAUDE_ACP_LAUNCHER_COPY_LEASE]
                for child in children:
                    if stat.S_ISDIR(os.stat(child, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                        _remove_claude_acp_copy_entry(dir_fd, child)
                    else:
                        os.unlink(child, dir_fd=dir_fd)
                os.unlink(_CLAUDE_ACP_LAUNCHER_COPY_LEASE, dir_fd=dir_fd)
                os.rmdir(name, dir_fd=base_fd)
            except OSError:
                return "failed"
            return "removed"
        finally:
            with contextlib.suppress(OSError):
                os.close(lease_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


# Constant log messages: copy names and OS error text are caller-controlled (#10751).
_CLAUDE_ACP_CLEANUP_LOG = {
    "busy": (
        logging.WARNING,
        "Claude ACP launcher cleanup kept the private launcher copy: a launch still holds its lease; "
        "a later sweep removes it once the lease is free",
    ),
    "refused": (
        logging.ERROR,
        "Claude ACP launcher cleanup refused the private launcher copy: it is not provably a leased copy "
        "this adapter made, or its lease could not be locked",
    ),
    "failed": (logging.ERROR, "Claude ACP launcher cleanup could not remove the private launcher copy under its lease"),
}
_CLAUDE_ACP_SWEEP_LOG = {
    "busy": "Claude ACP launcher sweep kept a stale copy: a launch still holds its lease",
    "refused": "Claude ACP launcher sweep kept a stale copy: it is not provably a leased copy this adapter made",
    "failed": "Claude ACP launcher sweep could not remove a stale copy under its lease",
}


def _sweep_stale_claude_acp_launcher_copies(base_fd: int) -> None:
    """Remove copies older than any ask that the caller owns and whose lease is free.

    Best effort: the sweep only tidies copies whose release found the lease
    held or never ran, so its outcomes are logged and never block a launch.
    """
    cutoff = time.time() - _CLAUDE_ACP_LAUNCHER_COPY_MAX_AGE_S
    stale = []
    with os.scandir(base_fd) as entries:
        for entry in entries:
            if not _CLAUDE_ACP_LAUNCHER_COPY_NAME_RE.fullmatch(entry.name):
                continue
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if _claude_acp_copy_owned(entry_stat) and entry_stat.st_mtime < cutoff:
                stale.append(entry.name)
    for name in stale:
        outcome = _remove_leased_claude_acp_copy(base_fd, name)
        if outcome in _CLAUDE_ACP_SWEEP_LOG:
            _logger.info(_CLAUDE_ACP_SWEEP_LOG[outcome])


def _remove_claude_acp_copy_dir(name: str, *, adapter_label: str) -> str:
    """Close this process's lease on copy ``name``, then remove the copy unless a launch holds it.

    Returns the cleanup outcome (see :func:`_remove_leased_claude_acp_copy`)
    and logs every outcome other than ``removed`` and ``absent``. Nothing
    here raises an ``OSError``.
    """
    _drop_claude_acp_copy_lease(name)
    try:
        base = _claude_acp_launcher_copy_base()
        if not os.path.lexists(base):
            return "absent"  # no base, so no copy is left
        base_fd = _open_claude_acp_copy_base(base, adapter_label=adapter_label)
    except ClaudeCodeExecutableRefusal:
        outcome = "refused"
    except (OSError, KeyError):  # KeyError: the caller's uid has no account entry
        outcome = "failed"
    else:
        try:
            outcome = _remove_leased_claude_acp_copy(base_fd, name)
        finally:
            with contextlib.suppress(OSError):
                os.close(base_fd)
    if outcome in _CLAUDE_ACP_CLEANUP_LOG:
        level, message = _CLAUDE_ACP_CLEANUP_LOG[outcome]
        _logger.log(level, message)
    return outcome


def _remove_claude_acp_launcher_copy(launcher: object, *, adapter_label: str = "AcpxClaudeShadowAdapter") -> str:
    """Release the per-launch copy holding ``launcher`` and return the cleanup outcome.

    A path that is not a launcher in a copy under the copy base is never
    touched and returns ``refused``. Nothing here raises for a copy left in
    place; the outcome says why.
    """
    if not isinstance(launcher, str):
        return "refused"
    path = Path(launcher)
    depth = len(_CLAUDE_ACP_LAUNCHER_RELPATH.parts)
    if len(path.parents) <= depth:
        return "refused"
    copy_dir = path.parents[depth - 1]
    if (
        path != copy_dir.joinpath(*_CLAUDE_ACP_LAUNCHER_RELPATH.parts)
        or not _CLAUDE_ACP_LAUNCHER_COPY_NAME_RE.fullmatch(copy_dir.name)
        or copy_dir.parent != _claude_acp_launcher_copy_base()
    ):
        return "refused"
    return _remove_claude_acp_copy_dir(copy_dir.name, adapter_label=adapter_label)


def _private_claude_acp_launcher_copy(closure: Mapping[PurePosixPath, bytes], *, adapter_label: str) -> str:
    """Write the verified closure bytes to a fresh private leased directory; return the launcher copy.

    The directory is created ``0700`` with an unpredictable name and each file
    with ``O_EXCL`` from the verified bytes, so no other account can change
    what executes, and the package is never read again for this launch. The
    copy base is checked before the stale-copy sweep touches anything in it.
    This process holds the copy's shared lease before any launcher file is
    written; release closes it (:func:`_remove_claude_acp_launcher_copy`).
    """
    base = _claude_acp_launcher_copy_base()
    copy_dir: Path | None = None
    try:
        for directory in (base.parent, base):
            with contextlib.suppress(FileExistsError):
                directory.mkdir(mode=0o700)
        base_fd = _open_claude_acp_copy_base(base, adapter_label=adapter_label)
        try:
            _sweep_stale_claude_acp_launcher_copies(base_fd)
            for _ in range(10):
                name = _CLAUDE_ACP_LAUNCHER_COPY_PREFIX + secrets.token_hex(4)
                try:
                    os.mkdir(name, 0o700, dir_fd=base_fd)
                except FileExistsError:
                    continue
                copy_dir = base / name
                break
            else:
                raise FileExistsError("cannot allocate a unique private launcher copy directory")
            _lease_claude_acp_copy(base_fd, name, adapter_label=adapter_label)
        finally:
            os.close(base_fd)
        for relpath, data in closure.items():
            target = copy_dir
            for part in relpath.parts[:-1]:
                target = target / part
                if not target.is_dir():
                    target.mkdir(mode=0o700)
            target = target / relpath.parts[-1]
            fd = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o500 if relpath == _CLAUDE_ACP_LAUNCHER_RELPATH else 0o400,
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        for relpath in closure:
            _require_unshared_claude_code_path(
                copy_dir.joinpath(*relpath.parts),
                adapter_label=adapter_label,
                subject=f"the private copy of {relpath}",
                require_executable=relpath == _CLAUDE_ACP_LAUNCHER_RELPATH,
                relative_to=copy_dir,
            )
    except ClaudeCodeExecutableRefusal:
        if copy_dir is not None:
            _remove_claude_acp_copy_dir(copy_dir.name, adapter_label=adapter_label)
        raise
    except OSError as exc:
        if copy_dir is not None:
            _remove_claude_acp_copy_dir(copy_dir.name, adapter_label=adapter_label)
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: cannot write the private Claude ACP launcher copy: {exc.strerror or type(exc).__name__}",
            reason="copy_failed",
        ) from exc
    return str(copy_dir.joinpath(*_CLAUDE_ACP_LAUNCHER_RELPATH.parts))


def _require_claude_acp_launcher(*, adapter_label: str) -> str:
    """Return a private leased copy of the running package's checked launcher.

    Any failure refuses before an ACP message is sent; no other copy is ever
    tried. The launcher holds its lease with util-linux flock, so a host
    without it is refused here. The caller releases the copy with
    :func:`_remove_claude_acp_launcher_copy`.
    """
    if not os.access(_CLAUDE_ACP_FLOCK, os.X_OK):
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: this host has no util-linux flock, which the Claude ACP launcher needs for its copy lease",
            reason="lock_unsupported",
        )
    closure = _read_claude_acp_launcher_closure(machinery_root(), adapter_label=adapter_label)
    return _private_claude_acp_launcher_copy(closure, adapter_label=adapter_label)


def _claude_code_floor(model: str | None) -> tuple[int, int, int]:
    from lu_machinery.review.isolation import CLAUDE_MIN_SUPPORTED_CLI_VERSION
    return max(CLAUDE_MIN_SUPPORTED_CLI_VERSION, CLAUDE_ACP_MIN_CLAUDE_CODE_VERSIONS.get(model or "", (0, 0, 0)))


def _probe_pinned_claude_code(executable: Path, *, adapter_label: str) -> tuple[int, int, int]:
    """Run the pinned executable's ``--version`` with a minimal env and parse it."""
    from lu_machinery.utils.claude_version import _parse_claude_semver, run_version_probe
    try:
        proc = run_version_probe(
            [str(executable)],
            timeout=_CLAUDE_CODE_PROBE_TIMEOUT_S,
            env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code vanished during its version probe; retry the ask",
            reason="vanished",
            failure_code="acp_adapter_missing",
        ) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code version probe failed ({type(exc).__name__})",
            reason="probe_failed",
        ) from exc
    if proc is None or proc.returncode != 0:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code version probe exited "
            f"{'without running' if proc is None else proc.returncode}",
            reason="probe_failed",
        )
    version = _parse_claude_semver(f"{proc.stdout or ''}\n{proc.stderr or ''}")
    if version is None:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code reported no parseable X.Y.Z version",
            reason="unparseable",
        )
    return version


def _require_host_claude_code(*, model: str | None, adapter_label: str) -> dict[str, str]:
    """Resolve, check and version-gate the host Claude Code for one ACP launch.

    Resolution matches the native delegate route (``claude`` on PATH, then
    ``~/.local/bin/claude``) and happens on every launch, so an auto-update
    between asks is picked up. The versioned real path is pinned: a later
    symlink flip cannot change it. The launcher refuses an executable whose
    identity changed after this probe, and ``parse_response`` fails any
    result, successful or not, when it changed by the end of the ask.
    """
    from .claude import _default_claude_bin

    found = _default_claude_bin()
    if found is None:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: no host Claude Code found on PATH or at ~/.local/bin/claude; "
            "the ACP Claude seat never runs the adapter's bundled Claude Code",
            reason="missing",
            failure_code="acp_adapter_missing",
        )
    try:
        executable = Path(found).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code does not resolve to an existing file",
            reason="vanished",
            failure_code="acp_adapter_missing",
        ) from exc
    before = _require_unshared_claude_code_path(executable, adapter_label=adapter_label)
    version = _probe_pinned_claude_code(executable, adapter_label=adapter_label)
    after = _require_unshared_claude_code_path(executable, adapter_label=adapter_label)
    if _claude_code_identity(before) != _claude_code_identity(after):
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code changed during its version probe; retry the ask",
            reason="vanished",
            failure_code="acp_adapter_missing",
        )
    floor = _claude_code_floor(model)
    observed = ".".join(map(str, version))
    required = ".".join(map(str, floor))
    if version < floor:
        raise ClaudeCodeExecutableRefusal(
            f"{adapter_label}: host Claude Code {observed} is older than {required}, "
            f"the minimum for {model or 'this seat'}; run `claude update`",
            reason="too_old",
        )
    return {
        "claude_code_executable": str(executable),
        "claude_code_launch_identity": _claude_code_launch_identity(after),
        "claude_code_executable_identity": _claude_code_identity(after),
        "claude_code_version": observed,
        "claude_code_version_floor": required,
    }


def _claude_code_identity_now(executable: str) -> str | None:
    try:
        return _claude_code_identity(Path(executable).lstat())
    except OSError:
        return None


def _claude_session_transcript_version(stdout: str) -> str | None:
    """Return the version Claude Code wrote into this ACP session's transcript.

    The Claude Code child records its own version on each transcript entry; the
    adapter does not forward its init message over ACP. Returns None when the
    session id or transcript is not observable.
    """
    session_id = None
    for line in jsonl_lines(stdout):
        try:
            message = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            continue
        result = message.get("result") if isinstance(message, dict) else None
        if isinstance(result, dict) and isinstance(result.get("sessionId"), str):
            session_id = result["sessionId"]
            break
    if session_id is None or not _CLAUDE_SESSION_ID_RE.fullmatch(session_id):
        return None
    projects = Path.home() / ".claude" / "projects"
    for transcript in projects.glob(f"*/{session_id}.jsonl"):
        try:
            with transcript.open("rb") as handle:
                for _ in range(_CLAUDE_TRANSCRIPT_MAX_LINES):
                    raw = handle.readline(_CLAUDE_TRANSCRIPT_LINE_LIMIT_BYTES)
                    if not raw:
                        break
                    try:
                        entry = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get("version"), str):
                        return entry["version"]
        except OSError:
            continue
    return None


def _redact_claude_acp_paths(text: str | None, metadata: Mapping[str, object]) -> str | None:
    """Replace the seat's host paths in provider text with short labels; receipts copy it.

    Applied to the raw streams before parsing bounds any excerpt, so a path
    that crosses the excerpt limit cannot leave its prefix behind.
    """
    if not text:
        return text
    paths: list[tuple[str, str]] = []
    launcher = metadata.get("claude_code_launcher")
    if isinstance(launcher, str):
        paths.append((launcher, "<acp-launcher-copy>"))
        depth = len(_CLAUDE_ACP_LAUNCHER_RELPATH.parts)
        if len(Path(launcher).parents) > depth:
            paths.append((str(Path(launcher).parents[depth - 1]), "<acp-launcher-copy-dir>"))
    executable = metadata.get("claude_code_executable")
    if isinstance(executable, str):
        paths.append((executable, "<host-claude-code>"))
    for value, label in paths:
        if value.startswith("/") and len(value) > 1:
            text = text.replace(value, label)
    return text


def _release_claude_acp_launcher(launcher: object, *, adapter_label: str = "AcpxClaudeShadowAdapter") -> str:
    """Release one launch's copy and return its cleanup outcome; never raises (``failed`` instead)."""
    try:
        return _remove_claude_acp_launcher_copy(launcher, adapter_label=adapter_label)
    except Exception:  # cleanup must never cost the ask its parsed result
        _logger.error("Claude ACP launcher cleanup raised; the private launcher copy is kept")
        return "failed"


def _release_claude_acp_launcher_copy(parsed: ParseResult, *, plan: InvocationPlan | None) -> ParseResult:
    """Release the ask's launcher copy once its result is parsed; record the cleanup outcome.

    The runner parses after the child exits and before it writes the result
    receipt. The parsed answer, its failure status and the attestation
    outcome are returned unchanged: a copy a descendant still leases, or one
    refused or not removable, is recorded in ``claude_code_launcher_cleanup``
    and logged, never turned into a failed ask. A later sweep removes a copy
    whose lease is free.
    """
    metadata = getattr(plan, "metadata", None)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("claude_code_launcher"), str):
        return parsed
    metadata["claude_code_launcher_cleanup"] = _release_claude_acp_launcher(metadata["claude_code_launcher"])
    return parsed


def _attest_claude_code_child(parsed: ParseResult, *, plan: InvocationPlan | None, stdout: str) -> ParseResult:
    """Bind the parsed ACP result to the executable pinned at build time.

    Any result, successful or not, fails when the pinned executable no longer
    has its probed identity: an in-place edit, replacement or removal means
    the bytes that served the ask are unknown.
    """
    metadata = getattr(plan, "metadata", None)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("claude_code_executable"), str):
        return parsed
    executable = metadata["claude_code_executable"]
    if parsed.stderr_excerpt or parsed.provider_error_text:
        parsed = replace(
            parsed,
            stderr_excerpt=_redact_claude_acp_paths(parsed.stderr_excerpt, metadata),
            provider_error_text=_redact_claude_acp_paths(parsed.provider_error_text, metadata),
        )
    if _claude_code_identity_now(executable) != metadata.get("claude_code_executable_identity"):
        metadata["claude_code_child_attestation"] = "host_changed"
        return replace(
            parsed,
            ok=False,
            response="",
            failure_code="acp_adapter_missing",
            stderr_excerpt=(
                "AcpxClaudeShadowAdapter: the pinned host Claude Code was removed or replaced between the "
                "version probe and the launch, or changed during the ask (an auto-update or another writer); "
                "retry the ask"
            ),
        )
    if not parsed.ok:
        return parsed
    from lu_machinery.utils.claude_version import _parse_claude_semver
    # The plan metadata is the ask's adapter-owned record; the runner hands the
    # same object to parse and capture, so the post-run attestation lands there.
    attested = _claude_session_transcript_version(stdout)
    if attested is None:
        metadata["claude_code_child_attestation"] = "unavailable"
        return parsed
    metadata["claude_code_child_version"] = attested
    if _parse_claude_semver(attested) != _parse_claude_semver(metadata.get("claude_code_version", "")):
        metadata["claude_code_child_attestation"] = "mismatch"
        return ParseResult(
            ok=False,
            response="",
            failure_code="acp_adapter_incompatible",
            stderr_excerpt=(
                f"AcpxClaudeShadowAdapter: the Claude Code child reported {attested}, not the pinned "
                f"{metadata.get('claude_code_version')}; another executable served the ask"
            ),
        )
    metadata["claude_code_child_attestation"] = "session-transcript"
    return parsed


# An explicit MCP config replaces the servers of the user's and the working folder's
# ACPX config files, which ACPX would otherwise start and offer to the model (#3410).
_NO_MCP_SERVERS_CONFIG = machinery_path("agent_runtime/acp_no_mcp_servers.json")


def _confinement_prefix_argv(
    binary: str,
    cwd: Path,
    *,
    sealed_review_mcp_config: str | None = None,
    sealed_review_tool_names: tuple[str, ...] | None = None,
    max_turns: int = ACPX_DEFAULT_MAX_TURNS,
    auth_policy: str = "fail",
) -> list[str]:
    """Shared confinement, optionally admitting only sealed review tools."""
    permission_args = ["--deny-all", "--allowed-tools", "", "--mcp-config", str(_NO_MCP_SERVERS_CONFIG)]
    if sealed_review_mcp_config is not None:
        allowed_tools = _SEALED_REVIEW_TOOL_NAMES if sealed_review_tool_names is None else sealed_review_tool_names
        if not allowed_tools or not set(allowed_tools).issubset(_SEALED_REVIEW_TOOL_NAMES):
            raise AcpxShadowRefusalError("ACPX sealed-review tool policy contains unsupported tools")
        native_allowed_tools = tuple(name.removeprefix("mcp__") for name in allowed_tools)
        permission_policy = json.dumps(
            {
                # ACP agents do not agree on MCP tool spelling. Claude
                # surfaces ``mcp__server__tool`` (the retired Kimi CLI used
                # the same spelling) while native Grok reports ``server__tool``
                # through its search_tool/use_tool wrapper.
                # Both spellings still name only the same parent-owned sealed
                # server; the explicit MCP config replaces ambient servers.
                "autoApprove": [
                    *allowed_tools,
                    *native_allowed_tools,
                ],
                "defaultAction": "deny",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        permission_args = [
            "--permission-policy",
            permission_policy,
            "--allowed-tools",
            ",".join(allowed_tools),
            "--mcp-config",
            sealed_review_mcp_config,
        ]
    return [
        *_acpx_spawn_argv(binary),
        "--cwd",
        str(cwd),
        "--format",
        "json",
        "--json-strict",
        "--auth-policy",
        auth_policy,
        "--non-interactive-permissions",
        "fail",
        "--no-fs",
        "--no-terminal",
        *permission_args,
        "--max-turns",
        str(max_turns),
        "--prompt-retries",
        "0",
    ]


_GROK_VERSION_RE = re.compile(r"\Agrok\s+(\d+\.\d+\.\d+)(?:\s|$)")


def _probe_grok_version(binary: str) -> str:
    """Return observed semver from ``<binary> --version``, or "" on failure.

    This value is telemetry only. Capability validation, not this version
    string, controls whether the adapter may spawn the CLI.
    """
    try:
        # A resolved CLI path and a literal flag in an argv list; no shell runs.
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_acp_probe_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    text = (proc.stdout or "").strip()
    match = _GROK_VERSION_RE.match(text)
    return match.group(1) if match else ""


def _probe_grok_help(binary: str, *args: str) -> str:
    """Return help text for one Grok command, or "" when it is unavailable."""
    return _probe_cli_help(binary, *args)


def _probe_grok_cli_compatibility(binary: str) -> tuple[str, tuple[str, ...]]:
    """Return ``(observed_version, missing_capabilities)`` for the native CLI.

    The probe runs before every spawn so an in-place CLI upgrade is accepted
    immediately when it retains the command surface this adapter needs, and
    refused before prompt delivery when that surface changes incompatibly.
    """
    version = _probe_grok_version(binary) or "unknown"
    agent_help = _probe_grok_help(binary, "agent")
    stdio_help = _probe_grok_help(binary, "agent", "stdio")
    missing: list[str] = []
    if not agent_help:
        missing.append("agent")
    else:
        missing.extend(flag for flag in _GROK_REQUIRED_AGENT_FLAGS if flag not in agent_help)
    if not stdio_help:
        missing.append("agent stdio")
    return version, tuple(missing)


def _resolve_grok_binary() -> str:
    """Resolve the installed ``grok`` CLI to an absolute path, or refuse.

    Uses PATH lookup then ``Path.resolve()`` so the shell-safe ``--agent``
    command embeds an absolute binary. Does not fall back to inventing paths.
    """
    found = resolve_agent_binary("grok")
    if not found:
        raise AcpxShadowRefusalError(
            "AcpxGrokShadowAdapter: grok binary not found on PATH; install the "
            "native Grok CLI before using the acpx-grok-shadow seat"
        )
    resolved = Path(found).resolve()
    if not resolved.is_file():
        raise AcpxShadowRefusalError(f"AcpxGrokShadowAdapter: resolved grok path {resolved} is not a file")
    return str(resolved)


def _require_grok_profile(*, sealed_review: bool = False) -> str:
    """Return the exact project-owned profile for this invocation."""
    profile_path = _GROK_SEALED_REVIEW_PROFILE_PATH if sealed_review else _GROK_PROFILE_PATH
    expected_sha256 = _GROK_SEALED_REVIEW_PROFILE_SHA256 if sealed_review else _GROK_PROFILE_SHA256
    profile_label = "sealed-review" if sealed_review else "no-tool"
    try:
        content = profile_path.read_bytes()
    except OSError as exc:
        raise AcpxShadowRefusalError(
            f"AcpxGrokShadowAdapter: required {profile_label} Grok profile unavailable at {profile_path}: {exc}"
        ) from exc
    observed = hashlib.sha256(content).hexdigest()
    if observed != expected_sha256:
        raise AcpxShadowRefusalError(
            f"AcpxGrokShadowAdapter: {profile_label} Grok profile digest mismatch "
            f"(observed {observed!r}, expected {expected_sha256!r}); "
            "refusing to spawn with an unreviewed tool policy"
        )
    return str(profile_path)


def _build_grok_agent_command(abs_grok: str, profile_path: str) -> str:
    """Shell-safe single ``--agent`` value with required Grok argv order.

    Exact token order (parent flags before ``stdio``)::

        ABS_GROK agent --model grok-4.7 --reasoning-effort high
        --agent-profile ABS_PROFILE --no-leader stdio

    Never uses the ACPX built-in ``grok-build`` name.
    """
    return shlex.join(
        [
            abs_grok,
            "agent",
            "--model",
            _acp_model("grok"),
            "--reasoning-effort",
            _acp_effort("grok"),
            "--agent-profile",
            profile_path,
            "--no-leader",
            "stdio",
        ]
    )


_PROVIDER_VERSION_PATTERNS = {
    "agy": re.compile(r"^\s*(\d+\.\d+\.\d+)\s*$", re.MULTILINE),
    "opencode": re.compile(r"^\s*(\d+\.\d+\.\d+)\s*$", re.MULTILINE),
}


def _probe_participant_cli_version(binary: str, executable: str) -> str:
    """Return a version anchored to the reviewed provider output format."""
    try:
        # A resolved CLI path and a literal flag in an argv list; no shell runs.
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_acp_probe_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    pattern = _PROVIDER_VERSION_PATTERNS.get(executable)
    if pattern is None:
        return ""
    match = pattern.search(f"{proc.stdout or ''}\n{proc.stderr or ''}")
    return match.group(1) if match else ""


def _probe_participant_cli_compatibility(
    binary: str,
    executable: str,
) -> tuple[str, tuple[str, ...]]:
    """Return version telemetry and missing exact command-surface features."""
    version = _probe_participant_cli_version(binary, executable) or "unknown"
    if executable == "agy":
        help_text = _probe_cli_help(binary)
        required = _AGY_REQUIRED_FLAGS
        label = "root help"
    elif executable == "opencode":
        help_text = _probe_cli_help(binary, "acp")
        required = _OPENCODE_REQUIRED_ACP_FLAGS
        label = "acp"
    else:  # pragma: no cover - internal callers pass the closed set above
        return version, ("unsupported executable",)
    if not help_text:
        return version, (label,)
    return version, tuple(flag for flag in required if flag not in help_text)


_PARTICIPANT_COMPATIBILITY_CONTRACTS = {
    "agy": AGY_CLI_COMPATIBILITY_CONTRACT,
    "opencode": OPENCODE_CLI_COMPATIBILITY_CONTRACT,
}

# Actionable remediation for a missing provider CLI (#6805): a bare "not found
# on PATH" died mid-review with no install pointer and no reroute. Each entry
# names the provisioning step or standing reroute, the runbook that owns it,
# and the documented fallback substitution so the caller can degrade instead
# of dying.
_MISSING_BINARY_REMEDIATION: dict[str, str] = {
    "opencode": (
        "Remediation: reinstall the opencode CLI on this host and verify "
        "`opencode --version`; see docs/runbooks/agent-seat-onboarding.md "
        "'Reviewer-seat transport recovery'."
    ),
    "agy": (
        "Remediation: reinstall the agy CLI on this host and verify "
        "`agy --version`; see docs/runbooks/agent-seat-onboarding.md "
        "'Reviewer-seat transport recovery'."
    ),
}

# Provider executable each ACP participant's catalog transport shells out to.
# Seats reached through an ACPX built-in (codex/grok/claude/cursor; retired
# kimi and pool) resolve no external provider binary here and are not probed
# by this map.
# DeepSeek rides the same native ``opencode acp --pure`` transport as GLM and
# Gemma.
_PARTICIPANT_PROVIDER_BINARIES: dict[str, str] = {
    "agy": "agy",
    "glm": "opencode",
    "gemma": "opencode",
    "deepseek": "opencode",
}


def _missing_binary_message(executable: str, *, adapter_label: str) -> str:
    contract = _PARTICIPANT_COMPATIBILITY_CONTRACTS[executable]
    remediation = _MISSING_BINARY_REMEDIATION.get(
        executable,
        "Remediation: reinstall the provider CLI on this host; see "
        "docs/runbooks/agent-seat-onboarding.md 'Reviewer-seat transport recovery'.",
    )
    return (
        f"{adapter_label}: {executable} binary not found on PATH; required for "
        f"compatibility contract {contract!r}. {remediation}"
    )


def probe_participant_reachability(participant: str) -> str | None:
    """Return an actionable error when a participant's provider CLI is absent.

    Cheap preflight (PATH lookup only — never spawns a subprocess) run only
    when a real provider invocation is about to occur: terminal-replay paths
    in the ask shim never reach it, so a missing provider CLI cannot fail the
    replay of an already-durable result. The adapter's compatibility probe
    remains the enforcement point immediately before spawn; this surfaces the
    failure earlier with the remediation and documented fallback attached.
    """
    executable = _PARTICIPANT_PROVIDER_BINARIES.get(participant)
    if executable is None or resolve_agent_binary(executable):
        return None
    return _missing_binary_message(executable, adapter_label=f"ACP participant {participant!r}")


def _resolve_participant_binary(
    executable: str,
    *,
    adapter_label: str,
) -> tuple[str, str]:
    """Resolve and capability-check one provider CLI before constructing argv."""
    contract = _PARTICIPANT_COMPATIBILITY_CONTRACTS[executable]
    found = resolve_agent_binary(executable)
    if not found:
        raise AcpxShadowRefusalError(_missing_binary_message(executable, adapter_label=adapter_label))
    resolved = Path(found).resolve()
    if not resolved.is_file():
        raise AcpxShadowRefusalError(f"{adapter_label}: resolved {executable} path {resolved} is not a file")
    observed, missing = _probe_participant_cli_compatibility(str(resolved), executable)
    if missing:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: resolved {executable} binary is incompatible with "
            f"{contract!r}; missing capabilities: {', '.join(missing)}; refusing to spawn",
            failure_code="cli_incompatible",
        )
    return str(resolved), observed


def _require_text_agent(*, adapter_label: str) -> str:
    """Return the project-owned text ACP server path, or fail closed."""
    if not _TEXT_AGENT_PATH.is_file():
        raise AcpxShadowRefusalError(f"{adapter_label}: required text-only ACP server missing at {_TEXT_AGENT_PATH}")
    try:
        observed = hashlib.sha256(_TEXT_AGENT_PATH.read_bytes()).hexdigest()
    except OSError as exc:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: unable to read text-only ACP server at {_TEXT_AGENT_PATH}: {exc}"
        ) from exc
    if observed != _TEXT_AGENT_SHA256:
        raise AcpxShadowRefusalError(
            f"{adapter_label}: text-only ACP server digest mismatch; refusing unreviewed confinement code"
        )
    return str(_TEXT_AGENT_PATH)


def _build_text_agent_command(
    *,
    adapter_label: str,
    provider: str,
    model: str,
    executable: str,
) -> tuple[str, str, str]:
    """Return shell-safe custom ACP command, binary, and version telemetry."""
    provider_binary, observed_version = _resolve_participant_binary(
        executable,
        adapter_label=adapter_label,
    )
    node_binary = str(_resolve_host_node_binary(adapter_label=adapter_label))
    node_path = Path(node_binary).resolve()
    if not node_path.is_file():
        raise AcpxShadowRefusalError(f"{adapter_label}: resolved node path {node_path} is not a file")
    sdk_entrypoint = validate_node_dependencies() / "node_modules/@agentclientprotocol/sdk/dist/v1/stable/acp.js"
    command = shlex.join(
        [
            str(node_path),
            _require_text_agent(adapter_label=adapter_label),
            "--sdk-url",
            sdk_entrypoint.as_uri(),
            "--provider",
            provider,
            "--model",
            model,
            "--binary",
            provider_binary,
        ]
    )
    return command, provider_binary, observed_version


class _AgentMessageAssembler:
    """Join ACP text chunks on the provider's own message boundary.

    Chunks with the same id, or with no id, concatenate. A changed
    ``messageId`` or ``streamStartMs`` starts a message. Empty messages are
    omitted so a tool-only update does not insert a blank line.
    """

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._chunks: list[str] = []
        self._current_id: str | None = None

    def add(self, text: str, message_id: str | None) -> None:
        if message_id is not None and self._current_id is not None and message_id != self._current_id:
            self._flush()
        if message_id is not None:
            self._current_id = message_id
        self._chunks.append(text)

    def _flush(self) -> None:
        if not self._chunks:
            return
        self._parts.append("".join(self._chunks))
        self._chunks = []

    def finish(self) -> str:
        self._flush()
        return "\n".join(part for part in self._parts if part)


def _acp_chunk_message_id(update: dict[str, Any], params: dict[str, Any]) -> str | None:
    """Return the provider message id for one ``agent_message_chunk``.

    ``messageId`` wins when it is a non-empty string. Otherwise Grok 1.0.46
    stamps the model-response boundary on ``params._meta.streamStartMs``.
    A missing id continues the current message. ``chunkId`` is not an id.
    """
    raw = update.get("messageId")
    if isinstance(raw, str) and raw:
        return raw
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    start = meta.get("streamStartMs")
    if isinstance(start, bool):
        return None
    if isinstance(start, int):
        return f"stream:{start}"
    if isinstance(start, str) and start:
        return f"stream:{start}"
    return None


class AcpxAdapter:
    """Codex ACP admits only a runner-owned, validated sealed review."""

    name: str = "acpx-codex-shadow"
    # Pin omitted requests too: the participant default is not routing policy.
    default_model = LiveDefault(partial(_acp_model, "codex"))
    supported_modes: frozenset[str] = frozenset({"read-only"})

    @_pin_settings()
    def build_invocation(
        self,
        *,
        prompt: str,
        mode: str,
        cwd: Path,
        model: str | None,
        task_id: str | None,
        session_id: str | None,
        tool_config: dict | None,
        effort: str | None = None,
    ) -> InvocationPlan:
        """Build the ``acpx codex exec`` invocation, or refuse before spawn.

        Refusal conditions (all raise ``AcpxShadowRefusalError``, a
        ``ValueError`` subclass), matching the approved Stage 0/1 contract's
        "reject before spawn" list:

        - the call is an ordinary ask, discussion leg or legacy shadow.
          Only ``acpx_transport=True`` with active runner-sealed provenance
          and a validated sealed review MCP configuration is admitted.
        - ``tool_config["target_agent"]`` names anything other than
          ``"codex"``.
        - ``tool_config`` carries any key outside ``_ALLOWED_TOOL_CONFIG_KEYS``.
        - ``session_id`` is not None (this seat never resumes a session).
        - ``mode`` is not ``"read-only"``.
        - ``cwd`` resolves to the protected primary checkout.
        - the resolved local binary is missing or lacks the exact ACPX
          command/flag surface used by this seat.
        - ``task_id``, ``tool_config["correlation_id"]``, or
          ``tool_config["idempotency_key"]`` is missing, blank, oversized, or
          contains characters outside the local-identifier charset (see
          ``_require_local_metadata_field``).

        ``task_id``, ``correlation_id``, and ``idempotency_key`` are local
        runtime metadata only: they are validated then stamped into
        ``InvocationPlan.metadata`` for this adapter's own bookkeeping. They
        are never turned into ACP protocol flags, never appear in ``cmd`` or
        ``stdin_payload``, and are never published to fleet-comms, dispatch
        authority, or review evidence.
        """
        from lu_machinery.review.model_catalog import codex_dispatch_models

        approved_models = codex_dispatch_models()
        if model is not None and model not in approved_models:
            raise AcpxShadowRefusalError(
                f"AcpxAdapter: model={model!r} rejected; approved models are {', '.join(sorted(approved_models))}"
            )
        if mode not in self.supported_modes:
            raise ValueError(
                f"AcpxAdapter: unsupported mode {mode!r}; only 'read-only' is permitted for the ACPX shadow seat"
            )

        tc = _require_shadow_tool_config(
            tool_config,
            adapter_label="AcpxAdapter",
            required_target="codex",
        )
        sealed_review_mcp_config = _validate_sealed_review_mcp_config(
            tc.get("sealed_review_mcp_config"),
            adapter_label="AcpxAdapter",
        )

        validated_task_id = _require_local_metadata_field("task_id", task_id)
        correlation_id = _require_local_metadata_field("correlation_id", tc.get("correlation_id"))
        idempotency_key = _require_local_metadata_field("idempotency_key", tc.get("idempotency_key"))

        if session_id is not None:
            raise AcpxShadowRefusalError(
                "AcpxAdapter: session_id must be None; the ACPX shadow seat is one-shot "
                "`exec` only and never resumes a named or persistent ACP session"
            )

        _require_non_primary_worktree(cwd, adapter_label="AcpxAdapter")
        if effort is not None:
            raise AcpxShadowRefusalError(
                "AcpxAdapter: supported effort values: default (omit --effort); "
                "the ACPX one-shot exec interface has no reasoning-effort flag"
            )
        # codex-acp's newSession puts CODEX_CONFIG under thread/start.config.
        # It cannot set the top-level isolatedDynamicTools field. Neither
        # read-only mode nor denying ACP permission requests removes tools.
        if sealed_review_mcp_config is None or tc.get("acpx_transport") is not True:
            raise AcpxShadowRefusalError(
                f"AcpxAdapter: ordinary Codex ACP refused because {ACPX_TEXT_ONLY_REFUSALS['codex']}",
                failure_code="acp_adapter_incompatible",
            )
        binary, acpx_version = _require_compatible_acpx_binary(
            adapter_label="AcpxAdapter",
            builtin_agent="codex",
        )

        cmd: list[str] = _confinement_prefix_argv(
            binary,
            cwd,
            sealed_review_mcp_config=sealed_review_mcp_config,
        )
        cmd.extend(["--model", model or self.default_model])
        codex_binary, codex_version = _require_codex_cli()
        if _ACPX_BINARY is None:
            cmd.extend(["--agent", _node_adapter_command("codex"), "exec", "-f", "-"])
        else:
            cmd.extend(["codex", "exec", "-f", "-"])

        metadata: dict[str, Any] = {
            "acpx_shadow": False,
            "acpx_transport": True,
            **_communication_metadata(),
            "acpx_cli_version": acpx_version,
            "acpx_cli_compatibility": ACPX_CLI_COMPATIBILITY_CONTRACT,
            "codex_cli_version": codex_version,
            "codex_cli_source": "installed",
            "task_id": validated_task_id,
            "correlation_id": correlation_id,
            "idempotency_key": idempotency_key,
        }
        return InvocationPlan(
            cmd=cmd,
            cwd=cwd,
            stdin_payload=prompt,
            output_file=None,
            # Non-secret selector for the existing Codex ChatGPT login. The
            # sanitizer allowlists only this literal route marker; no token is
            # read, stored, or forwarded by the controller.
            env_overrides=_acpx_runtime_env_overrides(
                {"ACPX_AUTH_CHAT_GPT": "1", "CODEX_PATH": codex_binary},
                adapter_label="AcpxAdapter",
            ),
            env_unsets=_ACP_NODE_ENV_UNSETS,
            liveness_paths=(),
            metadata=metadata,
        )

    def parse_response(
        self,
        *,
        stdout: str,
        stderr: str,
        returncode: int,
        output_file: Path | None,
        plan: InvocationPlan | None = None,
        call_start_time: float | None = None,
    ) -> ParseResult:
        """Parse the ``--format json --json-strict`` NDJSON stream.

        Fails closed (``ok=False``) on any of: no output at all, a line that
        isn't valid JSON, a line that doesn't look like a JSON-RPC message, a
        duplicate terminal (``result``/``error``) message for the same
        request-id *generation*, more than one terminal ``stopReason``
        response, a terminal ``error`` object, a stream that ends without
        ever reaching a terminal ``stopReason``, or
        ``stopReason == "cancelled"``, or a reply containing only tool-call
        markup instead of an answer. A fresh request (``method`` + ``id``,
        no ``result``/``error``) opens a new generation for that id, so an
        agent-originated ``session/request_permission`` that reuses ``0``/``1``
        cannot match the client's ``initialize``/``session/new`` receipts.
        Two terminals with no intervening request for that id are still a
        replay and name the request id (and method, when known). There is no
        best-effort partial-success path — see module docstring and the
        approved contract's "must fail closed" requirement — except the
        deny-all case where ACPX exits ``PERMISSION_DENIED`` (rc=5) after a
        completed non-cancelled ``stopReason``. The last valid
        ``usage_update`` token total is retained when ACPX exposes one;
        malformed token fields in such an update also fail closed.
        """
        _ = output_file, plan, call_start_time
        lines = [line for line in jsonl_lines(stdout) if line.strip()]

        if not lines:
            return self._closed(f"acpx exec produced no NDJSON output (rc={returncode})", stderr)

        events: list[dict[str, Any]] = []
        for index, line in enumerate(lines):
            try:
                event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
            except (json.JSONDecodeError, RecursionError) as exc:
                return self._closed(f"malformed NDJSON at line {index + 1}: {exc}", stderr)
            if not isinstance(event, dict) or not ({"method", "result", "error"} & event.keys()):
                return self._closed(f"unrecognized NDJSON schema at line {index + 1}", stderr)
            events.append(event)

        # Terminal receipts are scoped to a request-id *generation*. A later
        # request that reuses the same JSON-RPC id (agent permission RPCs
        # share the 0/1/2 space with initialize/session/new/session/prompt)
        # opens a new generation and must not match the prior receipt.
        terminal_generations: set[Any] = set()
        request_method_by_id: dict[Any, str] = {}
        duplicate_id: object | None = None
        messages = _AgentMessageAssembler()
        final_error: dict[str, Any] | None = None
        provider_failure = False
        final_stop_reason: object = _MISSING_STOP_REASON
        stop_reason_response_count = 0
        tokens: int | None = None
        tool_calls_by_id: dict[str, dict[str, Any]] = {}
        tool_call_order: list[str] = []

        for event in events:
            if "params" in event and not isinstance(event["params"], dict):
                return self._closed("unrecognized JSON-RPC params schema", stderr)

            if event.get("method") == "session/update":
                params = event.get("params")
                if not isinstance(params, dict):
                    return self._closed("unrecognized session/update params schema", stderr)
                update = params.get("update")
                if not isinstance(update, dict):
                    return self._closed("unrecognized session/update update schema", stderr)
                if update.get("sessionUpdate") == "session_info_update":
                    provider_failure = provider_failure or _acp_metadata_is_provider_failure(update)
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content")
                    if not isinstance(content, dict):
                        return self._closed("unrecognized agent_message_chunk content schema", stderr)
                    text = content.get("text")
                    if isinstance(text, str):
                        messages.add(text, _acp_chunk_message_id(update, params))
                elif update.get("sessionUpdate") == "usage_update":
                    usage_total, usage_error = _usage_total_from_update(update)
                    if usage_error is not None:
                        return self._closed(usage_error, stderr)
                    if usage_total is not None:
                        tokens = usage_total
                elif update.get("sessionUpdate") in {"tool_call", "tool_call_update"}:
                    tool_call_id = update.get("toolCallId")
                    if not isinstance(tool_call_id, str) or not tool_call_id:
                        return self._closed("unrecognized ACP toolCallId schema", stderr)
                    if tool_call_id not in tool_calls_by_id:
                        if len(tool_call_order) >= ACPX_TOOL_CALL_LIMIT:
                            return self._closed("ACPX tool-call trace exceeds bounded limit", stderr)
                        tool_call_order.append(tool_call_id)
                        tool_calls_by_id[tool_call_id] = {
                            "id": tool_call_id,
                            "name": "",
                            "title": "",
                            "arguments": {},
                            "result": None,
                            "status": "pending",
                        }
                    record = tool_calls_by_id[tool_call_id]
                    name = update.get("name")
                    if isinstance(name, str) and name:
                        record["name"] = name
                    title = update.get("title")
                    if isinstance(title, str) and title:
                        record["title"] = title
                    raw_input = update.get("rawInput")
                    if raw_input is not None:
                        if isinstance(raw_input, str):
                            try:
                                raw_input = json_depth.loads(raw_input, max_depth=_JSON_MAX_DEPTH)
                            except (json.JSONDecodeError, RecursionError):
                                raw_input = {"_raw": raw_input}
                        record["arguments"] = raw_input if isinstance(raw_input, dict) else {"_raw": raw_input}
                    status = update.get("status")
                    if isinstance(status, str) and status:
                        record["status"] = status
                    if "rawOutput" in update:
                        record["result"] = update.get("rawOutput")
                    elif "content" in update:
                        record["result"] = update.get("content")
                continue

            has_result = "result" in event
            has_error = "error" in event
            event_id = event.get("id")
            if not has_result and not has_error:
                # An echoed outgoing request (initialize, session/prompt, ...)
                # or an agent-originated request (session/request_permission).
                # A fresh request for an id supersedes any prior receipt.
                method = event.get("method")
                if _is_jsonrpc_id(event_id) and isinstance(method, str) and method:
                    request_method_by_id[event_id] = method
                    terminal_generations.discard(event_id)
                continue

            if has_result and not isinstance(event["result"], dict):
                return self._closed("unrecognized JSON-RPC result schema", stderr)
            if has_error and not isinstance(event["error"], dict):
                return self._closed("unrecognized JSON-RPC error schema", stderr)

            if event_id is not None:
                if not _is_jsonrpc_id(event_id):
                    return self._closed("unrecognized JSON-RPC response id schema", stderr)
                # Agent-internal replies can appear in ACPX's raw stream even
                # when no matching client request was sent. They are not a
                # terminal receipt for this one-shot prompt. Grok emits two
                # such successful skills-reload replies on some starts.
                if event_id not in request_method_by_id and has_result and "stopReason" not in event["result"]:
                    continue
                if event_id in terminal_generations:
                    duplicate_id = event_id
                terminal_generations.add(event_id)

            if has_error:
                final_error = event["error"]
            elif has_result:
                result = event["result"]
                if "stopReason" in result:
                    provider_failure = provider_failure or _acp_metadata_is_provider_failure(result)
                    final_stop_reason = result["stopReason"]
                    stop_reason_response_count += 1

        if duplicate_id is not None:
            return self._closed(
                _duplicate_replay_reason(
                    duplicate_id,
                    request_method_by_id.get(duplicate_id),
                ),
                stderr,
            )

        if stop_reason_response_count > 1:
            return self._closed("multiple terminal stopReason responses detected in one-shot exec stream", stderr)

        if final_error is not None:
            raw_data = final_error.get("data")
            data = raw_data if isinstance(raw_data, dict) else {}
            label = data.get("detailCode") or data.get("acpxCode") or "RUNTIME"
            if not isinstance(label, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", label):
                label = "RUNTIME"
            message = final_error.get("message")
            if not isinstance(message, str) or not message.strip():
                detail = data.get("message") or data.get("detail")
                message = next(
                    (value for value in (raw_data, detail) if isinstance(value, str) and value.strip()),
                    "acpx error",
                )
            if (
                label == "RUNTIME"
                and isinstance(message, str)
                and re.fullmatch(
                    r"Internal error: Reached maximum number of turns \([1-9][0-9]*\)",
                    message,
                )
            ):
                failure_code = "acp_turn_limit"
            else:
                failure_code = {
                    "AGENT_DISCONNECTED": "acp_agent_disconnected",
                    "AGENT_STARTUP_FAILED": "acp_agent_startup",
                    "AUTH_REQUIRED": "acp_auth_required",
                    "CLAUDE_ACP_SESSION_CREATE_TIMEOUT": "acp_session_create_timeout",
                    "PERMISSION_DENIED": "acp_permission_denied",
                    "PERMISSION_PROMPT_UNAVAILABLE": "acp_permission_unavailable",
                    "TIMEOUT": "timeout",
                }.get(label, "transport_error")
            rate_limited = _acp_error_is_rate_limited(final_error)
            if rate_limited:
                failure_code = "rate_limited"
            return self._closed(
                f"acpx {label}: {message}",
                stderr,
                failure_code=failure_code,
                rate_limited=rate_limited,
            )

        if provider_failure:
            return self._closed(
                "ACP provider reported a terminal failure in session metadata",
                stderr,
                failure_code="provider_error",
            )

        if final_stop_reason is _MISSING_STOP_REASON:
            return self._closed(f"acpx exec stream ended without a terminal response (rc={returncode})", stderr)

        if not isinstance(final_stop_reason, str) or final_stop_reason not in _STOP_REASONS:
            return self._closed(
                f"unrecognized terminal stopReason schema: {final_stop_reason!r}",
                stderr,
            )

        if final_stop_reason == _STOP_REASON_CANCELLED:
            return self._closed(
                "acpx prompt turn cancelled (stopReason=cancelled)",
                stderr,
                failure_code="transport_error",
            )

        # deny-all + --non-interactive-permissions fail: ACPX exits 5 when
        # the agent requested a permission and none were approved. That is
        # expected confinement, not a crashed prompt. A completed
        # non-cancelled turn is the recovery path — no session-store surgery.
        if returncode != 0 and not (
            returncode == ACPX_EXIT_PERMISSION_DENIED and final_stop_reason != _STOP_REASON_CANCELLED
        ):
            return self._closed(
                f"acpx exec exited rc={returncode} despite stopReason={final_stop_reason!r}",
                stderr,
                failure_code="transport_error",
            )

        response = messages.finish()
        response_bytes = len(response.encode("utf-8"))
        if response_bytes > ACPX_PARSED_RESPONSE_LIMIT_BYTES:
            return self._closed(
                "parsed ACP response exceeds "
                f"{ACPX_PARSED_RESPONSE_LIMIT_BYTES}-byte content limit "
                f"(observed={response_bytes})",
                stderr,
                failure_code="protocol_output_limit",
            )

        if _is_tool_call_only_reply(response):
            return self._closed(
                "ACP reply contains only tool-call markup, without an answer",
                stderr,
                failure_code="result_invalid",
            )

        normalized_tool_calls: list[dict[str, Any]] = []
        for tool_call_id in tool_call_order:
            record = tool_calls_by_id[tool_call_id]
            arguments = record.get("arguments")
            if (
                isinstance(arguments, dict)
                and arguments.get("variant") == "UseTool"
                and isinstance(arguments.get("tool_name"), str)
                and arguments["tool_name"]
                and isinstance(arguments.get("tool_input"), dict)
            ):
                # Grok emits a generic ``use_tool`` ACP call whose raw input
                # contains the actual MCP operation. Normalize that wrapper
                # into the same trace shape produced by direct ACP tools so
                # sealed-evidence coverage remains provider-neutral.
                record = {
                    **record,
                    "name": arguments["tool_name"],
                    "arguments": arguments["tool_input"],
                    "result": _normalize_grok_sealed_result(
                        record.get("result"),
                        tool_name=arguments["tool_name"],
                    ),
                }
            normalized_tool_calls.append(record)

        return ParseResult(
            ok=True,
            response=response,
            stderr_excerpt=None,
            rate_limited=False,
            session_id=None,
            tokens=tokens,
            tool_calls=normalized_tool_calls,
        )

    @staticmethod
    def _closed(
        reason: str,
        stderr: str,
        *,
        failure_code: str = "result_invalid",
        rate_limited: bool = False,
    ) -> ParseResult:
        """Build a fail-closed ``ParseResult`` with a bounded stderr excerpt."""
        tail = (stderr or "").strip()
        excerpt = reason if not tail else f"{reason}\n[acpx stderr]\n{tail}"
        return ParseResult(
            ok=False,
            response="",
            stderr_excerpt=excerpt[:500],
            rate_limited=rate_limited,
            session_id=None,
            tokens=None,
            tool_calls=[],
            failure_code=failure_code,
        )

    def liveness_signal_paths(self, plan: InvocationPlan) -> tuple[Path, ...]:
        """No fallback liveness files — acpx streams NDJSON directly to stdout.

        Unlike Codex's ``-o <file>`` or Gemini's session file, ACPX's
        ``--format json`` writes every protocol event to stdout as it
        happens, so the runner's stdout streaming watchdog is a complete
        liveness signal on its own.
        """
        _ = plan
        return ()


class _AcpxDiscussionAdapter:
    """Shared implementation for one fixed ACPX discussion seat.

    A subclass either names one ACPX built-in or returns one reviewed custom
    ACP command. Callers cannot choose a participant, permissions, session,
    or pinned model through this base class.
    """

    name: str
    target_agent: str
    fixed_model: str | None = None
    allowed_models: frozenset[str] = frozenset()
    acpx_model: str | None = None
    fixed_effort: str | None = None
    forward_model_to_acpx: bool = True
    auth_env: str | None = None
    auth_policy: str = "fail"
    default_model: str = "acpx-built-in-default"
    supported_modes: frozenset[str] = frozenset({"read-only"})
    sealed_review_tool_names: tuple[str, ...] = _SEALED_REVIEW_TOOL_NAMES
    # ACP session mode set before the prompt; None keeps the participant's own.
    session_mode: str | None = None
    # Text put before every prompt, for a participant that reads commands from its start.
    prompt_head: str = ""

    def _custom_agent_command(self, cwd: Path) -> tuple[str, dict[str, Any]] | None:
        _ = cwd
        return None

    def _env_overrides(
        self,
        *,
        sealed_review_mcp_config: str | None = None,
    ) -> dict[str, str]:
        _ = sealed_review_mcp_config
        seat = {} if self.auth_env is None else {self.auth_env: "1"}
        return _acpx_runtime_env_overrides(seat, adapter_label=type(self).__name__)

    def _env_unsets(self) -> tuple[str, ...]:
        return _ACP_NODE_ENV_UNSETS

    def _extra_metadata(self) -> dict[str, Any]:
        return {}

    def _participant_runtime_metadata(self, acpx_binary: str) -> dict[str, str]:
        _ = acpx_binary
        return {}

    def _max_turns(self, sealed_review_mcp_config: str | None) -> int:
        return ACPX_DEFAULT_MAX_TURNS if sealed_review_mcp_config is not None else ACPX_ORDINARY_ASK_MAX_TURNS

    def _system_prompt(self, sealed_review_mcp_config: str | None) -> str | None:
        _ = sealed_review_mcp_config
        return None

    @_pin_settings()
    def build_invocation(
        self,
        *,
        prompt: str,
        mode: str,
        cwd: Path,
        model: str | None,
        task_id: str | None,
        session_id: str | None,
        tool_config: dict | None,
        effort: str | None = None,
    ) -> InvocationPlan:
        if mode not in self.supported_modes:
            raise ValueError(f"{type(self).__name__}: unsupported mode {mode!r}; only 'read-only' is permitted")
        tc = _require_active_discussion_tool_config(
            tool_config,
            adapter_label=type(self).__name__,
            required_target=self.target_agent,
        )
        sealed_review_mcp_config = _validate_sealed_review_mcp_config(
            tc.get("sealed_review_mcp_config"),
            adapter_label=type(self).__name__,
        )
        if self.fixed_model is not None and model not in {None, self.fixed_model}:
            raise AcpxShadowRefusalError(
                f"{type(self).__name__}: model={model!r} rejected; caller may only pass None or {self.fixed_model!r}"
            )
        if self.name == "acpx-cursor-shadow":
            from lu_machinery.review.model_catalog import ModelCatalogError, apply_cursor_model_pins

            try:
                model = apply_cursor_model_pins(model or self.default_model)
            except ModelCatalogError as exc:
                raise AcpxShadowRefusalError(f"{type(self).__name__}: {exc}") from exc
        if self.allowed_models and model is not None and model not in self.allowed_models:
            raise AcpxShadowRefusalError(
                f"{type(self).__name__}: model={model!r} rejected; allowed pins are {sorted(self.allowed_models)!r}"
            )
        if sealed_review_mcp_config is None and self.target_agent in ACPX_TEXT_ONLY_REFUSALS:
            raise AcpxShadowRefusalError(
                f"{type(self).__name__}: text-only talk with {self.target_agent} refused because "
                f"{ACPX_TEXT_ONLY_REFUSALS[self.target_agent]}; use a read-only dispatch instead",
                failure_code="acp_adapter_incompatible",
            )
        if self.fixed_effort is not None and effort not in {None, self.fixed_effort}:
            raise AcpxShadowRefusalError(
                f"{type(self).__name__}: effort={effort!r} rejected; caller may only pass None or {self.fixed_effort!r}"
            )
        if session_id is not None:
            raise AcpxShadowRefusalError(
                f"{type(self).__name__}: session_id must be None; this seat is one-shot `exec` only"
            )
        validated_task_id = _require_local_metadata_field("task_id", task_id, adapter_label=type(self).__name__)
        correlation_id = _require_local_metadata_field(
            "correlation_id", tc.get("correlation_id"), adapter_label=type(self).__name__
        )
        idempotency_key = _require_local_metadata_field(
            "idempotency_key", tc.get("idempotency_key"), adapter_label=type(self).__name__
        )
        _require_non_primary_worktree(cwd, adapter_label=type(self).__name__)
        if _ACPX_BINARY is None:
            validate_node_dependencies()
        custom_agent = self._custom_agent_command(cwd)
        builtin_agent = self.target_agent if custom_agent is None else None
        binary, acpx_version = _require_compatible_acpx_binary(
            adapter_label=type(self).__name__,
            builtin_agent=builtin_agent,
        )
        participant_runtime_metadata = self._participant_runtime_metadata(binary)
        cmd = _confinement_prefix_argv(
            binary,
            cwd,
            sealed_review_mcp_config=sealed_review_mcp_config,
            sealed_review_tool_names=self.sealed_review_tool_names,
            max_turns=self._max_turns(sealed_review_mcp_config),
            auth_policy=self.auth_policy,
        )
        system_prompt = self._system_prompt(sealed_review_mcp_config)
        if system_prompt is not None:
            cmd.extend(["--system-prompt", system_prompt])
        cursor_acp_executed: str | None = None
        if self.fixed_model is not None and self.forward_model_to_acpx:
            cmd.extend(["--model", self.acpx_model or self.fixed_model])
        elif self.allowed_models:
            cmd_model = model or self.default_model
            if self.name == "acpx-cursor-shadow":
                executed = CURSOR_ACP_ARGV_MODELS.get(cmd_model)
                if executed is not None:
                    cursor_acp_executed = executed
                    cmd_model = executed
            cmd.extend(["--model", cmd_model])
        # ACPX sends session/set_config_option before the prompt and fails the
        # exec when the agent rejects it.
        exec_args = ["exec"]
        if self.session_mode is not None:
            exec_args.extend(["--config-option", f"mode={self.session_mode}"])
        exec_args.extend(["-f", "-"])
        if custom_agent is None:
            if self.target_agent in {"claude", "codex"} and _ACPX_BINARY is None:
                cmd.extend(["--agent", _node_adapter_command(self.target_agent), *exec_args])
            else:
                cmd.extend([self.target_agent, *exec_args])
            custom_metadata: dict[str, Any] = {}
        else:
            custom_command, custom_metadata = custom_agent
            cmd.extend(["--agent", custom_command, *exec_args])
        metadata: dict[str, Any] = {
            "acpx_discussion": True,
            "acpx_cli_version": acpx_version,
            "acpx_cli_compatibility": ACPX_CLI_COMPATIBILITY_CONTRACT,
            "target_agent": self.target_agent,
            "task_id": validated_task_id,
            "correlation_id": correlation_id,
            "idempotency_key": idempotency_key,
        }
        if tc.get("acpx_transport") is True:
            metadata["acpx_discussion"] = False
            metadata["acpx_transport"] = True
        if self.fixed_model is not None:
            metadata["model"] = self.fixed_model
        elif self.allowed_models:
            if cursor_acp_executed is not None:
                metadata["model"] = cursor_acp_executed
                metadata["fast"] = True
            else:
                metadata["model"] = model or self.default_model
        if self.fixed_effort is not None:
            metadata["effort"] = self.fixed_effort
        if self.session_mode is not None:
            metadata["session_mode"] = self.session_mode
        metadata.update(custom_metadata)
        metadata.update(participant_runtime_metadata)
        if sealed_review_mcp_config is not None:
            metadata["tool_policy"] = "sealed-review-only"
        metadata.update(self._extra_metadata())
        if tc.get("acpx_transport") is True:
            # Keep the runner-sealed transport fields authoritative even if a
            # future adapter adds diagnostic metadata with a colliding key.
            metadata.update(_communication_metadata())
        if effort is not None and self.fixed_effort is None:
            _logger.debug("ACPX adapter effort has no ACPX flag equivalent; ignoring")

        return InvocationPlan(
            cmd=cmd,
            cwd=cwd,
            stdin_payload=self.prompt_head + prompt,
            output_file=None,
            env_overrides=self._env_overrides(
                sealed_review_mcp_config=sealed_review_mcp_config,
            ),
            env_unsets=self._env_unsets(),
            liveness_paths=(),
            metadata=metadata,
        )

    def parse_response(self, **kwargs: Any) -> ParseResult:
        """Reuse the established fail-closed ACPX NDJSON parser."""
        return AcpxAdapter().parse_response(**kwargs)

    def liveness_signal_paths(self, plan: InvocationPlan) -> tuple[Path, ...]:
        _ = plan
        return ()


class AcpxClaudeShadowAdapter(_AcpxDiscussionAdapter):
    name = "acpx-claude-shadow"
    target_agent = "claude"
    allowed_models = LiveDefault(partial(_acp_allowed_models, "claude"))
    default_model = LiveDefault(partial(_acp_model, "claude"))
    fixed_effort = LiveDefault(partial(_acp_effort, "claude"))
    # Manual: every tool needs an ACP permission request, which --deny-all
    # refuses. Since 0.101.0 the adapter starts in Auto when settings name no
    # defaultMode, and Auto approves tools without asking.
    session_mode = "default"
    sealed_review_tool_names = _CLAUDE_SEALED_REVIEW_TOOL_NAMES

    def _max_turns(self, sealed_review_mcp_config: str | None) -> int:
        if sealed_review_mcp_config is None:
            return ACPX_ORDINARY_ASK_MAX_TURNS
        return _claude_sealed_review_max_turns(sealed_review_mcp_config)

    def _system_prompt(self, sealed_review_mcp_config: str | None) -> str | None:
        if sealed_review_mcp_config is None:
            return None
        return _CLAUDE_SEALED_REVIEW_SYSTEM_PROMPT

    def _participant_runtime_metadata(self, acpx_binary: str) -> dict[str, str]:
        return _require_local_claude_acp_adapter(
            acpx_binary,
            adapter_label=type(self).__name__,
        )

    @_pin_settings()
    def build_invocation(
        self,
        *,
        prompt: str,
        mode: str,
        cwd: Path,
        model: str | None,
        task_id: str | None,
        session_id: str | None,
        tool_config: dict | None,
        effort: str | None = None,
    ) -> InvocationPlan:
        """Pin the host Claude Code and its effort for this launch (#10500).

        The explicit launch env wins over any inherited or caller value, in
        ordinary and sealed-review launches alike. The headless background
        denies are enforced by the launcher's ``--disallowedTools`` flag, not by
        ACPX permissions: ``--deny-all`` never covers tools that run without
        asking (Monitor, ScheduleWakeup).
        """
        plan = super().build_invocation(
            prompt=prompt,
            mode=mode,
            cwd=cwd,
            model=model,
            task_id=task_id,
            session_id=session_id,
            tool_config=tool_config,
            effort=effort,
        )
        from .claude import HEADLESS_BACKGROUND_ENV

        adapter_label = type(self).__name__
        launcher = _require_claude_acp_launcher(adapter_label=adapter_label)
        try:
            host = _require_host_claude_code(model=plan.metadata.get("model"), adapter_label=adapter_label)
            if Path(launcher).resolve() == Path(host["claude_code_executable"]):
                raise ClaudeCodeExecutableRefusal(
                    f"{adapter_label}: host Claude Code resolves to the ACP launcher itself",
                    reason="untrusted_path",
                )
        except BaseException:
            # A copy left in place is logged by its outcome; the refusal stands.
            _remove_claude_acp_launcher_copy(launcher, adapter_label=adapter_label)
            raise
        return replace(
            plan,
            env_overrides={
                **plan.env_overrides,
                # One-shot exec ends with the turn: no background work or advisor (#9690, #10083).
                **HEADLESS_BACKGROUND_ENV,
                **_CLAUDE_ACP_BACKGROUND_TOOL_ENV,
                CLAUDE_CODE_EXECUTABLE_ENV: launcher,
                CLAUDE_ACP_HOST_ENV: host["claude_code_executable"],
                CLAUDE_ACP_HOST_IDENTITY_ENV: host["claude_code_launch_identity"],
                CLAUDE_CODE_EFFORT_ENV: self.fixed_effort,
                # Always set, so an inherited value cannot give a text-only ask its tools back.
                CLAUDE_ACP_SEALED_REVIEW_ENV: "1" if plan.metadata.get("tool_policy") == "sealed-review-only" else "0",
            },
            metadata={**plan.metadata, **host, "claude_code_launcher": launcher},
        )

    def parse_response(self, **kwargs: Any) -> ParseResult:
        """Parse with host paths redacted from the raw streams, attest the child, then remove the copy."""
        plan = kwargs.get("plan")
        metadata = getattr(plan, "metadata", None)
        if isinstance(metadata, dict):
            for stream in ("stdout", "stderr"):
                if isinstance(kwargs.get(stream), str):
                    kwargs[stream] = _redact_claude_acp_paths(kwargs[stream], metadata)
        parsed = _attest_claude_code_child(
            super().parse_response(**kwargs),
            plan=plan,
            stdout=kwargs.get("stdout") or "",
        )
        return _release_claude_acp_launcher_copy(parsed, plan=plan)

    def cleanup_invocation(self, plan: InvocationPlan) -> None:
        """Release this launch's private launcher copy on runner paths that never parsed a result.

        A no-op once a cleanup outcome is recorded: each launch is released
        once, and the parse-time outcome is the one the receipt reports.
        Spawn failures, timeouts and cancellations reach this path.
        """
        if "claude_code_launcher_cleanup" in plan.metadata or not isinstance(
            plan.metadata.get("claude_code_launcher"), str
        ):
            return
        plan.metadata["claude_code_launcher_cleanup"] = _release_claude_acp_launcher(
            plan.metadata["claude_code_launcher"], adapter_label=type(self).__name__
        )


class AcpxCursorShadowAdapter(_AcpxDiscussionAdapter):
    name = "acpx-cursor-shadow"
    target_agent = "cursor"
    allowed_models = LiveDefault(partial(_acp_allowed_models, "cursor"))
    default_model = LiveDefault(partial(_acp_model, "cursor"))
    # Cursor's ACP authenticate(cursor_login) can wait indefinitely on an
    # interactive login. The child receives the existing API key instead.
    auth_policy = "skip"

    def _env_overrides(
        self,
        *,
        sealed_review_mcp_config: str | None = None,
    ) -> dict[str, str]:
        overrides = super()._env_overrides(sealed_review_mcp_config=sealed_review_mcp_config)
        if not os.environ.get("CURSOR_API_KEY", "").strip():
            file_key = _load_cursor_api_key_from_env_file()
            if file_key:
                overrides["CURSOR_API_KEY"] = file_key
        return overrides


class AcpxPoolShadowAdapter(_AcpxDiscussionAdapter):
    name = "acpx-pool-shadow"
    target_agent = "pool"


class AcpxAgyShadowAdapter(_AcpxDiscussionAdapter):
    """Text-only AGY/Gemini-family ACP participant (#6158)."""

    name = "acpx-agy-shadow"
    target_agent = "agy"
    fixed_model = LiveDefault(partial(_acp_model, "agy"))
    default_model = fixed_model
    fixed_effort = LiveDefault(partial(_acp_effort, "agy"))
    forward_model_to_acpx = False

    def _custom_agent_command(self, cwd: Path) -> tuple[str, dict[str, Any]]:
        _ = cwd
        from lu_machinery.agent_runtime.agy_accounts import default_state_projected

        if default_state_projected():
            # Inside AGY account b's write projection the user's AGY login is b's; the bridge stays on account a.
            raise AcpxShadowRefusalError(f"{type(self).__name__}: agy_account_projected_state")
        command, _binary, version = _build_text_agent_command(
            adapter_label=type(self).__name__,
            provider="agy",
            model=self.fixed_model,
            executable="agy",
        )
        return command, {
            "provider_cli": "agy",
            "provider_cli_version": version,
            "provider_cli_compatibility": AGY_CLI_COMPATIBILITY_CONTRACT,
            "text_only_adapter": True,
        }


class AcpxGlmShadowAdapter(_AcpxDiscussionAdapter):
    """Native OpenCode ACP participant pinned to the Z.AI GLM subscription."""

    name = "acpx-glm-shadow"
    target_agent = "glm"
    fixed_model = LiveDefault(partial(_acp_model, "glm"))
    acpx_model = LiveDefault(partial(_acp_wire_model, "glm"))
    default_model = fixed_model
    prompt_head = _OPENCODE_PROMPT_HEAD
    fixed_effort = LiveDefault(partial(_acp_effort, "glm"))

    def _custom_agent_command(self, cwd: Path) -> tuple[str, dict[str, Any]]:
        _ = cwd
        assert_glm_egress_allowed(type(self).__name__)
        binary, version = _resolve_participant_binary(
            "opencode",
            adapter_label=type(self).__name__,
        )
        return shlex.join([binary, "acp", "--pure"]), {
            "provider_cli": "opencode",
            "provider_cli_version": version,
            "provider_cli_compatibility": OPENCODE_CLI_COMPATIBILITY_CONTRACT,
            "provider_route": self.acpx_model,
            "tool_policy": "deny-all",
        }

    def _env_overrides(
        self,
        *,
        sealed_review_mcp_config: str | None = None,
    ) -> dict[str, str]:
        return _acpx_runtime_env_overrides(
            {
                GLM_AUTH_OPENCODE_LOGIN_ENV: "1",
                **(
                    {"OPENCODE_CONFIG_CONTENT": _OPENCODE_SEALED_REVIEW_CONFIG}
                    if sealed_review_mcp_config is not None
                    else _opencode_text_only_env()
                ),
            },
            adapter_label=type(self).__name__,
        )


class AcpxGemmaShadowAdapter(_AcpxDiscussionAdapter):
    """Native OpenCode ACP participant pinned to the $0 AIS-direct Gemma seat.

    Same confined shape as the GLM seat (``opencode acp --pure`` with the
    deny-all OpenCode config, which keeps the chat-only model toolless), but
    the google-ais provider is Western-hosted, so no egress guard applies
    (#6805). The catalog id doubles as the invocation id — there is no
    separate ``acpx_model``.
    """

    name = "acpx-gemma-shadow"
    target_agent = "gemma"
    fixed_model = LiveDefault(partial(_acp_model, "gemma"))
    default_model = fixed_model
    prompt_head = _OPENCODE_PROMPT_HEAD

    def _custom_agent_command(self, cwd: Path) -> tuple[str, dict[str, Any]]:
        _ = cwd
        binary, version = _resolve_participant_binary(
            "opencode",
            adapter_label=type(self).__name__,
        )
        return shlex.join([binary, "acp", "--pure"]), {
            "provider_cli": "opencode",
            "provider_cli_version": version,
            "provider_cli_compatibility": OPENCODE_CLI_COMPATIBILITY_CONTRACT,
            "provider_route": self.fixed_model,
            "tool_policy": "deny-all",
        }

    def _env_overrides(
        self,
        *,
        sealed_review_mcp_config: str | None = None,
    ) -> dict[str, str]:
        _ = sealed_review_mcp_config
        return _acpx_runtime_env_overrides(
            {
                GLM_AUTH_OPENCODE_LOGIN_ENV: "1",
                **_opencode_text_only_env(),
            },
            adapter_label=type(self).__name__,
        )


class AcpxDeepSeekShadowAdapter(_AcpxDiscussionAdapter):
    """Native OpenCode ACP participant pinned to first-party DeepSeek (#6805).

    Same confined shape as the GLM seat (``opencode acp --pure`` with the
    deny-all OpenCode config). The documented standing route is first-party
    ``deepseek/deepseek-flash --variant high`` via opencode.
    First-party DeepSeek is China-hosted, so CI runs are refused — same
    guard as the dispatch adapter.
    """

    name = "acpx-deepseek-shadow"
    target_agent = "deepseek"
    fixed_model = LiveDefault(partial(_acp_model, "deepseek"))
    acpx_model = LiveDefault(partial(_acp_wire_model, "deepseek"))
    default_model = fixed_model
    prompt_head = _OPENCODE_PROMPT_HEAD
    fixed_effort = LiveDefault(partial(_acp_effort, "deepseek"))

    def _custom_agent_command(self, cwd: Path) -> tuple[str, dict[str, Any]]:
        _ = cwd
        if is_deepseek_first_party_forbidden_in_ci("deepseek", self.acpx_model):
            raise AcpxShadowRefusalError(
                deepseek_first_party_error(
                    provider="deepseek",
                    model=self.acpx_model,
                    source=type(self).__name__,
                )
            )
        binary, version = _resolve_participant_binary(
            "opencode",
            adapter_label=type(self).__name__,
        )
        return shlex.join([binary, "acp", "--pure"]), {
            "provider_cli": "opencode",
            "provider_cli_version": version,
            "provider_cli_compatibility": OPENCODE_CLI_COMPATIBILITY_CONTRACT,
            "provider_route": self.acpx_model,
            "tool_policy": "deny-all",
        }

    def _env_overrides(
        self,
        *,
        sealed_review_mcp_config: str | None = None,
    ) -> dict[str, str]:
        return _acpx_runtime_env_overrides(
            {
                GLM_AUTH_OPENCODE_LOGIN_ENV: "1",
                **(
                    {"OPENCODE_CONFIG_CONTENT": _OPENCODE_SEALED_REVIEW_CONFIG}
                    if sealed_review_mcp_config is not None
                    else _opencode_text_only_env()
                ),
            },
            adapter_label=type(self).__name__,
        )


class AcpxGrokShadowAdapter:
    """Adapter for a fixed Grok Build ACP participant via ACPX (#6043).

    Separate public class from :class:`AcpxAdapter` — not a generic
    caller-selectable multipurpose adapter. Canonical seat name is
    ``acpx-grok-shadow``; fixed per-call target is ``target_agent="grok"``.

    Builds one confined shape only:

    - project-local, compatibility-probed ``acpx``
    - custom ``--agent`` command from the absolute installed Grok binary after
      a fail-closed capability probe, never the built-in ``grok-build`` name
    - exact hash-pinned project profile with no tools plus an explicit
      write/shell/subagent/web/MCP/memory denylist
    - fixed model/effort ``grok-4.7`` / ``high`` inside that agent command
    - ``ACPX_AUTH_CACHED_TOKEN=1`` under ``--auth-policy fail``, with ambient
      XAI API-key auth selectors scrubbed
    - one-shot ``exec``, no session, deny-all / no-fs / no-terminal
    """

    name: str = "acpx-grok-shadow"
    # Fixed effective model baked into the --agent command. Telemetry must
    # report this value; callers may only pass None or the same string.
    default_model = LiveDefault(partial(_acp_model, "grok"))
    supported_modes: frozenset[str] = frozenset({"read-only"})

    @_pin_settings()
    def build_invocation(
        self,
        *,
        prompt: str,
        mode: str,
        cwd: Path,
        model: str | None,
        task_id: str | None,
        session_id: str | None,
        tool_config: dict | None,
        effort: str | None = None,
    ) -> InvocationPlan:
        """Build the confined Grok ACPX shadow invocation, or refuse before spawn.

        Refusal conditions (all raise :class:`AcpxShadowRefusalError` unless
        noted), matching the approved #6043 contract:

        - ``mode`` is not ``"read-only"`` (plain ``ValueError``)
        - the legacy shadow marker lacks ``LU_ACPX_TRANSPORT=shadow``, or the
          normal marker lacks active runner-sealed ACP provenance
        - missing ``acpx_shadow=True`` legacy marker or ``acpx_transport=True``
          normal marker, or unsupported ``tool_config`` keys
        - ``target_agent`` is not ``"grok"``
        - ``session_id`` is not None
        - ``cwd`` is the protected primary checkout
        - project-local acpx missing or lacking the required command surface
        - Grok binary missing or lacking the required command/flag surface
        - no-tool profile missing or changed from its reviewed digest
        - caller ``model`` is not ``None`` or ``grok-4.7``
        - caller ``effort`` is not ``None`` or ``high``
        - missing/blank/oversized/unsafe local metadata fields
        """
        if mode not in self.supported_modes:
            raise ValueError(
                f"AcpxGrokShadowAdapter: unsupported mode {mode!r}; only 'read-only' "
                "is permitted for the ACPX shadow seat"
            )

        tc = _require_shadow_tool_config(
            tool_config,
            adapter_label="AcpxGrokShadowAdapter",
            required_target="grok",
        )
        sealed_review_mcp_config = _validate_sealed_review_mcp_config(
            tc.get("sealed_review_mcp_config"),
            adapter_label="AcpxGrokShadowAdapter",
        )

        pinned_model = self.default_model
        pinned_effort = _acp_effort("grok")
        if model is not None and model != pinned_model:
            raise AcpxShadowRefusalError(
                f"AcpxGrokShadowAdapter: model={model!r} rejected; caller may only pass "
                f"None or {pinned_model!r} (effective model is always {pinned_model!r})"
            )
        if effort is not None and effort != pinned_effort:
            raise AcpxShadowRefusalError(
                f"AcpxGrokShadowAdapter: effort={effort!r} rejected; caller may only pass "
                f"None or {pinned_effort!r} (effective effort is always {pinned_effort!r})"
            )

        validated_task_id = _require_local_metadata_field("task_id", task_id, adapter_label="AcpxGrokShadowAdapter")
        correlation_id = _require_local_metadata_field(
            "correlation_id",
            tc.get("correlation_id"),
            adapter_label="AcpxGrokShadowAdapter",
        )
        idempotency_key = _require_local_metadata_field(
            "idempotency_key",
            tc.get("idempotency_key"),
            adapter_label="AcpxGrokShadowAdapter",
        )

        if session_id is not None:
            raise AcpxShadowRefusalError(
                "AcpxGrokShadowAdapter: session_id must be None; the ACPX shadow seat is "
                "one-shot `exec` only and never resumes a named or persistent ACP session"
            )

        _require_non_primary_worktree(cwd, adapter_label="AcpxGrokShadowAdapter")
        acpx_binary, acpx_version = _require_compatible_acpx_binary(
            adapter_label="AcpxGrokShadowAdapter",
            builtin_agent=None,
        )

        grok_binary = _resolve_grok_binary()
        observed_grok, missing_capabilities = _probe_grok_cli_compatibility(grok_binary)
        if missing_capabilities:
            raise AcpxShadowRefusalError(
                "AcpxGrokShadowAdapter: resolved grok binary is incompatible with "
                f"{GROK_CLI_COMPATIBILITY_CONTRACT!r}; missing capabilities: "
                f"{', '.join(missing_capabilities)}; refusing to spawn"
            )

        sealed_review = sealed_review_mcp_config is not None
        profile_path = _require_grok_profile(sealed_review=sealed_review)
        profile_sha256 = _GROK_SEALED_REVIEW_PROFILE_SHA256 if sealed_review else _GROK_PROFILE_SHA256
        agent_command = _build_grok_agent_command(grok_binary, profile_path)
        max_turns = ACPX_DEFAULT_MAX_TURNS if sealed_review_mcp_config is not None else ACPX_ORDINARY_ASK_MAX_TURNS
        cmd: list[str] = _confinement_prefix_argv(
            acpx_binary,
            cwd,
            sealed_review_mcp_config=sealed_review_mcp_config,
            max_turns=max_turns,
        )
        # --agent is a single shell-safe command string. Do not combine with a
        # positional agent token (acpx grammar), and never emit built-in
        # "grok-build".
        cmd.extend(["--agent", agent_command, "exec", "-f", "-"])

        metadata: dict[str, Any] = {
            "acpx_shadow": tc.get("acpx_transport") is not True,
            "acpx_cli_version": acpx_version,
            "acpx_cli_compatibility": ACPX_CLI_COMPATIBILITY_CONTRACT,
            "grok_cli_version": observed_grok,
            "grok_cli_compatibility": GROK_CLI_COMPATIBILITY_CONTRACT,
            "grok_profile_sha256": profile_sha256,
            "target_agent": "grok",
            # Effective values are fixed; never fabricate caller-supplied
            # alternatives in telemetry.
            "model": pinned_model,
            "effort": pinned_effort,
            "task_id": validated_task_id,
            "correlation_id": correlation_id,
            "idempotency_key": idempotency_key,
        }
        if tc.get("acpx_transport") is True:
            metadata["acpx_transport"] = True
            metadata.update(_communication_metadata())
        if sealed_review:
            metadata["tool_policy"] = "sealed-review-only"

        return InvocationPlan(
            cmd=cmd,
            cwd=cwd,
            stdin_payload=prompt,
            output_file=None,
            env_overrides=_acpx_runtime_env_overrides(
                {GROK_AUTH_CACHED_TOKEN_ENV: "1"},
                adapter_label="AcpxGrokShadowAdapter",
            ),
            env_unsets=(*_GROK_XAI_API_KEY_ENV_UNSETS, *_ACP_NODE_ENV_UNSETS),
            liveness_paths=(),
            metadata=metadata,
        )

    def parse_response(
        self,
        *,
        stdout: str,
        stderr: str,
        returncode: int,
        output_file: Path | None,
        plan: InvocationPlan | None = None,
        call_start_time: float | None = None,
    ) -> ParseResult:
        """Parse ACPX NDJSON using the same fail-closed Codex shadow parser."""
        return AcpxAdapter().parse_response(
            stdout=stdout,
            stderr=stderr,
            returncode=returncode,
            output_file=output_file,
            plan=plan,
            call_start_time=call_start_time,
        )

    def liveness_signal_paths(self, plan: InvocationPlan) -> tuple[Path, ...]:
        """No fallback liveness files — acpx streams NDJSON directly to stdout."""
        _ = plan
        return ()
