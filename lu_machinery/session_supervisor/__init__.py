"""Common harness-owned supervisor library for fenced session-stream leases.

This is the PR-I contract surface.  Launchers own process creation; this module
opens or resumes a driver lease before that creation and renders the bounded
bootstrap capsule the launcher passes to the harness.  It intentionally does
not put lease actions in the capsule or allow workers to receive lease state.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import sys
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # run as a file: put the repository root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "lu_machinery.session_supervisor"

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir, write_unit
from lu_machinery.session_streams.db import SessionStreamDatabase, SessionStreamDatabaseError
from lu_machinery.session_streams.handoff import diagnose_handoff, remote_lease_reason
from lu_machinery.session_streams.hooks import clean_exit_hook, lease_from_environment
from lu_machinery.session_streams.model import (
    EntryType,
    Lease,
    LeaseHolder,
    StreamDigest,
    canonical_json,
    entry_as_dict,
    parse_timestamp,
    sha256_text,
)
from lu_machinery.session_streams.store import (
    TURN_HOLDER_HARNESS,
    LifecycleError,
    SessionStreamError,
    SessionStreamStore,
)

from .remote import RemoteEpicClient, RemoteLeaseLostError, RemoteSupervisorError, lease_digest

CAPSULE_SCHEMA = "session-supervisor-bootstrap.v1"
LEASE_ENV_PREFIX = "SESSION_STREAM_"
_WORKER_ENV_SECRET_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PAT", "_AUTH")


class SupervisorError(ValueError):
    """A launch request violates the common supervisor contract."""


# The two admitted ``lu-start-cto`` templates, by the SHA-256 of their normalized
# statements. The checkout template runs the product checkout's start-claude-cto.sh
# from REPO, the product checkout. The workspace template is the released
# lib/lu-start-cto.workspace.sh: it exports LC_WORKSPACE_ROOT=$REPO and runs the
# installed package's start-claude-cto.sh, named by its LAUNCHER policy line, from REPO,
# the CTO workspace. Each binds its own mode: neither template's successor is admitted
# from a launch of the other mode. The workspace pin moved from 067bc187... (DETACH step
# 4b) when the template took the host start's safeguards (SELECTOR_PROFILE sourcing,
# start.lock with in-place successor re-entry, bounded auth check) and gave its tmux pane
# the caller's selector instead of a reused server's stale one.
_CTO_CHECKOUT_TEMPLATE = "44dedafd91b354e31b9fcd8a4948518b57dc9f41cce9f34fd02e5cae36157280"
_CTO_WORKSPACE_TEMPLATE = "e64182413ab76da9e542aac358f4bc1eb5d9e6f3d15fea325c6a64b1e403157c"
_CTO_PROVIDER_WORKSPACE_TEMPLATE = "01cd12e8314b4ab25a71da18f3e0a3a449bc1941d0b0e010e587eab1c6c783d2"
_CTO_START_PROBE_TEMPLATE = "27b891cefeee6f18b670c9af81d1f26834d14c211765c321b16caf4a6c4f718f"
_CTO_HANDOFF_REASON_TEMPLATE = "b7cb9a007c424ff5b10f7bfa76b200ada6eff192389fd885910512eeb6f48db8"
_CTO_DIRECTED_TEMPLATE = "f2803c7d1d83c4629093ae24266c6e5ff609406cd8e5b8aa95a210191b25ce1d"
_CTO_PACKAGE_WRAPPER = Path(__file__).resolve().parents[1] / "start-claude-cto.sh"
_CODEX_CTO_PACKAGE_WRAPPER = _CTO_PACKAGE_WRAPPER.with_name("start-codex-cto.sh")
_MAX_CTO_ROLE_BYTES = 16_384
_MAX_CTO_WRAPPER_BYTES = 65_536


def _has_git_marker(directory: str) -> bool:
    """Return True if ``directory/.git`` exists; only ``FileNotFoundError`` proves absence."""
    try:
        os.lstat(os.path.join(directory, ".git"))
    except FileNotFoundError:
        return False
    return True


def _parse_cto_wrapper(source: bytes) -> tuple[str, dict[str, str]]:
    if not source.startswith(b"#!/usr/bin/env bash\n"):
        raise ValueError("unsupported wrapper interpreter")
    text = source.decode("utf-8")
    # Bash uses LF for line boundaries and space/tab for indentation.
    # Reject other whitespace and C0/C1 controls before discarding comments
    # or normalizing policy, so executable bytes cannot disappear in a pin.
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]|[^\S \t\n]", text):
        raise ValueError("unsupported wrapper separator or control")
    normalized: list[str] = []
    policy: dict[str, str] = {}
    # A policy value is one literal: Bash expands an unquoted ~ after = or after any
    # : in an assignment, where shlex keeps it, so no ~ is admitted anywhere.
    for line in text.split("\n"):
        line = line.strip(" \t")
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(
            r"(REPO|CFG|LAUNCHER|CODEX_LAUNCHER|CODEX_ENABLED|CODEX_ACCOUNT|SELECTOR_PROFILE|MODEL|EFFORT|KICK)=(.*)",
            line,
        )
        if match:
            key, value = match.groups()
            lexer = shlex.shlex(value, posix=True, punctuation_chars=";&|<>()")
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
            if key in policy or len(tokens) != 1 or any(c in value for c in "~$`\\\n\0"):
                raise ValueError("nonliteral policy")
            policy[key] = tokens[0]
            line = key + "=<source-policy>"
        if line.startswith('if [ "$ACCT" = b ]; then DIR='):
            directories = re.fullmatch(r'if \[ "\$ACCT" = b \]; then DIR=([^;]+); else DIR=([^;]+); fi', line)
            if directories is None:
                raise ValueError("unsupported selection")
            for key, value in zip(("ACCOUNT_B", "ACCOUNT_A"), directories.groups(), strict=True):
                lexer = shlex.shlex(value, posix=True, punctuation_chars=";&|<>()")
                lexer.whitespace_split = True
                lexer.commenters = ""
                tokens = list(lexer)
                if key in policy or len(tokens) != 1 or any(c in value for c in "~$`\\\n\0"):
                    raise ValueError("nonliteral selection policy")
                policy[key] = tokens[0]
            line = re.sub(r"DIR=[^;]+", "DIR=<source-policy>", line)
        normalized.append(line)
    # This binds executable statements, quoting, order and selector grammar.
    template = hashlib.sha256("\n".join(normalized).encode()).hexdigest()
    return template, policy


def cto_start_policy(wrapper: Path, *, directed: bool = False) -> dict[str, str]:
    """Read the rendered provider-aware workspace policy without running the wrapper."""
    parent = os.open(wrapper.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        with os.fdopen(safe_open_below(parent, wrapper.name, os.O_RDONLY), "rb") as handle:
            source = handle.read(_MAX_CTO_WRAPPER_BYTES + 1)
    finally:
        os.close(parent)
    if len(source) > _MAX_CTO_WRAPPER_BYTES:
        raise ValueError("workspace template exceeds its read bound")
    template, policy = _parse_cto_wrapper(source)
    if directed and template != _CTO_DIRECTED_TEMPLATE:
        raise ValueError("CTO_ROLLOVER_STARTER_UNSUPPORTED")
    if template not in {
        _CTO_PROVIDER_WORKSPACE_TEMPLATE, _CTO_START_PROBE_TEMPLATE, _CTO_HANDOFF_REASON_TEMPLATE, _CTO_DIRECTED_TEMPLATE,
    }:
        raise ValueError("unsupported provider-aware workspace template")
    return policy


def cto_wrapper_signature(wrapper: Path, root: Path, entrypoint: Path, args: list[str]) -> str:
    """Bind the supported wrapper template and its expanded launch intent, without executing it.

    Only literal source policy inputs vary. Account selection and authentication
    remain the wrapper's responsibility; neither account store is read here.
    The launch mode comes from the environment the launcher validated: a set
    ``LC_WORKSPACE_ROOT`` admits only the workspace template, for that workspace;
    unset, only the checkout template.
    """
    try:
        source = wrapper.read_bytes()
        template, policy = _parse_cto_wrapper(source)
        workspace = os.environ.get("LC_WORKSPACE_ROOT", "")
        allowed_templates = (
            {_CTO_WORKSPACE_TEMPLATE, _CTO_PROVIDER_WORKSPACE_TEMPLATE, _CTO_START_PROBE_TEMPLATE,
             _CTO_HANDOFF_REASON_TEMPLATE, _CTO_DIRECTED_TEMPLATE}
            if workspace else {_CTO_CHECKOUT_TEMPLATE}
        )
        if template not in allowed_templates:
            raise ValueError("unsupported wrapper template")
        repository = Path(policy["REPO"])
        config = Path(policy["CFG"])
        if workspace:
            # The successor execs LAUNCHER as written and the package wrapper finds its
            # library from that spelling, so only the canonical physical wrapper path is
            # admitted, exactly as an executable file now. REPO must be the exported
            # physical workspace, still outside every checkout as the launcher requires.
            # The wrapper refuses a relative selector profile, so that refuses here first.
            repo = policy["REPO"]
            native_codex = entrypoint == _CODEX_CTO_PACKAGE_WRAPPER
            if (
                policy["LAUNCHER"] != str(_CTO_PACKAGE_WRAPPER)
                or not Path(policy["SELECTOR_PROFILE"]).is_absolute()
                or not os.path.isfile(_CTO_PACKAGE_WRAPPER)
                or not os.access(_CTO_PACKAGE_WRAPPER, os.X_OK)
                or repo != workspace
                or repo != os.getcwd()
                or any(_has_git_marker(ancestor) for ancestor in (repo, *map(str, Path(repo).parents)))
                or (not native_codex and entrypoint != _CTO_PACKAGE_WRAPPER)
            ):
                raise ValueError("unsupported workspace intent")
            if template in {_CTO_PROVIDER_WORKSPACE_TEMPLATE, _CTO_START_PROBE_TEMPLATE, _CTO_HANDOFF_REASON_TEMPLATE, _CTO_DIRECTED_TEMPLATE}:
                from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS

                if (
                    policy["CODEX_LAUNCHER"] != str(_CODEX_CTO_PACKAGE_WRAPPER)
                    or policy["CODEX_ENABLED"] not in {"0", "1"}
                    or policy["CODEX_ACCOUNT"] not in CODEX_SUBSCRIPTION_ACCOUNTS
                ):
                    raise ValueError("unsupported Codex selector policy")
            if native_codex:
                if template == _CTO_WORKSPACE_TEMPLATE or policy["CODEX_ENABLED"] != "1":
                    raise ValueError("Codex selector is unavailable")
                if (
                    entrypoint.resolve(strict=True) != entrypoint or not os.access(entrypoint, os.X_OK)
                    or args != ["--account", policy["CODEX_ACCOUNT"], "--role-file", str(config / "CTO-ROLE-PROMPT.txt")]
                ):
                    raise ValueError("unsupported captured Codex intent")
            expected_entry = entrypoint
        else:
            expected_entry = (repository / "start-claude-cto.sh").resolve()
        if (
            not repository.is_absolute()
            or not config.is_absolute()
            or repository.resolve() != root.resolve()
            or Path.cwd().resolve() != repository.resolve()
            or entrypoint.resolve() != expected_entry
        ):
            raise ValueError("unsupported repository intent")
        if workspace and expected_entry == _CODEX_CTO_PACKAGE_WRAPPER:
            role = codex_cto_role(config / "CTO-ROLE-PROMPT.txt", root)
            return hashlib.sha256(source + b"\0" + json.dumps([args, role]).encode()).hexdigest()
        # Match shell command substitution, including removal of every trailing
        # newline. Never inspect credentials or the saved account selection.
        role = (config / "CTO-ROLE-PROMPT.txt").read_bytes().rstrip(b"\n").decode()
        expected = [
            "--epic",
            "epics",
            "--model",
            policy["MODEL"],
            "--effort",
            policy["EFFORT"],
            policy["KICK"],
            "--",
            "--dangerously-skip-permissions",
            "--append-system-prompt",
            role,
        ]
        if "\0" in role or args != expected:
            raise ValueError("unsupported captured intent")
        return hashlib.sha256(source + b"\0" + json.dumps(expected).encode()).hexdigest()
    except (OSError, UnicodeError, ValueError, KeyError) as exc:
        raise SupervisorError("cto-wrapper-unsupported: predecessor retained") from exc


def codex_cto_role(path: Path, workspace: Path) -> str:
    """Read the operator's bounded, physical role file outside the agent workspace."""
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path or path.is_relative_to(workspace):
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as role_file:
            info = os.fstat(role_file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError
            raw = role_file.read(_MAX_CTO_ROLE_BYTES + 1)
        value = raw.decode().rstrip("\n")
        if len(raw) > _MAX_CTO_ROLE_BYTES or not value.strip() or "\0" in value:
            raise ValueError
        return value
    except (OSError, RuntimeError, ValueError) as exc:
        raise SupervisorError("cto-codex-role-invalid") from exc


def codex_cto_wrapper_signature(root: Path, entrypoint: Path, args: list[str], home: Path) -> str:
    """Fence replay to the same executable, detached workspace, account and role."""
    try:
        if (
            entrypoint != _CODEX_CTO_PACKAGE_WRAPPER
            or entrypoint.resolve(strict=True) != entrypoint
            or not entrypoint.is_file()
            or not os.access(entrypoint, os.X_OK)
            or str(root) != os.environ.get("LC_WORKSPACE_ROOT")
            or root != Path.cwd()
            or any(_has_git_marker(str(ancestor)) for ancestor in (root, *root.parents))
            or len(args) != 4
            or args[0] != "--account"
            or not args[1]
            or args[2] != "--role-file"
            or home.resolve(strict=True) != home
            or not home.is_dir()
        ):
            raise ValueError
        role = codex_cto_role(Path(args[3]), root)
        intent = json.dumps([str(root), str(home), args, role]).encode()
        return hashlib.sha256(entrypoint.read_bytes() + b"\0" + intent).hexdigest()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SupervisorError("cto-codex-wrapper-unsupported: predecessor retained") from exc


def codex_cto_hook_identity(payload: Mapping[str, Any], event: str, *, bind: bool = False) -> str:
    """Relate Codex's official hook identity to one current launcher generation."""
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    try:
        session_id = payload["session_id"]
        workspace = os.environ["LC_SESSION_ROOT"]
        if (
            not isinstance(session_id, str)
            or str(uuid.UUID(session_id)) != session_id
            or payload.get("hook_event_name") != event
            or payload.get("cwd") != workspace
            or payload.get("model") != "gpt-6.3-astra"
            or not Path(workspace).is_absolute()
            or Path(workspace).resolve(strict=True) != Path(workspace)
            or os.environ.get("SESSION_EPIC") != "epics"
            or os.environ.get("SESSION_SEAT") != "cto"
            or os.environ.get("CODEX_SESSION") != "1"
            or os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID")
            or os.environ.get("LU_WRITE_BOUNDARY_BROKER")
            or (bind and (event != "SessionStart" or payload.get("source") != "startup"))
        ):
            raise ValueError
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SupervisorError("cto-codex-hook-identity-invalid") from exc
    try:
        lease = lease_from_environment()
        if (
            lease.stream_id != f"epic:{load_registry()['epics'][0]}"
            or lease.holder.agent != "codex"
            or lease.holder.harness != "codex-cli"
            or lease.holder.task_id != "launcher-codex-cto"
        ):
            raise ValueError
        current = RemoteEpicClient().stream(lease.stream_id, digest_limit=1)["lease"]
        if (
            current["state"] != "active"
            or current["stream_id"] != lease.stream_id
            or current["lease_digest"] != lease_digest(lease)
            or parse_timestamp(current["expires_at"]) <= datetime.now(UTC)
        ):
            raise ValueError
    except (IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SupervisorError("cto-codex-hook-lease-unverified") from exc
    try:
        directory = Path(os.environ["LU_STATE_ROOT"]) / ".agent/session-capsules" / lease.stream_id.replace(":", "-")
        capsule = Path(os.environ["SESSION_SUPERVISOR_CAPSULE_PATH"])
        if capsule.parent != directory or capsule.suffix != ".json":
            raise ValueError
        fd = open_unit_dir(directory)
        if fd is None:
            raise ValueError
        try:
            with os.fdopen(safe_open_below(fd, capsule.name, os.O_RDONLY, blocking=False), "rb") as file:
                # Hook callers bound the wait. Readers can overlap, while the
                # startup binder alone may replace the capsule.
                fcntl.flock(file, fcntl.LOCK_EX if bind else fcntl.LOCK_SH)
                held = os.fstat(file.fileno())
                current_file = os.stat(capsule.name, dir_fd=fd, follow_symlinks=False)
                if (held.st_dev, held.st_ino) != (current_file.st_dev, current_file.st_ino):
                    raise ValueError
                record = json_depth.loads(file.read(4096), max_depth=8)
                if (
                    record["launcher"] != _CODEX_CTO_PACKAGE_WRAPPER.name
                    or record["session_id"] != lease.session_id
                    or record["lease_id"] != lease.lease_id
                    or record["process_id"] != lease.holder.process_id
                ):
                    raise ValueError
                stored = record.get("native_session_id")
                if bind and stored is None:
                    record["native_session_id"] = session_id
                    write_unit(fd, capsule.name, canonical_json(record).encode() + b"\n", mode=0o600)
                elif stored != session_id:
                    raise ValueError
        finally:
            os.close(fd)
    except (InstallError, KeyError, OSError, TypeError, ValueError) as exc:
        raise SupervisorError("cto-codex-native-id-unbound") from exc
    return f"claude-cto-{session_id}"


# Claude Code's folder trust. An interactive start in an untrusted folder waits at the "do you
# trust this folder?" prompt, which an unattended seat never answers. Claude Code 2.1.x keeps
# the answer in its global config file as projects[<folder>].hasTrustDialogAccepted and tells
# a headless caller to set exactly that; it saves the file under a proper-lockfile directory
# lock "<file>.lock", re-reads it under that lock and replaces it through a temporary sibling.
# The pre-trust writer takes the same lock and writes the entry Claude Code's own dialog would.
_CLAUDE_PROJECT_DEFAULTS: dict[str, Any] = {
    "allowedTools": [],
    "mcpContextUris": [],
    "mcpServers": {},
    "enabledMcpjsonServers": [],
    "disabledMcpjsonServers": [],
    "hasTrustDialogAccepted": False,
    "hasClaudeMdExternalIncludesApproved": False,
    "hasClaudeMdExternalIncludesWarningShown": False,
}
_CLAUDE_CONFIG_MAX_BYTES = 64 * 1024 * 1024
_CLAUDE_CONFIG_MAX_DEPTH = 512
# Claude Code holds its config lock only for a read-modify-replace; proper-lockfile calls a lock
# stale after 10 s, so a lock held longer belongs to no live save.
_CLAUDE_LOCK_WAIT_SECONDS = 10.0
_CLAUDE_LOCK_POLL_SECONDS = 0.1


class ClaudeTrustRefusedError(SupervisorError):
    """The workspace is not trusted and cannot be pre-trusted; ``reason`` is the typed cause."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"CLAUDE_TRUST_REFUSED [{reason}]: {detail}")
        self.reason = reason


def _claude_config_file(environ: Mapping[str, str]) -> Path:
    """Return the global config file Claude Code reads under ``environ``, or refuse a selection
    this writer does not model."""
    for name, reason in (
        ("CLAUDE_CODE_CUSTOM_OAUTH_URL", "unsupported-config-selection"),
        ("CLAUDE_CODE_IGNORE_PERSISTED_TRUST", "persisted-trust-ignored"),
    ):
        if environ.get(name):
            raise ClaudeTrustRefusedError(reason, f"{name} is set, so no saved trust record applies to this start")
    config_dir = environ.get("CLAUDE_CONFIG_DIR", "")
    if config_dir:
        if not os.path.isabs(config_dir):
            raise ClaudeTrustRefusedError("config-dir-invalid", "CLAUDE_CONFIG_DIR must be an absolute path")
        config, legacy = Path(config_dir, ".claude.json"), Path(config_dir, ".config.json")
    else:
        home = environ.get("HOME", "")
        if not os.path.isabs(home):
            raise ClaudeTrustRefusedError("config-dir-invalid", "neither CLAUDE_CONFIG_DIR nor HOME is an absolute path")
        config, legacy = Path(home, ".claude.json"), Path(home, ".claude", ".config.json")
    # A legacy .config.json can take precedence over .claude.json; which one wins depends on
    # Claude Code's version, so refuse rather than guess.
    if os.path.lexists(legacy):
        raise ClaudeTrustRefusedError(
            "legacy-config-file", f"{legacy} exists; Claude Code may read it instead of {config.name}"
        )
    return config


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"non-JSON constant {name}")


def _read_claude_config(path: Path) -> tuple[dict[str, Any], os.stat_result]:
    """Read ``path`` without following a symlink. Refusals name the file, never its content."""
    # O_NONBLOCK keeps a FIFO from blocking the open; the file type is checked on the open
    # descriptor before any read, so a directory, FIFO or device is refused, never read.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise ClaudeTrustRefusedError(
            "config-missing", f"{path} does not exist; start Claude Code once with this config directory and log in"
        ) from None
    except OSError as exc:
        reason = "config-not-regular" if os.path.islink(path) else "config-unreadable"
        raise ClaudeTrustRefusedError(reason, f"cannot open {path}: {os.strerror(exc.errno or 0)}") from None
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode):
            raise ClaudeTrustRefusedError("config-not-regular", f"{path} is not a regular file")
        chunks: list[bytes] = []
        size = 0
        while size <= _CLAUDE_CONFIG_MAX_BYTES and (chunk := os.read(fd, _CLAUDE_CONFIG_MAX_BYTES + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
    except OSError as exc:
        raise ClaudeTrustRefusedError(
            "config-unreadable", f"cannot read {path}: {os.strerror(exc.errno or 0)}"
        ) from None
    finally:
        os.close(fd)
    if len(data) > _CLAUDE_CONFIG_MAX_BYTES:
        raise ClaudeTrustRefusedError("config-too-large", f"{path} exceeds {_CLAUDE_CONFIG_MAX_BYTES} bytes")
    try:
        config = json_depth.loads(data, max_depth=_CLAUDE_CONFIG_MAX_DEPTH, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ClaudeTrustRefusedError("config-unparseable", f"{path} is not one JSON document") from None
    projects = config.get("projects") if isinstance(config, dict) else None
    if not isinstance(config, dict) or not isinstance(projects, (dict, type(None))):
        raise ClaudeTrustRefusedError("config-unsupported-shape", f"{path} has no JSON object of projects")
    return config, status


def _project_entry(config: Mapping[str, Any], workspace: str, path: Path) -> dict[str, Any] | None:
    entry = (config.get("projects") or {}).get(workspace)
    if not isinstance(entry, (dict, type(None))):
        raise ClaudeTrustRefusedError("config-unsupported-shape", f"{path} has a non-object project entry")
    return entry


def _is_trusted(config: Mapping[str, Any], workspace: str, path: Path) -> bool:
    entry = _project_entry(config, workspace, path)
    return entry is not None and entry.get("hasTrustDialogAccepted") is True


def _replace_claude_config(path: Path, config: dict[str, Any], read: os.stat_result) -> bool:
    """Replace ``path`` with ``config`` unless it changed since ``read``; keep its mode."""
    # ASCII escapes keep every string JSON can carry, lone surrogates included, byte for byte
    # as a JSON reader decodes them; serialize before any file exists.
    data = json.dumps(config, indent=2).encode("ascii")
    current = os.lstat(path)
    if (current.st_ino, current.st_size, current.st_mtime_ns) != (read.st_ino, read.st_size, read.st_mtime_ns):
        return False
    temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), stat.S_IMODE(read.st_mode))
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


def claude_workspace_trust(
    workspace: str,
    environ: Mapping[str, str],
    *,
    write: bool = True,
    lock_wait: float = _CLAUDE_LOCK_WAIT_SECONDS,
) -> str:
    """Return ``trusted`` or ``pre-trusted`` (``would-pre-trust`` without ``write``) for
    ``workspace`` in the Claude config ``environ`` selects, or raise ClaudeTrustRefusedError."""
    if not os.path.isabs(workspace) or os.path.realpath(workspace) != workspace or not os.path.isdir(workspace):
        raise ClaudeTrustRefusedError("workspace-invalid", "the workspace must be an existing physical directory")
    path = _claude_config_file(environ)
    config, _status = _read_claude_config(path)
    # Without completed onboarding Claude Code opens its first-run screens before any folder
    # trust; those wait for a person too.
    if config.get("hasCompletedOnboarding") is not True:
        raise ClaudeTrustRefusedError(
            "onboarding-incomplete", f"{path} records no completed first run; start Claude Code once interactively"
        )
    if _is_trusted(config, workspace, path):
        return "trusted"
    if not write:
        return "would-pre-trust"
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + lock_wait
    while True:
        try:
            os.mkdir(lock, 0o700)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise ClaudeTrustRefusedError(
                    "config-lock-busy",
                    f"{lock} stayed held for {lock_wait:g} s; retry, or remove it once no Claude Code process "
                    f"uses {path.parent}",
                ) from None
            # A directory lock has no blocking acquire; the deadline above bounds this poll.
            time.sleep(_CLAUDE_LOCK_POLL_SECONDS)  # nosemgrep: python.lang.best-practice.arbitrary-sleep
        except OSError as exc:
            raise ClaudeTrustRefusedError(
                "config-unwritable", f"cannot lock {path}: {os.strerror(exc.errno or 0)}"
            ) from None
    try:
        for _attempt in range(3):
            config, status = _read_claude_config(path)
            if _is_trusted(config, workspace, path):
                return "trusted"
            # Claude Code's own dialog writes {...(existing entry or defaults), true}.
            entry = _project_entry(config, workspace, path) or _CLAUDE_PROJECT_DEFAULTS
            projects = {**(config.get("projects") or {}), workspace: {**entry, "hasTrustDialogAccepted": True}}
            try:
                if _replace_claude_config(path, {**config, "projects": projects}, status):
                    break
            except OSError as exc:
                raise ClaudeTrustRefusedError(
                    "config-unwritable", f"cannot replace {path}: {os.strerror(exc.errno or 0)}"
                ) from None
        else:
            raise ClaudeTrustRefusedError("config-changing", f"{path} kept changing while the lock was held")
    finally:
        try:
            os.rmdir(lock)
        except OSError as exc:
            print(f"claude-trust: could not remove {lock}: {os.strerror(exc.errno or 0)}", file=sys.stderr)
    config, _status = _read_claude_config(path)
    if not _is_trusted(config, workspace, path):
        raise ClaudeTrustRefusedError("trust-not-persisted", f"{path} lost the trust entry after it was written")
    return "pre-trusted"


class LaunchRole(StrEnum):
    """The only roles accepted by the launcher-supervisor boundary."""

    DRIVER = "driver"
    WORKER = "worker"


@dataclass(frozen=True, slots=True)
class BootstrapCapsule:
    """Read-only cold-start payload in the architecture's fixed order."""

    role: LaunchRole
    stream_id: str
    lease: dict[str, Any] | None
    digest: StreamDigest
    digest_source: str = "supervisor-local-fallback"

    def as_dict(self) -> dict[str, Any]:
        """Return the stable JSON-ready capsule without executable lease actions."""
        payload = {
            "schema": CAPSULE_SCHEMA,
            "identity": {
                "role": self.role.value,
                "stream_id": self.stream_id,
                "lease": self.lease,
                "lease_credentials_exported": False,
            },
            "rollover": None,
            "digest": {
                "stream_id": self.digest.stream_id,
                "high_water_entry_id": self.digest.high_water_entry_id,
                "digest_sha256": self.digest.digest_sha256,
                "pinned": [entry_as_dict(entry) for entry in self.digest.pinned],
                "recent": [entry_as_dict(entry) for entry in self.digest.recent],
            },
            "diagnostics": {
                "digest_source": self.digest_source,
                "lease_actions": "supervisor-only",
            },
        }
        payload["capsule_sha256"] = sha256_text(canonical_json(payload))
        return payload


def strip_lease_credentials(environment: Mapping[str, str]) -> dict[str, str]:
    """Return a worker-safe environment with every lease field removed."""
    return {key: value for key, value in environment.items() if not key.startswith(LEASE_ENV_PREFIX)}


def _is_worker_env_secret_key(key: str) -> bool:
    upper = key.upper()
    return upper.endswith(_WORKER_ENV_SECRET_SUFFIXES)


def worker_environment(environment: Mapping[str, str], *, include_all: bool = False) -> dict[str, str]:
    """Return the CLI environment view, redacting every included value.

    The default view is deliberately limited to non-credential session-stream
    metadata. ``include_all`` is reserved for the explicit ``--all`` or
    ``LEARN_UK_SECRETS_OK=1`` path and still uses the shared egress redactor.
    """
    from lu_machinery.secret_redactor import REDACTION, redact_value

    selected = {
        key: value
        for key, value in environment.items()
        if include_all or (key.startswith(LEASE_ENV_PREFIX) and not _is_worker_env_secret_key(key))
    }
    redacted = redact_value(selected)
    return {key: REDACTION if _is_worker_env_secret_key(key) else str(value) for key, value in redacted.items()}


class SessionSupervisor:
    """Compose the session-stream store into a launcher-owned lifecycle surface."""

    def __init__(
        self,
        store: SessionStreamStore | None,
        *,
        repo_root: Path,
        remote: RemoteEpicClient | None = None,
    ) -> None:
        self.store = store
        self.repo_root = repo_root.resolve()
        self.remote = remote

    def _require_store(self) -> SessionStreamStore:
        if self.store is None:
            raise SupervisorError("local session-stream store is unavailable in remote mode")
        return self.store

    @staticmethod
    def _require_driver(role: LaunchRole | str) -> None:
        try:
            resolved = LaunchRole(role)
        except ValueError as exc:
            raise SupervisorError("role must be driver or worker") from exc
        if resolved is not LaunchRole.DRIVER:
            raise SupervisorError("workers cannot acquire, resume, heartbeat, or close driver leases")

    def open_driver(
        self,
        *,
        role: LaunchRole | str,
        stream_id: str,
        holder: LeaseHolder,
        lineage_id: str,
        ttl_seconds: int,
        session_id: str | None = None,
        lease_id: str | None = None,
    ) -> Lease:
        """Open one exact fenced driver lease before a harness is started.

        Remote mode delegates claim authority to Monitor, where an unexpired lease
        is live regardless of the holder PID. Local mode retains the historical
        proof-gated dead-process recovery for ``--local`` callers. Live holders
        still refuse in both modes.
        """
        self._require_driver(role)
        if self.remote is not None:
            lease, _response = self.remote.claim(
                stream_id=stream_id,
                holder=holder,
                lineage_id=lineage_id,
                ttl_seconds=ttl_seconds,
                session_id=session_id,
                lease_id=lease_id,
            )
            return lease
        store = self._require_store()
        try:
            return store.open_session(
                stream_id=stream_id,
                holder=holder,
                lineage_id=lineage_id,
                ttl_seconds=ttl_seconds,
                session_id=session_id,
                lease_id=lease_id,
                reason="common session supervisor driver open",
            )
        except LifecycleError as exc:
            recovered = self._recover_claimable_expired_session(
                stream_id=stream_id,
                holder=holder,
                conflict=exc,
            )
            if not recovered:
                raise
            return store.open_session(
                stream_id=stream_id,
                holder=holder,
                lineage_id=lineage_id,
                ttl_seconds=ttl_seconds,
                session_id=session_id,
                lease_id=lease_id,
                reason="common session supervisor driver open after proof-gated recover",
            )

    def resume_driver(self, *, role: LaunchRole | str, lease: Lease) -> Lease:
        """Resume only the exact pre-existing lease envelope by heartbeating it."""
        self._require_driver(role)
        return self.remote.heartbeat(lease) if self.remote is not None else self._require_store().heartbeat(lease)

    def heartbeat_driver(self, *, role: LaunchRole | str, lease: Lease) -> Lease:
        """Heartbeat only the exact fenced driver lease."""
        self._require_driver(role)
        return self.remote.heartbeat(lease) if self.remote is not None else self._require_store().heartbeat(lease)

    def close_driver(self, *, role: LaunchRole | str, lease: Lease) -> str:
        """Cleanly close only the exact driver session."""
        self._require_driver(role)
        if self.remote is not None:
            response = self.remote.release(lease)
            return str((response.get("lease") or {}).get("session_state", "closed"))
        return clean_exit_hook(self._require_store(), lease).state

    def handoff_driver(
        self,
        *,
        role: LaunchRole | str,
        lease: Lease,
        entry_type: str,
        body: str,
        idempotency_key: str,
        digest_limit: int = 20,
    ) -> dict[str, Any]:
        self._require_driver(role)
        if self.remote is None:
            raise SupervisorError("handoff requires the remote Monitor API")
        return self.remote.handoff(
            lease,
            entry_type=entry_type,
            body=body,
            idempotency_key=idempotency_key,
            digest_limit=digest_limit,
        )

    def release_driver(self, *, role: LaunchRole | str, lease: Lease) -> dict[str, Any]:
        self._require_driver(role)
        if self.remote is None:
            state = self.close_driver(role=role, lease=lease)
            return {"action": "release", "state": state, "stream_id": lease.stream_id}
        return self.remote.release(lease)

    def force_release_driver(
        self,
        *,
        role: LaunchRole | str,
        stream_id: str | None,
        actor_agent: str | None,
        actor_host_id: str | None,
        reason: str | None,
    ) -> dict[str, Any]:
        """Release a stream's active Monitor lease as an attributed operator action.

        Monitor's HTTP API refuses force release: a loopback peer is any local process, not an operator.
        This writes Monitor's own lease store on the Monitor host, with the operator receipt Monitor records,
        and refuses where that store is absent (machinery-infra#1659).
        """
        from lu_machinery.api.occupancy_sanitize import (  # lazy-ok: API sanitizers only for --force
            opaque_host_id,
            safe_field,
        )

        self._require_driver(role)
        if self.remote is None:
            raise SupervisorError("--force release acts on the Monitor host's lease store; drop --local")
        if not stream_id:
            raise SupervisorError("--force requires --stream")
        if not (isinstance(actor_agent, str) and actor_agent and safe_field(actor_agent, role="task_id") == actor_agent):
            raise SupervisorError("--force requires a valid --actor-agent")
        if not isinstance(actor_host_id, str) or not opaque_host_id(actor_host_id):
            raise SupervisorError("--force requires an opaque --actor-host-id")
        if not isinstance(reason, str) or not reason.strip():
            raise SupervisorError("--force requires --reason")
        try:
            database = SessionStreamDatabase()
        except SessionStreamDatabaseError as exc:
            raise SupervisorError(f"--force release cannot locate the Monitor lease store: {exc}") from exc
        if not database.path.is_file():
            raise SupervisorError("--force release runs only on the Monitor host: its lease store is absent here")
        released = SessionStreamStore(database).force_release_remote_session(
            stream_id=stream_id,
            actor_agent=actor_agent,
            actor_host_id=actor_host_id,
            reason=reason.strip(),
        )
        return {
            "action": "release",
            "outcome": "force_released",
            "stream_id": released.stream_id,
            "generation": released.generation,
        }

    def recover_expired_driver(
        self,
        *,
        role: LaunchRole | str,
        stream_id: str,
        holder: LeaseHolder,
    ) -> bool:
        """Proof-gated force-close of a dead-holder session (TTL need not have expired).

        Returns True when a session was force-closed. Raises SupervisorError when
        the stream is held by a live process or is otherwise not claimable.
        Returns False when there is no open/rolling session to recover.
        """
        self._require_driver(role)
        if self.remote is not None:
            lease = self.remote.stream(stream_id).get("lease") or {}
            remote_holder = lease.get("holder") or {}
            reason = remote_lease_reason(
                holder_agent=str(remote_holder.get("agent") or ""),
                holder_harness=str(remote_holder.get("harness") or ""),
                expires_at=str(lease.get("expires_at") or ""),
            )
            raise SupervisorError(f"remote recovery: {reason}")
        status = diagnose_handoff(self._require_store(), stream_id)
        if not status.session_id or status.session_state not in {"open", "rolling"}:
            return False
        if not status.claimable_force_close:
            raise SupervisorError(f"stream {stream_id} is not claimable for recovery: {status.reason}")
        if status.holder_instance_id and status.holder_instance_id == holder.instance_id:
            raise SupervisorError(
                f"stream {stream_id}: recovery candidate instance_id must differ from "
                f"dead holder ({holder.instance_id})"
            )
        self.store.force_close_expired_session(
            stream_id=stream_id,
            session_id=status.session_id,
            candidate=holder,
            reason=(f"session supervisor proof-gated recover by {holder.agent}/{holder.harness}"),
        )
        return True

    def _recover_claimable_expired_session(
        self,
        *,
        stream_id: str,
        holder: LeaseHolder,
        conflict: LifecycleError,
    ) -> bool:
        """On open conflict, force-close only when handoff diagnosis says claimable."""
        message = str(conflict)
        if "already has live session" not in message and "unreleased lease" not in message:
            return False
        status = diagnose_handoff(self.store, stream_id)
        if status.claimable_force_close and status.session_id:
            if status.holder_instance_id and status.holder_instance_id == holder.instance_id:
                raise SupervisorError(
                    f"stream {stream_id}: recovery candidate instance_id must differ from "
                    f"dead holder ({holder.instance_id})"
                ) from conflict
            self.store.force_close_expired_session(
                stream_id=stream_id,
                session_id=status.session_id,
                candidate=holder,
                reason=(
                    f"session supervisor open: proof-gated recover dead holder "
                    f"({status.session_id}; expired={status.lease_expired})"
                ),
            )
            return True
        recovery_note = (
            "Dispatch-turn leases stay held until expired; once expired and quiescence is verified, "
            "close using the exact fenced lease envelope (see docs/runbooks/session-supervisor.md)."
            if status.holder_harness == TURN_HOLDER_HARNESS
            else (
                "If that process is yours, exit it cleanly; do not force-close a live holder. "
                "Dead holders auto-recover on relaunch even before TTL expiry."
            )
        )
        raise SupervisorError(
            f"stream {stream_id} already has live session "
            f"{status.session_id or 'unknown'} "
            f"({status.session_state or 'unknown'}); "
            f"holder {status.holder_agent or '?'}/{status.holder_harness or '?'} "
            f"pid={status.holder_process_id} alive={status.holder_process_alive}. "
            f"{status.reason}. "
            f"{recovery_note}"
        ) from conflict

    def build_capsule(
        self,
        *,
        role: LaunchRole | str,
        stream_id: str,
        lease: Lease | None = None,
        digest_limit: int = 20,
    ) -> BootstrapCapsule:
        """Render the ordered local fallback capsule for a driver or worker."""
        try:
            resolved_role = LaunchRole(role)
        except ValueError as exc:
            raise SupervisorError("role must be driver or worker") from exc
        if resolved_role is LaunchRole.WORKER and lease is not None:
            raise SupervisorError("workers cannot receive driver lease credentials")
        if resolved_role is LaunchRole.DRIVER and lease is None:
            raise SupervisorError("drivers require an exact supervisor-owned lease to build a capsule")
        if lease is not None and lease.stream_id != stream_id:
            raise SupervisorError("capsule stream_id must exactly match the lease stream_id")

        if self.remote is not None:
            response = self.remote.stream(stream_id, digest_limit=digest_limit)
            if lease is not None:
                current = response.get("lease")
                # Monitor publishes the digest of the exact envelope, never the envelope itself.
                if (
                    not isinstance(current, dict)
                    or current.get("state") != "active"
                    or current.get("stream_id") != lease.stream_id
                    or current.get("lease_digest") != lease_digest(lease)
                ):
                    raise RemoteLeaseLostError("LEASE LOST: live-state reconciliation fenced the bootstrap lease")
                try:
                    expires_at = parse_timestamp(current["expires_at"])
                except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError) as exc:
                    raise RemoteLeaseLostError("LEASE LOST: live lease expiry is unavailable or malformed") from exc
                if datetime.now(UTC) >= expires_at:
                    raise RemoteLeaseLostError("LEASE LOST: live bootstrap lease expired")
                lease = replace(lease, expires_at=current["expires_at"])
            digest = self.remote.digest_from_response(response)
            digest_source = "monitor-api"
        else:
            store = self._require_store()
            if lease is not None:
                with store._read_snapshot() as connection:
                    current = store._require_current_lease(connection, lease, require_valid_at=datetime.now(UTC))
                    lease = store._lease_from_row(current)
            digest = store.load_digest(stream_id, limit=digest_limit)
            digest_source = "supervisor-local-fallback"
        lease_summary = self._lease_summary(lease) if resolved_role is LaunchRole.DRIVER and lease else None
        return BootstrapCapsule(
            role=resolved_role,
            stream_id=stream_id,
            lease=lease_summary,
            digest=digest,
            digest_source=digest_source,
        )

    @staticmethod
    def _lease_summary(lease: Lease) -> dict[str, Any]:
        return {
            "session_id": lease.session_id,
            "lease_id": lease.lease_id,
            "generation": lease.generation,
            "fencing_token": lease.fencing_token,
            "expires_at": lease.expires_at,
        }


def build_parser() -> argparse.ArgumentParser:
    """Build the small CLI contract that future launchers invoke."""
    parser = argparse.ArgumentParser(
        prog="session-supervisor",
        description="Open and supervise fenced driver leases; workers only receive read-only capsules.",
    )
    parser.add_argument("--db", type=Path, default=None, help="Session-stream SQLite path (only with --local).")
    parser.add_argument(
        "--local",
        action="store_true",
        help="Use the local SQLite store and warn that the lease is not visible to the fleet.",
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Repository root for handoff status.")
    commands = parser.add_subparsers(dest="command", required=True)

    for name, help_text in (
        ("open", "Open a driver lease and emit its bootstrap capsule."),
        ("claim", "Claim a remote driver lease and emit its bootstrap capsule."),
    ):
        open_driver = commands.add_parser(name, help=help_text)
        _add_driver_identity(open_driver)
        open_driver.add_argument("--lineage-id", required=True)
        open_driver.add_argument("--ttl-seconds", type=int, default=900)
        open_driver.add_argument("--session-id", default=None)
        open_driver.add_argument("--lease-id", default=None)
        open_driver.add_argument("--digest-limit", type=int, default=20)

    for name, help_text in (
        ("resume", "Heartbeat an exact inherited driver lease and emit a capsule."),
        ("heartbeat", "Heartbeat an exact inherited driver lease."),
        ("close", "Close an exact inherited driver lease."),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--role", required=True, choices=tuple(LaunchRole))
        if name == "resume":
            command.add_argument("--digest-limit", type=int, default=20)

    handoff = commands.add_parser("handoff", help="Append one typed remote handoff entry.")
    handoff.add_argument("--role", required=True, choices=tuple(LaunchRole))
    handoff.add_argument("--type", required=True, choices=tuple(entry.value for entry in EntryType))
    handoff.add_argument("--body", required=True)
    handoff.add_argument("--idempotency-key", required=True)
    handoff.add_argument("--digest-limit", type=int, default=20)

    release = commands.add_parser("release", help="Release an exact lease or an explicitly attributed force lease.")
    release.add_argument("--role", required=True, choices=tuple(LaunchRole))
    release.add_argument(
        "--force",
        action="store_true",
        help="Attributed operator release of the stream's active lease; runs only on the Monitor host.",
    )
    release.add_argument("--stream", default=None)
    release.add_argument("--actor-agent", default=None)
    release.add_argument("--actor-host-id", default=None)
    release.add_argument("--reason", default=None)

    capsule = commands.add_parser(
        "capsule",
        help="Render a read-only capsule; drivers use the exact environment lease without renewal.",
        description="Reconcile the exact launcher environment lease for drivers without renewal; workers receive no lease.",
    )
    capsule.add_argument("--role", required=True, choices=tuple(LaunchRole))
    capsule.add_argument("--stream", required=True)
    capsule.add_argument("--digest-limit", type=int, default=20)

    worker_env = commands.add_parser(
        "worker-env",
        help="Print SESSION_STREAM_* metadata; --all prints a redacted full environment.",
        description=(
            "Print non-credential SESSION_STREAM_* metadata. Use --all or "
            "LEARN_UK_SECRETS_OK=1 for a redacted full environment."
        ),
    )
    worker_env.add_argument("--all", action="store_true", help="Include all environment keys after redaction.")

    trust = commands.add_parser(
        "claude-trust",
        help="Check or pre-trust a workspace in the selected Claude config; prints only the outcome.",
        description=(
            "Find WORKSPACE trusted in the Claude config that CLAUDE_CONFIG_DIR selects, or record the trust "
            "Claude Code's folder-trust dialog would; refuse with a typed reason (exit 4) otherwise."
        ),
    )
    trust.add_argument("--workspace", required=True, help="The workspace's physical path.")
    trust.add_argument("--check", action="store_true", help="Read only: report would-pre-trust instead of writing.")
    return parser


def _add_driver_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--role", required=True, choices=tuple(LaunchRole))
    parser.add_argument("--stream", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--harness", required=True)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--process-id", required=True, type=int)
    parser.add_argument("--task-id", default=None)
    parser.add_argument("--host-id", default=None)


def _resolve_default_host_id() -> str:
    """Return this process's resolved opaque host id, never the raw env string."""
    from lu_machinery.api.occupancy_local import resolve_launcher_host_id
    return resolve_launcher_host_id()


def main(argv: list[str] | None = None) -> int:
    """Run one lifecycle action and render only JSON to stdout."""
    args = build_parser().parse_args(argv)
    if args.command == "worker-env":
        include_all = args.all or os.environ.get("LEARN_UK_SECRETS_OK") == "1"
        print(json.dumps(worker_environment(os.environ, include_all=include_all), ensure_ascii=False, sort_keys=True))
        return 0
    if args.command == "claude-trust":
        try:
            outcome = claude_workspace_trust(args.workspace, os.environ, write=not args.check)
        except ClaudeTrustRefusedError as exc:
            print(f"session-supervisor: {exc}", file=sys.stderr)
            return 4
        print(f"claude workspace trust: {outcome}")
        return 0

    if args.local:
        print("LOCAL-ONLY LEASE — not visible to the fleet", file=sys.stderr)
        supervisor = SessionSupervisor(SessionStreamStore(SessionStreamDatabase(args.db)), repo_root=args.repo_root)
    else:
        supervisor = SessionSupervisor(None, repo_root=args.repo_root, remote=RemoteEpicClient())
    try:
        if args.command in {"open", "claim"}:
            holder = LeaseHolder(
                agent=args.agent,
                harness=args.harness,
                instance_id=args.instance_id,
                process_id=args.process_id,
                task_id=args.task_id,
                host_id=None if args.local else (args.host_id or _resolve_default_host_id()),
            )
            lease = supervisor.open_driver(
                role=args.role,
                stream_id=args.stream,
                holder=holder,
                lineage_id=args.lineage_id,
                ttl_seconds=args.ttl_seconds,
                session_id=args.session_id,
                lease_id=args.lease_id,
            )
            payload = supervisor.build_capsule(
                role=args.role, stream_id=args.stream, lease=lease, digest_limit=args.digest_limit
            ).as_dict()
        elif args.command in {"resume", "heartbeat", "close"}:
            lease = lease_from_environment()
            if args.command == "resume":
                renewed = supervisor.resume_driver(role=args.role, lease=lease)
                payload = supervisor.build_capsule(
                    role=args.role,
                    stream_id=renewed.stream_id,
                    lease=renewed,
                    digest_limit=args.digest_limit,
                ).as_dict()
            elif args.command == "heartbeat":
                renewed = supervisor.heartbeat_driver(role=args.role, lease=lease)
                payload = {"action": "heartbeat", "stream_id": renewed.stream_id, "expires_at": renewed.expires_at}
            else:
                payload = {
                    "action": "close",
                    "stream_id": lease.stream_id,
                    "state": supervisor.close_driver(role=args.role, lease=lease),
                }
        elif args.command == "handoff":
            payload = supervisor.handoff_driver(
                role=args.role,
                lease=lease_from_environment(),
                entry_type=args.type,
                body=args.body,
                idempotency_key=args.idempotency_key,
                digest_limit=args.digest_limit,
            )
        elif args.command == "release":
            if args.force:
                payload = supervisor.force_release_driver(
                    role=args.role,
                    stream_id=args.stream,
                    actor_agent=args.actor_agent,
                    actor_host_id=args.actor_host_id,
                    reason=args.reason,
                )
            else:
                payload = supervisor.release_driver(role=args.role, lease=lease_from_environment())
        else:
            payload = supervisor.build_capsule(
                role=args.role,
                stream_id=args.stream,
                digest_limit=args.digest_limit,
                lease=lease_from_environment() if args.role == LaunchRole.DRIVER else None,
            ).as_dict()
    except (SessionStreamError, SessionStreamDatabaseError, SupervisorError, RemoteSupervisorError, ValueError) as exc:
        print(f"session-supervisor: {exc}", file=sys.stderr)
        return 4
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
