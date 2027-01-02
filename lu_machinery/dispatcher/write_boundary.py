"""OS boundary for native read-only review dispatches and Savant runs (#423, #100, #898).

Write workers run directly in their dispatch worktrees, except Savant: its write run edits a
private copy of the published view, and the launcher turns the edits into a patch after it
exits (``_Boundary._draft``; docs/runbooks/savant.md). Native read-only providers run under
bubblewrap, reusing agy_sandbox's canary, Sources relay and GitHub read relay. The worktree,
Git metadata and public checkouts are read-only mounts. HOME and temporary runtime state are
private. Declared outputs, the selected provider's refreshable login and the host test pool's
ticket directories and lock files are writable.
GitHub credentials are masked and direct GitHub egress is refused. The host broker admits
named GitHub reads with launch-bound scope, one optional Fleet question and one final result to the dispatcher.

Every containment probe must pass before the provider starts. Setup or canary failure refuses
the run; nothing falls back to an uncontained launch. The receipt records the read-only proof.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

from lu_machinery import host_context
from lu_machinery.ai_agent_bridge.routing_guard import SAVANT_PROVIDER
from lu_machinery.common import json_depth, test_slots
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.common.repo_root import (
    machinery_path,
    main_checkout_root,
    project_interpreter,
)
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.common.scratch import ensure_scratch_root
from lu_machinery.dispatcher import agy_sandbox
from lu_machinery.dispatcher.agy_sandbox import REFUSED, Refused, _now, _remove, _write_private, _write_receipt
from lu_machinery.dispatcher.environment import (
    PLACED_BOUNDARY_KEY_ENV,
    write_boundary_scratch_name,
    write_boundary_scratch_path,
    write_boundary_scratch_tmp,
)
from lu_machinery.dispatcher.providers import is_ukrainian_content_task
from lu_machinery.git_durability import apply_git_durability_env
from lu_machinery.ops.page_browser import HostBrowser, PageBrowserError
from lu_machinery.review.language_lane import is_ukrainian_review

_PACKAGE = Path(__file__).absolute().parents[1].name
SCHEMA = 1
RECEIPT_SUFFIX = ".write-boundary.json"
# Host-only source of the placed unit's state projection. The original file stays masked.
PLACEMENT_HOST_CONTEXT_ENV = "LU_PLACEMENT_HOST_CONTEXT_SOURCE"
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    f"from {_PACKAGE}.dispatcher.write_boundary import main; raise SystemExit(main(sys.argv[2:]))"
)
_PROJECTED = {
    "canary.py": machinery_path("dispatcher/agy_canary.py"),
    "forwarder.py": machinery_path("agent_runtime/attempt_forwarder.py"),
    "sources-stdio.py": machinery_path("agent_runtime/attempt_proxy.py"),
}
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Private tmpfs inside: host sockets below these roots, including ones created after launch, are absent.
_MASKED_ROOTS = (Path("/tmp"), Path("/run"), Path("/dev/shm"))
# Loopback services a worker must not reach (Monitor API, Sources, SSH); the namespace has no loopback route.
_LOOPBACK_PORTS = (22, 8765, 8766)
_CANARY_TIMEOUT = 60
_GIT_TIMEOUT = 300
# The primary's own Git state, kept read-only inside.
_PRIMARY_GIT_FILES = ("HEAD", "index", "config", "packed-refs", "hooks")
# Data roots outside HOME (decision A4): other users' homes and root's, service data, mounts, removable media,
# add-on packages and the shared persistent temporary directory, which holds every task's scratch (FHS 3.0
# §3.8, §3.14, §3.17, §3.11, §3.12, §3.13, §5.15). Each is an empty read-only tmpfs inside; the run's own
# paths below them are restored on top, and so is every /opt/<package> its PATH resolves into.
_DATA_ROOTS = (Path("/home"), Path("/root"), Path("/srv"), Path("/mnt"), Path("/media"), Path("/opt"), Path("/var/tmp"))
# HOME is an overlay whose lower layer is empty but for these toolchain locations, restored read-only: CLI entry
# points, npm global packages and the provider CLIs' and uv's own installations (XDG base directories).
_HOME_TOOLCHAIN = (".local/bin", ".local/lib", ".local/share/claude", ".local/share/cursor-agent",
                   ".local/share/uv/python", ".local/share/uv/tools")
# Private runtime state inside a restored public checkout, emptied inside: task records, agent and lease state,
# session handoffs, telemetry, secrets and local configuration, Fleet databases, logs and other tasks'
# worktrees. The run's own task records and worktree are restored on top.
# A checkout's ``.claude`` settings stay: Claude Code loads them and its launch guard binds them (#10619).
_CHECKOUT_PRIVATE = ("batch_state", ".agent", ".secrets", ".runtime", ".deploy-state", ".pids", ".codex", ".gemini",
                     ".mcp", ".env", ".worktrees", "logs", "docs/session-state", "data/telemetry",
                     "fleet_comms.db", ".fleet_comms.db", "comms.sqlite3")
# The selected Claude login's own state that its launch guard binds (#10619) and the CLI reads at start: projected
# as private copies into HOME's lower layer, so the CLI may rewrite them in the discarded upper layer. Only the
# guard's ``env`` map and account and organisation ids of the global config are copied.
_CLAUDE_LOGIN_FILES = ("settings.json", ".config.json")
_CLAUDE_GLOBAL_CONFIG = ".claude.json"
_MAX_LOGIN_FILE = 4 << 20
# The canary checks at most this many hidden host paths (other credentials, private state) for absence, and at
# most the second number in one directory.
_MAX_HIDDEN_PROBES = 1000
_MAX_PROBES_PER_DIRECTORY = 128


_TEST_SLOT_SETTINGS = frozenset({
    "CI", test_slots.SCRATCH_ROOT_ENV, test_slots.ENABLE_ENV, test_slots.COUNT_ENV, test_slots.WAIT_ENV,
    test_slots.DIR_ENV,
})
# The dispatcher's own configuration the launcher needs on the host (roots, scratch, task store, Fleet plane,
# interpreter, user bus). The provider's environment is minimal (``environment.child_env``), so the launcher gets
# these as ``--host-env NAME=VALUE`` and applies them to itself only. The provider gets separate, validated
# test-slot settings. No credential is ever one of these values.
_PLACED_FLEET_ENV = ("LU_FLEET_COMMS_RELAY", "LU_FLEET_COMMS_SSH_CONFIG")
_HOST_CONTEXT = frozenset({
    "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LEARN_UKRAINIAN_GITHUB_SLUG", "LEARN_UKRAINIAN_STATE_ROOT",
    "LEARN_UKRAINIAN_PYTHON", "LU_PRODUCT_ROOT", "LU_SCRATCH_ROOT", "LU_RUNTIME_TMP_BASE_ROOT", "LU_TASKS_DIR",
    "FLEET_COMMS_ROOT", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
    "XDG_CACHE_HOME", "XDG_DATA_HOME", "GH_CONFIG_DIR", "DELEGATE_MONITOR_API", "LU_DISPATCH_ISOLATION",
    "LU_OPSEC_NEEDLES_FILE", PLACEMENT_HOST_CONTEXT_ENV, "LU_AGY_ACCOUNTS_FILE", "LU_CONFIG_DIR",
}) | _TEST_SLOT_SETTINGS
# Host settings whose empty value is itself the setting: an empty AGY binding override means the fleet has no
# bound AGY account (agy_accounts.ACCOUNTS_FILE_ENV), so it is passed and applied as empty, never dropped.
_HOST_EMPTY_IS_SET = frozenset({"LU_AGY_ACCOUNTS_FILE"})
# A provider may point these at its own private, empty roots (the Savant route does). The launcher's host steps
# (gh and the masks of its credential stores) always take the dispatcher's values, an empty value meaning unset;
# the provider keeps its own.
_HOST_ROOTS = frozenset({"XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"})
# The root settings the host binding canonicalizes (``environment.canonical_host_roots``, #2067). The launcher's host
# steps use the validated value: a provider value that differs is replaced (an empty value meaning unset), and a
# matching one is not repeated. The provider keeps its own.
_BOUND_ROOTS = frozenset({"LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LU_PRODUCT_ROOT"})

# Native read-only workers use the host broker for named GitHub reads and their Fleet exchange.
BROKER_ENV = "LU_WRITE_BOUNDARY_BROKER"
_BROKER_VERBS = ("fleet-usage", "github-read", "fleet-publish", "fleet-deliveries", "test-slots-release-verify", "page-browser")
AGY_REVIEW_BROKER_ENV = "LU_AGY_REVIEW_BROKER"
_AGY_PUBLISH_VERBS = ("fleet-publish", "fleet-deliveries", "page-browser")
_AGY_TURN_VERBS = ("turn-dispatch", "turn-cancel", "test-slots-release-verify", "supervisor-liveness")
_AGY_REVIEW_VERBS = ("review-dispatch", "review-wait", "helper-dispatch", "test-slots-release-verify", "supervisor-liveness")
_SLOTS_VERIFY_VERBS = ("test-slots-release-verify",)
# Read-only host probes that keep no state: a caller may repeat them, so they skip replay tracking.
_STATELESS_VERBS = frozenset({"test-slots-release-verify", "supervisor-liveness"})
_MAX_RELEASE_VERIFY_RECORDS = 16
_FLEET_CHANNEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_MAX_FINAL_BODY = 64 << 10
# Named reads of the worker's own repository (the publisher's fixed GET templates); no security-alert reads.
GITHUB_READS = frozenset({"pull", "pr-files", "commits", "commit", "comments", "reviews", "timeline", "issue",
                          "checks", "check-annotations", "run", "jobs"})
# A private repository's github-read is the authorized PR (by its number) and its checks (by its head commit) only;
# reads by any other id (another PR or issue, a workflow run, a check run) are refused.
_PRIVATE_PR_READS = frozenset({"pull", "pr-files", "commits", "comments", "reviews", "timeline", "issue"})
_PRIVATE_SHA_READS = frozenset({"checks", "commit"})
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
# Direct GitHub egress is refused; the host read relays carry no write authority.
GITHUB_DOMAINS = ("github.com", "ghcr.io")
_GITHUB_META_KEYS = ("web", "api", "git", "packages")
_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")
_MAX_REQUEST = 1 << 20
# The launcher's own directory appears inside at this short fixed path on the private /run (below the
# sockaddr_un length limit), read-only and as a mount point, so no worker can rename, remove or replace it or
# anything below it: the broker socket, the Sources relay socket and the projected Sources byte proxy. The MCP
# stdio command a provider names (``sources_command``) is therefore a constant, and no MCP file is read.
_INSIDE = "/run/lu-write-boundary"
_BROKER_INSIDE = "/run/lu-write-boundary/broker.sock"
_SOURCES_INSIDE = "/run/lu-write-boundary/sources.sock"
# The one writable directory there: the sockets of the page-check browser the broker starts (``ops/page_browser``).
PAGE_BROWSER_INSIDE = Path(_INSIDE, "page-browser")
_SOURCES_STDIO_INSIDE = "/run/lu-write-boundary/sources-stdio.py"
# The task-local CODEX_HOME the launcher projects into the run's private scratch, beside its TMPDIR.
_CODEX_HOME = "codex-home"
# Cursor reads the relay definition from a read-only file below HOME. Claude receives it in argv,
# and Codex reads it from its task-local CODEX_HOME.
_SOURCES_MCP = "sources-mcp.json"
_CURSOR_MCP_HOME = ".cursor/mcp.json"
_SOURCES_MCP_ROUTES = ("claude", "codex", "cursor", "opencode")
# A read-only route's egress proxy answers GET reads of the Monitor API's read routes (``agy_sandbox.MONITOR_READS``,
# #2468) only when this says so; read-only AGY's own boundary always does. The journal covers every registered
# project, private ones included, so only the Claude and Codex subscription logins read it: never their API-key
# accounts, OpenCode's DeepSeek, OpenRouter, Gemini and OpenAI key routes, Cursor Auto or Grok (rules core P8,
# classify route and data).
def monitor_reads_eligible(spec) -> bool:
    """Whether ``spec``'s route reads the Monitor: a Claude or Codex subscription login (an unknown label: no)."""
    from lu_machinery.agent_runtime.attempt_boundary import (
        claude_subscription_labels,
        codex_review_subscriptions,
        resolve_claude_account_label,
    )
    from lu_machinery.agent_runtime.codex_accounts import resolve_codex_account_label

    try:  # each resolver refuses an unknown label with a ValueError (ClaudeAccountRefused, CodexAccountRefused)
        if spec.agent == "claude":
            return resolve_claude_account_label(spec.claude_account) in claude_subscription_labels()
        if spec.agent == "codex":
            return resolve_codex_account_label(spec.codex_account) in codex_review_subscriptions()
    except ValueError:
        return False
    return False
# A public Savant run's tools read only this read-only snapshot of the published start commit (designated
# approval, Savant tool conditions C1-C4): regular files, none of whose path components names Git metadata, an
# environment file, a key or credential store, or an instruction or config file OpenCode loads by itself.
SNAPSHOT_INSIDE = "/run/lu-write-boundary/snapshot"
_SNAPSHOT_EXCLUDED = re.compile(
    r"\.git|\.gitconfig|\.env.*|.*\.env|\.?secrets?(\..*)?|\.ssh|\.gnupg|\.aws|\.docker|\.kube|\.netrc"
    r"|\.npmrc|\.pypirc|\.mcp\.json|\.git-credentials|\.?credentials(\..*)?|id_(rsa|dsa|ecdsa|ed25519)(\..*)?"
    r"|.*\.(pem|key|p12|pfx|jks|keystore|kdbx|gpg|asc)|auth\.json|agents\.md|claude\.md|context\.md"
    r"|opencode\.jsonc?|\.opencode",
    re.IGNORECASE)
# Content a snapshot file must not carry: a private key block or a known provider token format.
_SNAPSHOT_SECRET = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{60,}"
    rb"|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})")
MAX_READ_PATHS = 64
MAX_SNAPSHOT_FILES = 20_000
# A write run's view nests at most this deep; the draft reopens each directory from the root one component at a
# time, so this keeps the host's work after the run linear in the entry count.
MAX_VIEW_DEPTH = 64
# A write run's view holds at most this many files and directories, at snapshot time and when its draft is read.
MAX_VIEW_ENTRIES = 2 * MAX_SNAPSHOT_FILES
# A write run's view paths are at most this many bytes, so every path a draft holds can be created in a landing
# checkout, whose absolute paths add the checkout's own location (Linux PATH_MAX is 4096 bytes in all).
MAX_VIEW_PATH_BYTES = 1024
# A write run's draft changes, adds or deletes at most this many files: a bounded mechanical fix. The bound keeps
# the draft's Git steps and the paths its receipt and task record carry small.
MAX_DRAFT_PATHS = 256
# The task-record field name of a draft's path list once ``verify`` moves a long one to a task artifact (#1927).
DRAFT_PATHS_FIELD = "write_boundary_import_paths"
# The recursive tree listing, excluded and skipped entries included, is read up to this size (about 16 times what
# MAX_SNAPSHOT_FILES records of ordinary paths need), so the launcher's memory before the caps apply is bounded too.
MAX_TREE_LISTING_BYTES = 16 * 1024 * 1024
# Cursor gives a workspace's own ``.cursor/mcp.json`` precedence over HOME's for a server of the same name, and the
# product's names ``sources`` at a loopback URL the boundary refuses, so Cursor's relay entry has a name of its own.
_CURSOR_SOURCES_SERVER = "sources-relay"
# A read-only Gemini run's two private host files, by option: the probe of each is reported under its label.
_GEMINI_PRIVATE = {"gemini_api_key_file": "<gemini-api-key-file>",
                   "gemini_api_accounts_file": "<gemini-api-accounts-file>"}
# A read-only Cursor run's permission profile (``providers.cursor.read_only_cli_config``): Cursor reads per-command
# rules only from this file and rewrites it at every start through a temporary file beside it, so it is a private
# copy in HOME's lower layer, as the Claude login's copies are: Cursor's rewrite lands in the discarded upper layer.
_CURSOR_CLI_CONFIG_HOME = ".cursor/cli-config.json"
_BROKER_TIMEOUTS = {"gh": 120, "fleet-publish": 30, "fleet-deliveries": 30, "turn-dispatch": 300,
                    "turn-cancel": 30, "review-dispatch": 300, "review-wait": 120}
_BROKER_TIMEOUTS["fleet-usage"] = _BROKER_TIMEOUTS["fleet-deliveries"]  # Both are bounded Fleet relay reads.
_BROKER_TIMEOUTS["helper-dispatch"] = _BROKER_TIMEOUTS["review-dispatch"]  # the same host step, a read-only start
_PAGE_BROWSER_START_S = 45  # not-a-parameter: bounds one browser start, below the client's own wait
# Connections the broker serves at once; further requests wait in the listen backlog.
_BROKER_CONNECTIONS = 8


def sources_command() -> list[str]:
    """The MCP stdio argv that reaches the launcher's read-only Sources relay from inside the boundary.

    The launcher runs the provider with this interpreter and binds its proxy and the relay socket at these
    fixed paths.
    """
    return [str(Path(sys.executable).resolve(strict=True)), "-I", _SOURCES_STDIO_INSIDE, _SOURCES_INSIDE]


def codex_home_config() -> str:
    """The task-local CODEX_HOME's ``config.toml``: Sources startup policy and one stdio server.

    The user's own configuration is not a layer of the run, so no MCP server, connector or transport key it
    defines can merge into this one. The dispatcher's argv adds the Sources tool policy and disables apps.
    """
    command, *args = sources_command()
    return "\n".join([
        "# Task-local CODEX_HOME projected by the write boundary: the Sources relay only.",
        # The default one-second grace can omit the still-starting relay from the first model turn.
        # Zero waits for startup or the existing server timeout; Sources stays optional on failure.
        "mcp_optional_startup_grace_ms = 0",
        "[mcp_servers.sources]",
        f"command = {json.dumps(command)}",
        "args = [" + ", ".join(json.dumps(arg) for arg in args) + "]",
        "",
    ])


def cursor_sources_mcp_config() -> str:
    """Cursor's task-local MCP file naming only the Sources relay."""
    command, *args = sources_command()
    config = {"mcpServers": {_CURSOR_SOURCES_SERVER: {"type": "stdio", "command": command, "args": args}}}
    return json.dumps(config, indent=2) + "\n"


def _interpreter_root() -> Path:
    """The installation ``sources_command``'s interpreter runs from (binary and standard library)."""
    interpreter = Path(sources_command()[0])
    prefix = Path(sys.base_prefix).resolve()
    return prefix if interpreter.is_relative_to(prefix) else interpreter.parent


def broker_path() -> str | None:
    """The broker socket when this process runs inside a write boundary, else None."""
    return os.environ.get(BROKER_ENV) or None


def broker_call(verb: str, payload: dict, *, path: str | None = None, timeout: float | None = None) -> dict:
    """Send one request to the launcher's broker; the reply holds ``returncode``, ``stdout`` and ``stderr``.

    ``timeout`` bounds each socket step and raises ``TimeoutError``; by default a verb may take as long as it needs.
    """
    import socket

    endpoint = path or broker_path()
    if endpoint is None:
        raise RuntimeError("not inside a write boundary")
    request = json.dumps({"verb": verb, "request_id": uuid.uuid4().hex, "payload": payload}).encode()
    if len(request) > _MAX_REQUEST:
        return {"returncode": 2, "stdout": "", "stderr": "write boundary broker: the request is too large\n"}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        # A per-task socket can sit beyond the AF_UNIX pathname limit.
        directory, name = os.path.split(endpoint)
        if path is not None and directory:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                connection.connect(f"/proc/self/fd/{fd}/{name}")
            finally:
                os.close(fd)
        else:
            connection.connect(endpoint)
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := connection.recv(65536):
            chunks.append(chunk)
    try:
        reply = json_depth.loads(b"".join(chunks), max_depth=512)
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        return {"returncode": 1, "stdout": "", "stderr": "write boundary broker: no reply\n"}
    return reply


def unavailable() -> str | None:
    """Why this host cannot start the write boundary, or None (bubblewrap on Linux, as for AGY)."""
    return agy_sandbox.unavailable()


def receipt_file(task_file: Path) -> Path:
    return task_file.with_suffix(RECEIPT_SUFFIX)


def sources_capture_path(task_root: Path, task_id: str, run_nonce: object) -> Path:
    """The host-only Sources trace of one Ukrainian review run by native Claude or by Neon on the Gemini API."""
    if not _TASK_ID.fullmatch(task_id) or not isinstance(run_nonce, str) or not re.fullmatch(r"[a-f0-9]{32}", run_nonce):
        raise ValueError("invalid Sources capture identity")
    return task_root / "logs" / f"{task_id}.{run_nonce}.sources.jsonl"


class _Cancelled(Refused):
    """The launcher's SIGTERM: the run ends as interrupted, whatever step it reached."""


def draft_patch(task_file: Path) -> Path:
    """Where a Savant write run's patch is kept, beside its task record; only a run settled ``done`` has one."""
    return task_file.with_suffix(".patch")


def scratch(task_id: str, *, placed_key: str | None = None) -> Path:
    return ensure_scratch_root() / write_boundary_scratch_name(task_id, placed_key=placed_key)


def scratch_tmp(task_id: str, *, placed_key: str | None = None) -> Path:
    """The read-only boundary's private ``TMPDIR`` for ``task_id`` without creating any directory."""
    return write_boundary_scratch_tmp(task_id, placed_key=placed_key)


def discard(task_id: str, *, placed_key: str | None = None) -> str | None:
    """Remove the scratch of a launcher that was killed before its own cleanup; never raises."""
    try:
        _remove(write_boundary_scratch_path(task_id, placed_key=placed_key))
    except (OSError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"[:300]
    return None


def discard_placed(placed_key: str) -> str | None:
    """Remove only one placed launch's ``placed-boundary-<h>-<n>`` scratch; never raises."""
    return discard("placed", placed_key=placed_key)


def credential_files(agent: str, env: dict[str, str]) -> list[Path]:
    """Provider credentials a token refresh rewrites; they stay writable so a refresh is not lost.

    Each is a regular file the CLI rewrites in place, or the login directory of a CLI that saves through a
    temporary sibling renamed over its file (a bound file is a mount point, and a rename onto it fails with EBUSY).
    A login directory is bound from a task-local copy and its login file saved back after the run (``_save_login``).
    """
    home = Path(env.get("HOME") or Path.home())
    if agent in {"cursor", "grok"}:  # unified Grok Build 2.x stores the Cursor sign-in under ~/.grok
        login = home / ".grok"
        auth = login / "auth.json"
        return [login] if auth.is_file() and not login.is_symlink() and not auth.is_symlink() else []
    if agent == "claude":
        candidates = [Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude") / ".credentials.json"]
    elif agent == "codex":
        candidates = [Path(env.get("CODEX_HOME") or home / ".codex") / "auth.json"]
    elif agent == "agy":
        from lu_machinery.agent_runtime.review_mcp import _real_agy_token

        candidates = [_real_agy_token()]
    elif agent == "opencode":
        candidates = [home / ".local" / "share" / "opencode" / "auth.json"]
    else:
        candidates = []
    return [path for path in candidates if path.is_file() and not path.is_symlink()]


# The login file of a login directory credential (Cursor's, Grok's), and the largest one the boundary copies either way.
_LOGIN_FILE = "auth.json"
_MAX_LOGIN_BYTES = 64 * 1024


def _read_login(directory: Path) -> bytes:
    """The login file below ``directory``: a regular file we own, opened without following a link or blocking on a
    FIFO, at most ``_MAX_LOGIN_BYTES`` and a JSON object. Raises ``ValueError`` with a fixed reason, never content."""
    try:
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            descriptor = safe_open_below(parent, _LOGIN_FILE, os.O_RDONLY, blocking=False)
        finally:
            os.close(parent)
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(_MAX_LOGIN_BYTES + 1)
    except UnsafeEntryError:
        raise ValueError("not_a_regular_file") from None
    except OSError as exc:
        raise ValueError(f"unreadable_{type(exc).__name__}") from None
    if len(data) > _MAX_LOGIN_BYTES:
        raise ValueError("over_size_limit")
    try:
        login = json_depth.loads(data, max_depth=64)
    except (ValueError, RecursionError):
        raise ValueError("not_json") from None
    if not isinstance(login, dict):
        raise ValueError("not_a_json_object")
    return data


# Login fields that name the account, not its tokens: a refresh never changes them (Grok's per-issuer credential).
_LOGIN_IDENTITY_FIELDS = frozenset({"user_id", "email", "oidc_issuer", "oidc_client_id", "auth_mode"})


def _same_shape(before: object, after: object) -> bool:
    """Whether ``after`` keeps ``before``'s shape at every depth: the same object keys, list lengths and JSON types,
    identity fields unchanged, and no string emptied."""
    if isinstance(before, dict):
        return isinstance(after, dict) and before.keys() == after.keys() and all(
            before[key] == after[key] if key in _LOGIN_IDENTITY_FIELDS else _same_shape(before[key], after[key])
            for key in before)
    if isinstance(before, list):
        return isinstance(after, list) and len(before) == len(after) and all(
            _same_shape(item, other) for item, other in zip(before, after, strict=True))
    if isinstance(before, str):
        return isinstance(after, str) and (bool(after) or not before)
    return type(before) is type(after)


def _refresh_shaped(original: bytes, data: bytes) -> bool:
    """Whether ``data`` only refreshes the ``original`` login (``_same_shape``): token values may change, the account
    and the structure may not. Both are logins ``_read_login`` accepted (JSON objects within its bounds)."""
    before, after = (json_depth.loads(login, max_depth=64) for login in (original, data))
    return _same_shape(before, after)


# A verified save keeps the host's previous login beside it, so a bad save is undone by renaming this back over
# ``auth.json``, never by signing in again.
_LOGIN_BACKUP = f"{_LOGIN_FILE}.known-good"


def _replace_below(parent: int, name: str, data: bytes) -> None:
    """Write ``data`` to a fresh temporary sibling and rename it over ``name`` below the directory ``parent``, so a
    concurrent reader sees one whole file. Nothing already there (a FIFO, a link) is followed or waited on."""
    temporary = f".{name}.{uuid.uuid4().hex[:12]}.tmp"
    descriptor = safe_open_below(parent, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=parent)
        raise


def _login_verifier(args) -> Callable[[bytes], str | None] | None:
    """Return ``grok.verify_login`` for unified Grok Build 2.x routes (``--grok-build`` or ``--cursor-build``)."""
    if getattr(args, "grok_build", False) or getattr(args, "cursor_build", None) is not None:
        from lu_machinery.dispatcher.providers import grok

        return grok.verify_login
    return None


def _save_login(target: Path, copy: Path, original: bytes,
                verify: Callable[[bytes], str | None] | None = None) -> dict[str, str | bool]:
    """Save a login the run refreshed in its task-local ``copy`` back to the host login directory ``target``.

    Only what ``_read_login`` accepts is saved, and only a refresh of the original (``_refresh_shaped``): the run's
    agent and its tools can read and write the copy, so any other login it leaves there (another account, a
    stripped, extended or restructured one, at any depth) stays in the discarded copy (#2133). It goes to a fresh
    temporary sibling renamed over the host file, so a concurrent reader sees one whole login, and nothing the
    worker planted in its copy (a FIFO, a link) is followed, waited on or carried over.

    With ``verify`` (unified Grok Build 2.x, shared by both ``grok`` and ``cursor`` runs: its refresh tokens may
    rotate on use, so an unsaved refresh can leave the host login dead, and a saved bad one certainly does) a refresh
    is saved only under the host-wide lock on ``target``, one saver at a time (another waits for it; the holder's
    check is bounded and a dead holder's lock is released), only once ``verify`` accepts it (None, else its fixed
    reason), and only after the host's current login is kept as ``_LOGIN_BACKUP``. A failed check or a failed backup
    writes nothing. The result names a fixed reason, never content.
    """
    try:
        data = _read_login(copy)
    except ValueError as exc:
        return {"status": "refused", "reason": str(exc)}
    if data == original:
        return {"status": "unchanged"}
    if not _refresh_shaped(original, data):
        return {"status": "refused", "reason": "not_refresh_shaped"}
    try:
        parent = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        return {"status": "refused", "reason": f"host_write_failed_{type(exc).__name__}"}
    try:
        if verify is not None:
            fcntl.flock(parent, fcntl.LOCK_EX)  # host-wide: every run's save of this login takes it
            if (reason := verify(data)) is not None:
                return {"status": "refused", "reason": f"verification_failed_{reason}"}
            try:
                _replace_below(parent, _LOGIN_BACKUP, _read_login(target))
            except (ValueError, OSError, UnsafeEntryError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                return {"status": "refused", "reason": f"backup_failed_{reason}"}
        try:
            _replace_below(parent, _LOGIN_FILE, data)
        except (OSError, UnsafeEntryError) as exc:
            return {"status": "refused", "reason": f"host_write_failed_{type(exc).__name__}"}
    finally:
        os.close(parent)  # releases the lock
    return {"status": "saved", "verified": True, "backup": _LOGIN_BACKUP} if verify else {"status": "saved"}


def declared_outputs(spec, invocation) -> list[Path]:
    """Files outside the worktree the provider writes: its final message and AGY's write log."""
    outputs = [invocation.final_file] if invocation.final_file else []
    if spec.agent == "agy":
        outputs.append(spec.final_file.with_suffix(".log"))
    return [Path(path) for path in outputs]


def launcher(spec, invocation, task_file: Path, draft_fd: int | None = None, *,
             placement_launch: int | None = None, placement_networks: tuple[str, ...] = (),
             placement_state: Path | None = None, placed_key: str | None = None) -> list[str]:
    """The argv that runs ``invocation.argv`` inside the write boundary."""
    command = invocation.argv
    placed_agy = placement_launch is not None and spec.agent == "agy"
    if placed_agy:
        # AGY builds a local sandbox unconditionally. Only here, inside the peer's own launcher,
        # replace that exact wrapper with the placed boundary. Never return an uncontained invocation.
        prefix = agy_sandbox.launcher(spec, [])
        if command[:len(prefix) + 1] != [*prefix, "agy"]:
            raise ValueError("placement_agy_launcher_invalid")
        command = command[len(prefix):]
        command[command.index("--log-file") + 1] = str(spec.final_file.with_suffix(".log"))
    found = shutil.which(command[0], path=invocation.env.get("PATH")) if command else None
    if not found:
        raise ValueError(f"write_boundary_refused: the {spec.agent} executable was not found")
    argv = [
        sys.executable, "-I", "-c", _BOOTSTRAP, str(machinery_path("dispatcher/write_boundary.py").parents[2]),
        "--task-id", spec.task_id, "--worktree", str(spec.worktree),
        "--scratch", str(scratch(spec.task_id, placed_key=placed_key)),
        "--receipt", str(receipt_file(task_file)), "--mode", spec.mode,
    ]
    for path in declared_outputs(spec, invocation):
        argv += ["--output", str(path)]
    savant = spec.agent == "opencode" and spec.provider == SAVANT_PROVIDER
    openai_api = gemini_api = False
    if spec.agent == "opencode" and not savant:
        from lu_machinery.dispatcher.providers import opencode

        openai_api = opencode.is_openai_endpoint(spec.provider)
        gemini_api = opencode.is_gemini_endpoint(opencode.endpoint(spec.provider))
    if placement_launch is not None:
        if spec.mode != "read-only" or savant or openai_api or gemini_api or placement_state is None:
            raise ValueError("placement_boundary_unsupported")
        argv += ["--placement-launch", str(placement_launch), "--placement-state", str(placement_state)]
        argv += [arg for network in placement_networks for arg in ("--placement-github-network", network)]
    if spec.mode == "read-only" and not savant:
        # Local and placed routes share the artifact grant. Savant has no host broker, which the grant needs.
        argv.append("--task-artifacts")
    if openai_api:
        if spec.mode != "read-only":
            raise ValueError("write_boundary_refused: OpenAI API boundary launch requires read-only mode")
        from lu_machinery.dispatcher.providers import opencode

        # Only the selected account's validated key file enters the read-only view (read-only bind), never
        # ~/.local/share/opencode/auth.json or another account's key file.
        argv += ["--openai-api-key", "--credential", str(opencode.openai_api_key_file(spec.provider))]
    elif gemini_api:
        if spec.mode != "read-only":
            raise ValueError("write_boundary_refused: Gemini API boundary launch requires read-only mode")
        from lu_machinery.dispatcher.providers import opencode

        # The launcher's host relay reads the selected account's key; no key file or saved login enters the view.
        # The binding names every account's key file, so it stays out of the view too.
        argv += ["--gemini-api-key-file", str(opencode.gemini_api_key_file(spec.provider)),
                 "--gemini-api-accounts-file", str(opencode.gemini_api_accounts_file())]
    elif not savant and not placed_agy and spec.agent != "claude":
        for path in credential_files(spec.agent, invocation.env):
            argv += ["--credential", str(path)]
    if spec.agent == "claude":
        # The selected login (a labelled account's verified directory, set by ``admission.claude_launch``).
        home = Path(invocation.env.get("HOME") or Path.home())
        argv += ["--claude-login", str(Path(invocation.env.get("CLAUDE_CONFIG_DIR") or home / ".claude"))]
    if spec.agent == "codex":
        # The selected account's login: the only thing the task-local CODEX_HOME takes from the real one.
        home = Path(invocation.env.get("HOME") or Path.home())
        argv += ["--codex-auth", str(Path(invocation.env.get("CODEX_HOME") or home / ".codex") / "auth.json")]
    if (spec.mode == "read-only" and not savant and (placed_agy or spec.agent in _SOURCES_MCP_ROUTES)
            and (placement_launch is None or agy_sandbox.placed_sources_required(spec.agent, spec.options))):
        argv += ["--sources-mcp", spec.agent]
    if spec.mode == "read-only" and not savant and placement_launch is None and monitor_reads_eligible(spec):
        argv.append("--monitor-reads")
    if spec.agent == "cursor":
        from lu_machinery.dispatcher.providers.cursor import formal_review

        argv += ["--cursor-build", "legacy" if formal_review(spec) else "any"]
    if spec.agent == "grok":
        argv.append("--grok-build")
    if spec.options.get("pr"):
        # The task record's PR, frozen here: a private repository's github-read is that PR and its checks (#565).
        argv += ["--pr", str(spec.options["pr"])]
    if spec.agent == "codex" and spec.mode == "read-only":
        from lu_machinery.agent_runtime.read_only_tmp import dispatch_lease

        argv += ["--runtime", str(dispatch_lease(spec.task_id))]
    if savant:
        from lu_machinery.dispatcher.providers import opencode

        argv += ["--upload-ceiling", str(opencode.SAVANT_UPLOAD_MAX_BYTES), "--no-github-relays", "--no-sources-relay"]
        if opencode.savant_tools(spec.options.get("data_class")):
            argv += ["--snapshot-bytes", str(opencode.SAVANT_SNAPSHOT_MAX_BYTES)]
            argv += [arg for path in opencode.savant_read_paths(spec.options) for arg in ("--read-path", path)]
        if spec.mode == "workspace-write":
            # The run's deliverable: the launcher's patch of its owned-path edits, beside the task record
            # (docs/runbooks/savant.md). The scope is the record's, grants included; settlement checks it again.
            from lu_machinery.dispatcher import ownership, store

            owned = ownership.effective_scope(store.read(spec.task_id) or {})
            if not owned:
                raise ValueError("write_boundary_refused: a Savant write run needs owned paths")
            # The patch goes into the supervisor's unnamed file; only settlement of a done run names it.
            if draft_fd is None:
                raise ValueError("write_boundary_refused: a Savant write run needs its patch descriptor")
            argv += ["--draft-patch-fd", str(draft_fd)]
            argv += [arg for path in owned for arg in ("--owned-path", path)]
    from lu_machinery.dispatcher.environment import canonical_host_roots

    # The supervisor's roots, validated and canonicalized again before the launch (#2067).
    host_source = canonical_host_roots(os.environ)
    host = {name: host_source.get(name, "") for name in _HOST_CONTEXT
            if (host_source.get(name) and name not in invocation.env)
            or (name in (_HOST_ROOTS | _TEST_SLOT_SETTINGS) and name in invocation.env)
            or (name in _BOUND_ROOTS and invocation.env.get(name) != host_source.get(name))
            # The supervisor's AGY binding: the canary proves each bound account's login absent (_view_probes).
            or (name in _HOST_EMPTY_IS_SET and name in host_source and name not in invocation.env)}
    if placement_launch is not None:
        # The launcher checks the host binding before it masks peer data. Only the provider gets the private view.
        host["LU_TASKS_DIR"] = host_source.get("LU_TASKS_DIR", "")
        host.update({name: host_source[name] for name in _PLACED_FLEET_ENV if name in host_source})
    # The launcher starts with the provider's environment. Its own GitHub reads (the published address ranges, the
    # github-read relay) use the dispatcher's gh login, never gh under a provider's private config root, where it
    # reads anonymously and the client refuses it below the landing reserve. No GH_* variable reaches the provider.
    host["GH_CONFIG_DIR"] = os.environ.get("GH_CONFIG_DIR") or str(
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gh")
    for name in sorted(host):
        argv += ["--host-env", f"{name}={host[name]}"]
    return [*argv, "--", str(Path(found).absolute()), *command[1:]]


def verify(task_file: Path, task_id: str, mode: str = "read-only") -> tuple[dict, str | None]:
    """The boundary evidence and the refusal that fails the run, if any."""
    path = receipt_file(task_file)
    try:
        receipt = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, ValueError):
        return {"status": "missing"}, "write_boundary_unproven: no boundary receipt"
    if not isinstance(receipt, dict):
        return {"status": "missing"}, "write_boundary_unproven: the boundary receipt is not an object"
    summary = {key: receipt.get(key) for key in (
        "status", "reason", "mode", "argv_sha256", "bwrap", "returncode", "import", "cleanup", "broker",
        "sources", "test_slots", "codex_policy", "monitor_reads")}
    canary = receipt.get("canary")
    # Only the launcher's Boolean true proves containment; any other value, however truthy, does not.
    summary["canary_passed"] = isinstance(canary, dict) and canary.get("passed") is True
    if "cli_build" in receipt:  # the cursor-agent or grok build the run started, or was refused for
        summary["cli_build"] = receipt["cli_build"]
    if "session" in receipt:
        from lu_machinery.dispatcher import session_retention

        if validated := session_retention.validate_session_record(receipt.get("session")):
            summary["session"] = validated
    imported = summary["import"]
    if isinstance(imported, dict) and isinstance(imported.get("paths"), list):
        # One row per drafted file: a long list goes, whole and hash-bound, to the task's artifacts (#1927);
        # ``worker._savant_draft`` verifies it before use.
        from lu_machinery.dispatcher import store

        try:
            imported["paths"] = store.compact_file_rows(task_file, DRAFT_PATHS_FIELD, imported["paths"])
        except (OSError, ValueError) as exc:  # ValueError: a non-finite number, which no record may hold
            del imported["paths"]
            return summary, f"write_boundary_import_failed: the draft's path list was not recorded ({type(exc).__name__})"
    if receipt.get("schema") != SCHEMA or receipt.get("task_id") != task_id:
        return summary, "write_boundary_unproven: the receipt names another run"
    if receipt.get("mode") != mode:
        return summary, "write_boundary_unproven: the receipt names another mode"
    if "outside_writes" in receipt:
        from lu_machinery.dispatcher.change_report import OUTSIDE

        writes = receipt["outside_writes"]
        if not isinstance(writes, list) or not all(isinstance(s, str) and OUTSIDE.fullmatch(s) for s in writes):
            return summary, "write_boundary_unproven: invalid outside write inventory"
        summary["outside_writes"] = writes
    if receipt.get("status") != "ran" or not summary["canary_passed"]:
        return summary, f"write_boundary_refused: {receipt.get('reason') or receipt.get('status')}"
    if not isinstance(imported, dict):
        imported = {}
    # Only a write run (Savant's) can leave a draft patch; every other run changes nothing.
    if imported.get("status") not in ("unchanged", *(("drafted",) if mode == "workspace-write" else ())):
        reason = f": {imported['reason']}" if isinstance(imported.get("reason"), str) else ""
        return summary, f"write_boundary_import_failed: {imported.get('status')}{reason}"
    ceiling = receipt.get("upload_ceiling")
    if mode == "workspace-write" and not isinstance(ceiling, dict):
        # A write run always runs under a ceiling (its parser refuses one without it): no evidence is no proof.
        return summary, "write_boundary_unproven: the write run's receipt has no upload ceiling"
    if isinstance(ceiling, dict):
        summary["upload_ceiling"] = ceiling
        if ceiling.get("reached") is not False:
            return summary, (f"savant_upload_ceiling: the run tried to send more than {ceiling.get('limit')} bytes "
                             "upstream; the boundary cut the connection")
    if isinstance(receipt.get("snapshot"), dict):
        summary["snapshot"] = receipt["snapshot"]
    if "cli_build" in summary:
        build = summary["cli_build"]
        if not isinstance(build, dict) or build.get("stable") is not True:
            return summary, "write_boundary_unproven: the provider CLI build changed while the run set up or ran"
    if "gemini_api" in receipt:  # the host relay's evidence of the model Google served (#3162)
        from lu_machinery.dispatcher import gemini_api_relay

        summary["gemini_api"] = receipt["gemini_api"]
        return summary, gemini_api_relay.refusal(receipt["gemini_api"])
    return summary, None


def _git_remote(slug: str) -> tuple[str, list[str]]:
    """Scoped HTTPS destination for host settlement and cleanup, independent of the review broker."""
    from lu_machinery.common.git_credentials import verification_credentials

    url = f"https://github.com/{slug}.git"
    settings = verification_credentials(url)
    if not settings:
        raise Refused("the repository is not a registered github.com destination")
    return url, [arg for setting in settings for arg in ("-c", setting)]


def _git(cwd: Path, *args: str, git_dir: Path | None = None, network: bool = False) -> str:
    """Host Git with no user or system configuration, hooks or fsmonitor: nothing the worker wrote runs.

    ``network`` admits HTTPS for host settlement and branch cleanup; their credential is the scoped helper of
    ``git_credentials.verification_credentials``, the only credential configuration Git then has.
    """
    env = apply_git_durability_env({
        "PATH": os.defpath, "HOME": os.environ.get("HOME", "/"), "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0",
    })
    if network:  # gh, behind the scoped helper, finds the host login through its own configuration
        env.update({name: os.environ[name] for name in ("GH_CONFIG_DIR", "XDG_CONFIG_HOME") if os.environ.get(name)})
    command = list(args)
    while command[:1] == ["-c"] and len(command) >= 2:
        command = command[2:]
    # Clone transport is not publication authority. Verify the registry and bind credentials to
    # HTTPS, including when the protected origin uses SSH.
    if (network and command[:1] in (["push"], ["ls-remote"]) and len(command) >= 3
            and (match := _GITHUB_REMOTE.fullmatch(command[-2]))):
        command[-2], credentials = _git_remote(match.group(1))
        args = (*credentials, *command)
    git = "git"
    options = ["--no-replace-objects", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
               "-c", "push.followTags=false", "-c", "push.recurseSubmodules=no",
               "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
               *(["-c", "protocol.https.allow=always"] if network else []),
               *([f"--git-dir={git_dir}"] if git_dir else []), "-C", str(cwd)]
    if command[:1] == ["push"]:
        # Host settlement and branch cleanup share this exact-update scan. No worker hook is trusted, including
        # reference-transaction hooks, so the transport below always has hooks disabled.
        if (len(command) != 7 or command[:4] != ["push", "--quiet", "--no-verify", "--porcelain"]
                or not command[4].startswith("--force-with-lease=")):
            raise Refused("host push requires one exact update and lease")
        head, separator, branch = command[6].partition(":")
        target, expected_separator, remote = command[4].removeprefix("--force-with-lease=").partition(":")
        if (not separator or (head and not is_commit_id(head)) or not branch.startswith("refs/heads/")
                or not expected_separator or target != branch or (remote and not is_commit_id(remote))
                or (not head and not remote)):
            raise Refused("host push requires one exact update and lease")
        update = (f"{branch if head else '(delete)'} {head or '0' * len(remote)} "
                  f"{branch} {remote or '0' * len(head)}\n").encode()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                f"from {_PACKAGE}.opsec.git_push import main; "
                "raise SystemExit(main(sys.argv[2:4], stdin=sys.stdin.buffer.read(), chain=lambda *_: 0, "
                "transport=sys.argv[4]))")
        package_parent = str(machinery_path("dispatcher/write_boundary.py").parents[2])
        # The scan describes the transport below and nothing else. It runs every Git query, the private route
        # proof included, with the transport's absolute Git, its environment and its leading options (the fixed
        # settings above, then the request's credentials or own settings), so it reads exactly the configuration
        # the push reads: no global, system or command-scope host setting can mask an unverified route (#565).
        # It receives the URL as Git's hook would for a URL push (as the remote name too) and treats one that a
        # rewrite would redirect as untrusted. The scanner keeps its own process environment for its lookups only.
        git = shutil.which("git", path=env["PATH"]) or ""
        if not os.path.isabs(git):
            raise Refused("host push requires an absolute host Git")
        transport = json.dumps({"git": git, "environment": env, "options": [*options, *args[:len(args) - len(command)]]})
        # Fixed isolated interpreter and scanner code; input is the validated update above, never a shell command.
        # Its last argument is data the scanner parses as JSON (Transport.from_json), never a command or option.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        scanned = subprocess.run(
            [sys.executable, "-I", "-c", code, package_parent, command[5], command[5], transport],  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
            cwd=cwd, input=update, capture_output=True, timeout=_GIT_TIMEOUT, check=False,
        )
        if scanned.returncode:
            raise Refused(scanned.stderr.decode("utf-8", "replace") or "host push scan refused")
    # Fixed argv: "git", or for a push the absolute Git the scan verified, resolved from the fixed env PATH above.
    result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [git, *options, *args],  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
        capture_output=True, text=True, timeout=_GIT_TIMEOUT, check=False, env=env, stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        from lu_machinery.secret_redactor import redact_text

        # Redact before selecting/truncating: a credential may cross a line or the receipt's limit.
        lines = (redact_text(result.stderr) or "").splitlines()
        detail = f": {lines[0]}" if lines else ""
        if command[:1] == ["push"] and "[rejected]" in result.stdout and "(stale info)" in result.stdout:
            raise Refused(f"host push [rejected] (stale info){detail}")
        raise Refused(f"git {command[0]} failed{detail}")
    return result.stdout


def _owner_writable(path: Path, kind: Callable[[int], bool]) -> bool:
    """Whether ``path`` (not followed) is of ``kind`` and is one the host user owns and may write on disk."""
    try:
        status = path.lstat()
    except OSError:
        return False
    return kind(status.st_mode) and status.st_uid == os.geteuid() and os.access(path, os.W_OK)


def _writable_tracked_file(repository: Path, visible: Callable[[Path], bool] = lambda _path: True) -> Path | None:
    """The first tracked regular file the host user owns and may write and the view shows (``visible``), for the
    canary's read-only bind probe.

    The kernel checks file permissions before the mount's read-only flag, so a tracked file that is read-only
    on disk gives EACCES under any mount and would test its mode, not the bind. The sandbox maps only the host
    user, so a file writable only through its group or another owner gives EACCES inside it as well. A tracked
    file below a directory the view empties (a checkout's private state, such as ``.agent``) is absent inside
    (ENOENT), so it would test the mask, not the bind: a clone without the primary write guard (a peer server's)
    lists such a file first.

    None when all visible files are locked. The root probe then supplies the independent mount proof.
    """
    for name in _git(repository, "ls-files", "-z").split("\0"):
        if name and _owner_writable(repository / name, stat.S_ISREG) and visible(repository / name):
            return repository / name
    return None


def _listening_socket_paths() -> list[Path]:
    """Every listening path-named Unix socket of the host, from the kernel's table."""
    paths = set()
    with contextlib.suppress(OSError):
        for line in Path("/proc/net/unix").read_text(errors="replace").splitlines()[1:]:
            fields = line.split(None, 7)  # the path is the rest of the line and may hold spaces
            if len(fields) == 8 and fields[5] == "01" and fields[7].startswith("/"):
                # Resolved, so a name through a link (/var/run is /run) is judged by where it lives.
                paths.add(Path(os.path.realpath(fields[7])))
    return sorted(paths)


def _resolved(path: Path) -> Path | None:
    with contextlib.suppress(OSError, ValueError):
        return path.resolve(strict=True)
    return None


def _product_checkout() -> Path | None:
    """The product's primary checkout, a public checkout every run reads (shared skills, project interpreter)."""
    from lu_machinery.common.repo_root import ProductRootError, product_root

    with contextlib.suppress(ProductRootError, OSError, ValueError):
        return _resolved(main_checkout_root(product_root()))
    return None


def _fleet_plane() -> Path:
    from lu_machinery import state_paths
    from lu_machinery.common.repo_root import MachineryConfigError, configured_host_state_root, state_root
    from lu_machinery.guardrails.worktree_containment import canonicalize

    override = os.environ.get("FLEET_COMMS_ROOT")
    try:
        if override:
            host_state = configured_host_state_root()
            path = state_paths.fleet_comms_dir(host_state) if host_state is not None else Path(override).expanduser()
        else:
            path = state_paths.fleet_comms_dir(state_root())
    except MachineryConfigError as exc:
        raise Refused("Fleet Comms state is not configured consistently") from exc
    if not path.is_absolute():
        raise Refused("FLEET_COMMS_ROOT is relative; its plane depends on the reader's working directory")
    try:
        return canonicalize(path)
    except (OSError, RuntimeError, ValueError):
        raise Refused("FLEET_COMMS_ROOT cannot be resolved as Fleet resolves it") from None


def _private_state(checkouts: list[Path]) -> list[Path]:
    """Host state no worker reads (decision A4): the task store, the Fleet Comms plane, the scratch root that
    holds every task's private layers, and each checkout's private runtime state (``_CHECKOUT_PRIVATE``)."""
    from lu_machinery.common.task_store_paths import tasks_dir

    # Empty each root where its readers resolve it.
    candidates = [Path(os.path.realpath(ensure_scratch_root()))]
    with contextlib.suppress(OSError, ValueError):
        candidates.append(Path(os.path.realpath(tasks_dir())))
    candidates.append(_fleet_plane())
    for checkout in checkouts:
        for name in _CHECKOUT_PRIVATE:
            path = checkout / name
            if os.path.lexists(path):
                # A link is emptied where it points, so the state is gone under either name.
                candidates += [path] if not path.is_symlink() else []
                candidates.append(Path(os.path.realpath(path)))
    paths: list[Path] = []
    for path in candidates:
        if path.is_absolute() and os.path.lexists(path) and not path.is_symlink() and path not in paths:
            paths.append(path)
    return paths


def _package_roots(path_env: str, executables: list[str]) -> list[Path]:
    """Each ``/opt/<package>`` (FHS 3.0 §3.13) that an executable on ``path_env`` or in ``executables`` resolves into."""
    names = list(executables)
    for directory in path_env.split(os.pathsep):
        if directory and os.path.isabs(directory):
            with contextlib.suppress(OSError), os.scandir(directory) as entries:
                names += [entry.path for entry in entries]
    roots = set()
    for name in names:
        target = Path(os.path.realpath(name))
        if target.is_relative_to("/opt") and len(target.parts) > 2:
            roots.add(Path("/opt", target.parts[2]))
    return sorted(roots)


def _pre_commit_store(home: Path, env: dict[str, str]) -> Path | None:
    """pre-commit's hook store, found as the provider's pre-commit finds it in ``env``: ``PRE_COMMIT_HOME``, else
    ``pre-commit`` below ``XDG_CACHE_HOME`` or HOME's ``.cache``. None when the configured value is not absolute.

    ``env`` is the provider's own environment, never the launcher's host context: a provider with a private cache
    root has no host store restored."""
    store = env.get("PRE_COMMIT_HOME") or os.path.join(env.get("XDG_CACHE_HOME") or home / ".cache", "pre-commit")
    return Path(store) if os.path.isabs(store) else None


def _toolchain(home: Path, executable: str, env: dict[str, str], *, package: bool = True,
               review_venv: Path | None = None) -> list[Path]:
    """Read-only restores below HOME and the data roots: the provider's toolchain and this launcher's own
    interpreter and installation (decision A4). Nothing of a provider's configuration is one of them.

    ``package=False`` leaves out the directory this launcher's ``lu_machinery`` was imported from, which is a whole
    checkout or worktree when it runs from source: a snapshot run's view holds no checkout, and nothing inside it
    imports the package (its canary and forwarder are projected stdlib-only copies).

    pre-commit's hook store is part of the toolchain: a product commit's hooks run from it, and inside it cannot
    be fetched (GitHub is refused). Read-only, pre-commit records nothing and runs the installed environments;
    a hook whose environment is not installed fails the commit instead of installing one."""
    path_env = os.environ.get("PATH", os.defpath)
    candidates = [home / name for name in _HOME_TOOLCHAIN]
    if (store := _pre_commit_store(home, env)) is not None:
        candidates.append(store)
    candidates += [Path(entry) for entry in path_env.split(os.pathsep) if entry and os.path.isabs(entry)]
    candidates += _package_roots(path_env, [executable, sources_command()[0]])
    candidates += [_interpreter_root(), Path(sys.prefix)]
    if package:
        candidates.append(machinery_path("dispatcher/write_boundary.py").parents[2])
        candidates.extend(agy_sandbox._review_reads(review_venv) if review_venv else agy_sandbox._venv_reads())
    hidden_roots = [home, *_MASKED_ROOTS, *_DATA_ROOTS]
    # Never a whole emptied root or a parent of HOME (a PATH entry such as /opt or /home restores nothing).
    paths = sorted({path for candidate in candidates if (path := _resolved(candidate)) is not None
                    and path.is_dir() and _under(path, hidden_roots) and path not in hidden_roots
                    and not home.is_relative_to(path)})
    return [path for path in paths if not any(path != other and path.is_relative_to(other) for other in paths)]


def _hidden(path: Path, masks: list[Path], restores: list[Path]) -> bool:
    """Whether ``path`` is absent or empty inside: its deepest covering mount is a mask, not a restore.

    Masks come before restores in the argv, so a restore of the same path wins, and a restore's parents exist
    inside as its mount point's directories.
    """
    if any(restore != path and restore.is_relative_to(path) for restore in restores):
        return False
    depth, hidden = -1, False
    for root, is_mask in [*((mask, True) for mask in masks), *((restore, False) for restore in restores)]:
        if _under(path, [root]) and (len(root.parts) > depth or (len(root.parts) == depth and not is_mask)):
            depth, hidden = len(root.parts), is_mask
    return hidden


def _home_lower(lower: Path, home: Path, argv: list[str]) -> None:
    """Create, in HOME's otherwise empty lower layer, every mount point the argv puts below HOME.

    Its directories then come from the read-only lower layer, which the overlay refuses to rename (EXDEV), so a
    worker cannot move a restored path's parent aside and plant its own files at that path (review F1).
    """
    for index, arg in enumerate(argv):
        if arg in ("--bind", "--ro-bind"):
            target, directory = Path(argv[index + 2]), Path(argv[index + 1]).is_dir()
        elif arg in ("--tmpfs", "--dir"):
            target, directory = Path(argv[index + 1]), True
        else:
            continue
        if target == home or not target.is_relative_to(home):
            continue
        path = lower / target.relative_to(home)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory:
            path.mkdir(mode=0o700, exist_ok=True)
        elif not os.path.lexists(path):
            _write_private(path, b"", 0o600)


def _github_credential_variable(name: str) -> bool:
    """An environment variable that can carry a GitHub credential or a credential program into the boundary."""
    upper = name.upper()
    return upper.startswith(("GH_", "GITHUB_", "GIT_SSH")) or upper.endswith("_ASKPASS")


def _github_credential_paths(home: Path) -> list[Path]:
    """The host login's GitHub credential stores: gh's configuration, Git's credential files, netrc and SSH keys.

    Each existing one is emptied inside (a directory becomes an empty tmpfs, a file reads as ``/dev/null``).
    Containment does not rest on this list: the egress proxy refuses GitHub's hosts inside the boundary.
    """
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    candidates = [config / "gh", home / ".config" / "gh", config / "git" / "credentials",
                  home / ".git-credentials", home / ".netrc", home / ".ssh"]
    if os.environ.get("GH_CONFIG_DIR"):
        candidates.insert(0, Path(os.environ["GH_CONFIG_DIR"]))
    paths = []
    for path in candidates:
        # A link is masked where it points, so the store is empty under either name.
        for name in (path, Path(os.path.realpath(path))):
            if name.is_absolute() and os.path.lexists(name) and not name.is_symlink() and name not in paths:
                paths.append(name)
    return paths


def github_networks() -> tuple:
    """GitHub's published address ranges for its web, API, Git and package hosts, read on the host now.

    Fails closed: without them the proxy could not refuse another name that resolves to GitHub.
    """
    from lu_machinery.common import github_client

    why = "the reply lacks complete web, api, git and packages ranges"
    try:
        proc = github_client.run(["gh", "api", "meta"], capture_output=True, text=True, check=False, timeout=60)
        meta = json_depth.loads(proc.stdout, max_depth=512) if proc.returncode == 0 else None
        if proc.returncode:
            # The client's typed refusal (for example github_rate_limited: core_below_landing_reserve), never gh's text.
            try:
                typed = json_depth.loads(proc.stdout or "{}", max_depth=8)
            except ValueError:
                typed = None
            typed = typed if isinstance(typed, dict) else {}
            code = ": ".join(str(typed[key])[:60] for key in ("error", "reason") if isinstance(typed.get(key), str))
            why = f"gh api meta exited {proc.returncode}" + (f": {code}" if code else "")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        meta, why = None, f"gh api meta failed: {type(exc).__name__}"
    networks = []
    ranges: dict = meta if isinstance(meta, dict) else {}
    complete = all(isinstance(ranges.get(key), list) and ranges[key] for key in _GITHUB_META_KEYS)
    for key in _GITHUB_META_KEYS if complete else ():
        for value in ranges[key]:
            try:
                networks.append(ipaddress.ip_network(value))
            except (TypeError, ValueError):
                complete = False
    if not complete or not any(network.version == 4 for network in networks):
        raise Refused(f"GitHub's published address ranges cannot be read ({why}); the boundary could not refuse GitHub")
    return tuple(dict.fromkeys(networks))


def _plain_git_command(repository: Path, *args: str, env: dict[str, str] | None = None
                       ) -> tuple[list[str], dict[str, str]]:
    """Argv and environment of a read-only Git plumbing command over the objects' own links: no user or system
    configuration, hooks, fsmonitor, replacement objects, grafts or commit-graph. ``env`` adds variables, such as
    the private object directory and index of a draft (``_Boundary._draft``)."""
    base = {"PATH": os.defpath, "HOME": os.environ.get("HOME", "/"), "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_GRAFT_FILE": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1", **(env or {})}
    return (["git", "--no-replace-objects", "--literal-pathspecs", "-c", f"core.hooksPath={os.devnull}",
             "-c", "core.fsmonitor=false", "-c", "core.commitGraph=false", "-C", str(repository), *args], base)


def _plain_git(repository: Path, *args: str, data: bytes | None = None, env: dict[str, str] | None = None,
               refusal: str = "savant_snapshot_refused") -> bytes:
    """Raw output of a read-only Git plumbing command (``_plain_git_command``) whose output the caller bounds."""
    argv, full = _plain_git_command(repository, *args, env=env)
    result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv, input=data, capture_output=True, timeout=_GIT_TIMEOUT, check=False, env=full)
    if result.returncode:
        raise Refused(f"{refusal}: git {args[0]} failed")
    return result.stdout


def _readable(descriptor: int, timeout: float) -> bool:
    """Whether ``descriptor`` turns readable (data, end of file, or a pidfd's exit) within ``timeout`` seconds.

    poll(2) takes any descriptor number, where select(2) refuses one at or above FD_SETSIZE (1024), which a
    process holding many descriptors reaches (#2300); unlike epoll it opens no descriptor of its own to wait.
    """
    with selectors.PollSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _plain_git_bounded(repository: Path, *args: str, max_bytes: int, refusal: str = "savant_snapshot_refused"
                       ) -> bytes:
    """Output of a read-only Git plumbing command, refused and the process killed once it passes ``max_bytes``
    or ``_GIT_TIMEOUT`` seconds, so host memory never scales with what the command would print."""
    argv, full = _plain_git_command(repository, *args)
    deadline = time.monotonic() + _GIT_TIMEOUT
    output = bytearray()
    process = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=full)
    assert process.stdout is not None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _readable(process.stdout.fileno(), remaining):
                raise Refused(f"{refusal}: git {args[0]} timed out")
            chunk = os.read(process.stdout.fileno(), 1 << 16)
            if not chunk:
                break
            output += chunk
            if len(output) > max_bytes:
                raise Refused(f"{refusal}: git {args[0]} printed more than {max_bytes} bytes; name "
                              "the task's files or directories with --read-path")
        if process.wait(timeout=max(deadline - time.monotonic(), 0.001)):
            raise Refused(f"{refusal}: git {args[0]} failed")
    except subprocess.TimeoutExpired:
        raise Refused(f"{refusal}: git {args[0]} timed out") from None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
    return bytes(output)


# Post-run reads of the primary never fetch: a partial clone's missing object refuses instead of being downloaded.
_NO_LAZY_FETCH = {"GIT_NO_LAZY_FETCH": "1"}


def _cat_blobs(repository: Path, oids: list[str], refusal: str) -> list[bytes]:
    """The named local blobs' bytes, in order, from one read-only ``cat-file --batch`` (each header is checked)."""
    if not oids:
        return []
    output = _plain_git(repository, "cat-file", "--batch", data="".join(f"{oid}\n" for oid in oids).encode(),
                        env=_NO_LAZY_FETCH, refusal=refusal)
    blobs, offset = [], 0
    for oid in oids:
        end = output.find(b"\n", offset)
        header = output[offset:end].split(b" ") if end >= 0 else []
        if len(header) != 3 or header[0] != oid.encode() or header[1] != b"blob" or not header[2].isdigit():
            raise Refused(f"{refusal}: git cat-file returned another object")
        size = int(header[2])
        blobs.append(output[end + 1:end + 1 + size])
        offset = end + 2 + size
    return blobs


def _holds(paths: list[str], path: str) -> bool:
    """Whether the sorted ``paths`` hold ``path``, one of its parent directories, or a path below it."""
    parts = path.split("/")
    for name in ("/".join(parts[:depth]) for depth in range(1, len(parts) + 1)):
        index = bisect.bisect_left(paths, name)
        if index < len(paths) and paths[index] == name:
            return True
    # Paths below ``path`` sort together, from the first one at or after ``path/``.
    index = bisect.bisect_left(paths, path + "/")
    return index < len(paths) and paths[index].startswith(path + "/")


def _public_origin(repository: Path) -> str:
    """The primary origin's GitHub slug, refused unless it names a registered repository with a public role."""
    origin = _git(repository, "remote", "get-url", "origin")
    match = _GITHUB_REMOTE.fullmatch(origin.strip()) if origin.isascii() else None
    if not (match and agy_sandbox.public_repository(match.group(1))):
        raise Refused("savant_snapshot_refused: origin is not a registered public repository")
    return match.group(1)


def _remote_tips(slug: str) -> dict[str, str]:
    """Branch tips GitHub serves anonymously for ``slug`` now: no login, credential helper or checkout config."""
    env = {"PATH": os.defpath, "HOME": os.devnull, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"}
    for name in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):  # the host's own route out, if it has one
        if os.environ.get(name):
            env[name] = os.environ[name]
    try:
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["git", "-c", "credential.helper=", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
             "ls-remote", "--", f"https://github.com/{slug}.git", "refs/heads/*"],
            cwd="/", capture_output=True, text=True, timeout=_GIT_TIMEOUT, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode:
        raise Refused("savant_snapshot_refused: the public remote's branches could not be read anonymously")
    tips: dict[str, str] = {}
    for line in result.stdout.splitlines():
        oid, tab, ref = line.partition("\t")
        if tab and is_commit_id(oid):
            tips[ref] = oid
    return tips


def _published(repository: Path, commit: str) -> None:
    """Refuse unless GitHub serves publicly a branch whose tip is ``commit``, or whose main branch contains it.

    Ancestry follows the parent links recorded in the commit objects below the anonymously listed tip, which its
    object id binds: grafts, replacement objects and the commit-graph are off (``_plain_git``).
    """
    tips = _remote_tips(_public_origin(repository))
    if commit in tips.values():
        return
    main = tips.get("refs/heads/main", "")
    if main:
        try:
            _plain_git(repository, "merge-base", "--is-ancestor", commit, main)
            return
        except Refused:
            pass
    raise Refused("savant_snapshot_refused: no branch of the public remote contains the start commit now")


def _known_secrets() -> tuple[bytes, ...]:
    """Values of the launcher's own credential-named variables (the run's SubQ key among them), as needles."""
    names = re.compile(r".*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL).*", re.IGNORECASE)
    found = [value for name, value in os.environ.items() if names.fullmatch(name) and len(value) >= 16]
    # The run's configured SubQ key is screened at every length its loader accepts.
    if os.environ.get("SUBQ_API_KEY"):
        found.append(os.environ["SUBQ_API_KEY"])
    return tuple(dict.fromkeys(value.encode() for value in found))


def _sensitive(data: bytes, needles: tuple[bytes, ...], names: re.Pattern[bytes] | None) -> bool:
    """Whether a file's bytes hold a private key, a known token format, an exact secret or path needle, or one of
    the host's account names as a whole word."""
    return (bool(_SNAPSHOT_SECRET.search(data)) or any(needle in data for needle in needles)
            or (names is not None and names.search(data) is not None))


def _screen(refusal: str) -> tuple[tuple[bytes, ...], re.Pattern[bytes] | None]:
    """The exact needles and the account-name pattern ``_sensitive`` screens a file's bytes with."""
    from lu_machinery.opsec.needles import NeedlesError, load_needles

    try:
        loaded = load_needles()
    except NeedlesError:
        raise Refused(f"{refusal}: the host's OPSEC needles cannot be read") from None
    needles = (*(home.encode() for home in loaded.home_dirs if home), *_known_secrets())
    # An account name counts only as a whole word, so a short one does not drop every file that contains it. Its
    # characters are letters, digits, "_" and "-" (the needles loader's rule), so a period or other punctuation
    # beside it is a boundary: "Run as name." still matches.
    accounts = re.compile(rb"(?<![\w-])(?:" + b"|".join(re.escape(user.encode()) for user in loaded.run_users) + rb")(?![\w-])"
                       ) if loaded.run_users else None
    return needles, accounts


def _snapshot(repository: Path, commit: str, paths: list[str], target: Path, limit: int,
              manifest: dict[str, tuple[str, str, bytes]] | None = None, left_out_paths: list[str] | None = None
              ) -> dict:
    """Write the published ``commit``'s regular files below ``paths`` (default: all) into ``target``, read-only.

    The bytes are the commit's own blobs (``ls-tree`` and ``cat-file``), never an export that attributes or
    filters change. Refuses an unpublished commit, a ``paths`` entry that names nothing, more than
    ``MAX_SNAPSHOT_FILES`` files or ``limit`` bytes, and an empty result. Leaves out excluded names
    (``_SNAPSHOT_EXCLUDED``), links and submodules, and files whose content looks sensitive (``_sensitive``).
    With ``manifest`` (a write run) the files are writable and each written path maps to its Git mode, object id
    and SHA-256, the baseline its draft is taken against; ``left_out_paths`` gets every listed path the view left
    out, so the draft checks new files without reading the primary again. A write run's ``limit`` also counts
    every file and directory path's bytes, as its draft does.
    """
    from pathlib import PurePosixPath

    if not is_commit_id(commit):
        raise Refused("savant_snapshot_refused: the start commit is not an object id")
    _published(repository, commit)
    needles, accounts = _screen("savant_snapshot_refused")
    entries: list[tuple[str, str, int, tuple[str, ...]]] = []
    left_out = total = 0
    listing = _plain_git_bounded(repository, "ls-tree", "-r", "-l", "-z", "--full-tree", commit, "--", *paths,
                                 max_bytes=MAX_TREE_LISTING_BYTES)
    for record in listing.split(b"\0"):
        if not record:
            continue
        meta, _, raw = record.partition(b"\t")
        mode, kind, oid_field, size_field = meta.split()
        name = raw.decode("utf-8", "surrogateescape")
        parts = PurePosixPath(name).parts
        if not parts or name.startswith("/") or any(part in ("", ".", "..") for part in parts):
            raise Refused("savant_snapshot_refused: the tree names a path outside itself")
        # A name is screened like content: the run would see it, and a draft screens every name it exports.
        # A write run's view also keeps to the draft's depth and path bounds, so an unchanged deep or long path
        # cannot refuse it.
        if (kind != b"blob" or mode not in (b"100644", b"100755") or not name.isprintable()
                or any(_SNAPSHOT_EXCLUDED.fullmatch(part) for part in parts) or _sensitive(raw, needles, accounts)
                or (manifest is not None and (len(parts) > MAX_VIEW_DEPTH or len(raw) > MAX_VIEW_PATH_BYTES))):
            left_out += 1
            if left_out_paths is not None:
                left_out_paths.append(name)
            continue
        total += int(size_field) + (len(raw) if manifest is not None else 0)
        if total > limit or len(entries) >= MAX_SNAPSHOT_FILES:
            raise Refused(f"savant_snapshot_refused: the files to read exceed {limit} bytes or {MAX_SNAPSHOT_FILES} "
                          "files; name the task's files or directories with --read-path")
        entries.append((mode.decode("ascii"), oid_field.decode("ascii"), int(size_field), parts))
    names = ["/".join(parts) for _mode, _oid, _size, parts in entries]
    for path in paths:
        prefix = path.rstrip("/")
        if not any(name == prefix or name.startswith(prefix + "/") for name in names):
            raise Refused("savant_snapshot_refused: a --read-path names no readable file at the start commit")
    if not entries:
        raise Refused("savant_snapshot_refused: no readable file is left to snapshot")
    blobs = _plain_git(repository, "cat-file", "--batch", data="".join(f"{oid}\n" for _m, oid, _s, _p in entries).encode())
    target.mkdir(mode=0o700)
    offset, files = 0, 0
    for mode_text, oid, size, parts in entries:
        header_end = blobs.index(b"\n", offset)
        if blobs[offset:header_end] != f"{oid} blob {size}".encode():
            raise Refused("savant_snapshot_refused: git cat-file returned another object")
        data = blobs[header_end + 1:header_end + 1 + size]
        offset = header_end + 2 + size
        if _sensitive(data, needles, accounts):
            left_out += 1
            if left_out_paths is not None:
                left_out_paths.append("/".join(parts))
            continue
        destination = target.joinpath(*parts)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_private(destination, data, 0o400 if manifest is None else 0o600)
        if manifest is not None:
            manifest["/".join(parts)] = (mode_text, oid, hashlib.sha256(data).digest())
        files += 1
    if not files:
        raise Refused("savant_snapshot_refused: no readable file is left to snapshot")
    if manifest is not None:
        # The draft reads files and directories within one budget; a view already past it could never deliver.
        directories = {"/".join(path.split("/")[:depth]) for path in manifest for depth in range(1, path.count("/") + 1)}
        if len(manifest) + len(directories) > MAX_VIEW_ENTRIES:
            raise Refused(f"savant_snapshot_refused: the view would hold more than {MAX_VIEW_ENTRIES} files and "
                          "directories; name the task's files or directories with --read-path")
        total += sum(len(os.fsencode(directory)) for directory in directories)
        if total > limit:
            raise Refused(f"savant_snapshot_refused: the files to read exceed {limit} bytes with their paths; name "
                          "the task's files or directories with --read-path")
    if left_out_paths is not None:
        left_out_paths.sort()  # the draft searches it (``_holds``)
    return {"commit": commit, "files": files, "bytes": total, "left_out": left_out, "read_paths": len(paths)}


def _under(path: Path, roots) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _overlaps(path: Path, other: Path) -> bool:
    return path == other or path.is_relative_to(other) or other.is_relative_to(path)


def grant_task_artifacts(task_id: str, record: dict, receipt_path: Path, receipt: dict,
                         protected: tuple[Path, ...], *, placed: bool = False) -> tuple[Path, str]:
    """This read-only run's own ``<task_id>.artifacts`` directory, created if absent, and the run's nonce.

    The one grant every read-only boundary uses (this one for Claude, Codex, Cursor and OpenCode, ``agy_sandbox``
    for AGY); the caller binds only the returned directory writable. It needs the task's active read-only record, lies beside
    that record (in the launch-private view for a peer), overlaps neither ``protected`` nor the Fleet store, and is
    a private directory owned by the dispatcher. An existing one is reused only by a relaunch whose earlier receipt at
    ``receipt_path`` names the same run and inode.
    """
    from lu_machinery.dispatcher import store as task_store

    nonce = record.get("run_nonce")
    if (record.get("task_id") != task_id or record.get("mode") != "read-only"
            or record.get("status") not in ("spawning", "running")
            or not isinstance(nonce, str) or not _REQUEST_ID.fullmatch(nonce)):
        raise Refused("task artifacts require this read-only run's active task record")
    # The host task store can hold an unrelated run with this id. Never resolve it for a placed grant.
    root = receipt_path.parent if placed else task_store.record_path(task_id).parent
    path = root.resolve(strict=True) / f"{task_id}.artifacts"
    if any(_overlaps(path, other) for other in (*protected, _fleet_plane())):
        raise Refused("task artifacts overlap Git metadata, the worktree or the Fleet store")
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        created = False
    else:
        created = True
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700):
        raise Refused("task artifacts are not a private directory owned by the dispatcher")
    identity = {"run_nonce": nonce, "device": info.st_dev, "inode": info.st_ino}
    if not created:
        # A format-correction launch reuses the first launch's artifacts. The receipt is outside its view.
        try:
            previous = json_depth.loads(receipt_path.read_text(), max_depth=512)
        except (OSError, ValueError):
            previous = None
        if not isinstance(previous, dict) or previous.get("task_artifacts") != identity:
            raise Refused("task artifacts already exist without this run's boundary receipt")
    receipt["task_artifacts"] = identity
    return path, nonce


class _BrokerRefusal(Exception):
    pass


def _host_child_env(task_id: str) -> dict[str, str]:
    """The launcher's environment for a host step, minus the hosting CLI's session variables."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CLAUDE", "CODEX_THREAD", "LU_WRITE_BOUNDARY")) and key != AGY_REVIEW_BROKER_ENV}
    env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] = task_id
    return env


def _final_delivery(record: dict, task_id: str, nonce: str) -> tuple[str, str] | None:
    recipient = record.get("parent_task_id", record.get("initiator"))
    if not isinstance(recipient, str) or not _TASK_ID.fullmatch(recipient) or recipient == task_id:
        return None
    return recipient, f"dispatch-final:{task_id}:{nonce}"


def _hung_up(connection) -> bool:
    """Whether the other end closed the connection. A caller that waits for its reply has only ended its request."""
    import select

    if connection is None:
        return False
    poll = select.poll()
    poll.register(connection, 0)
    return bool(poll.poll(0))


class _Broker:
    """Launch-bound requests, served only to descendants of this run's bubblewrap process."""

    agy_review: tuple[str, str] | None = None
    agy_publish: agy_sandbox._Boundary | None = None
    agy_turn: bool = False
    slots_verify_only: bool = False
    page_browser: HostBrowser | None = None
    page_exchange: Path | None = None  # set by a launcher that binds it at PAGE_BROWSER_INSIDE
    caller: Any = None  # the connection of the request that runs now, one at a time

    def __init__(self, boundary: _Boundary | None, path: Path, *, final_delivery: tuple[str, str] | None = None,
                 deferred_delivery: Path | None = None, agy_review: tuple[str, str] | None = None,
                 agy_turn: bool = False, slots_verify_only: bool = False,
                 agy_publish: agy_sandbox._Boundary | None = None):
        import socket

        self.boundary = boundary
        self.agy_publish = agy_publish
        self.agy_review = agy_review
        self.agy_turn = agy_turn
        self.slots_verify_only = slots_verify_only
        self.agy_process: subprocess.Popen[bytes] | None = None
        self.final_delivery = final_delivery
        self.deferred_delivery = deferred_delivery
        self.question_publish_attempted = False
        self.final_publish_attempted = False
        self.reply_lease: tuple[str, int] | None = None
        self.records: list[dict] = []
        self.seen: set[str] = set()
        self.children: set[subprocess.Popen[bytes]] = set()
        self.connections: set[threading.Thread] = set()
        self.closed = False
        # Serialize read requests; the state lock protects request ids, receipts and live children.
        self.serial, self.state = threading.Lock(), threading.Lock()
        self.slots = threading.BoundedSemaphore(_BROKER_CONNECTIONS)
        # The repository every GitHub verb acts on, and whether it is private, frozen now (#565): a later change
        # of the primary's origin or of the registry never moves this run's authority.
        self.launch_repository: tuple[str, bool] | _BrokerRefusal = (
            self._resolve_repository()
            if boundary is not None and deferred_delivery is None and not slots_verify_only
            else _BrokerRefusal("Named GitHub reads are disabled for placed runs")
        )
        # A private read without --pr can bind only the open PR of this run's branch.
        self.bound_pr: int | None = None
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:  # the descriptor path avoids the sockaddr_un length limit, as in agy_sandbox.SourcesRelay
            self.server.bind(f"/proc/self/fd/{directory}/{path.name}")
        finally:
            os.close(directory)
        self.server.listen(4)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def read_boundary(self) -> _Boundary:
        if self.boundary is None:
            raise _BrokerRefusal("the broker is bound to an AGY review")
        return self.boundary

    @property
    def publish_boundary(self) -> _Boundary | agy_sandbox._Boundary:
        return self.agy_publish if self.agy_publish is not None else self.read_boundary

    def _serve(self) -> None:
        while not self.closed:
            if not self.slots.acquire(timeout=1):
                continue
            try:
                connection, _ = self.server.accept()
            except OSError:
                self.slots.release()
                return
            thread = threading.Thread(target=self._connection, args=(connection,), daemon=True)
            with self.state:
                self.connections.add(thread)
            thread.start()

    def _connection(self, connection) -> None:
        try:
            with connection, contextlib.suppress(OSError, ValueError):
                self._handle(connection)
        finally:
            with self.state:
                self.connections.discard(threading.current_thread())
            self.slots.release()

    def _peer_inside(self, connection) -> bool:
        """Whether the connecting process descends from this run's bubblewrap (PID namespaces nest under it)."""
        import socket
        import struct

        with self.state:
            process = (
                self.agy_process
                if (self.agy_review or (self.slots_verify_only and self.boundary is None))
                else self.publish_boundary.process
            )
        if process is None:
            return False
        pid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                        struct.calcsize("3i")))[0]
        for _ in range(256):
            if pid == process.pid:
                return True
            if pid <= 1:
                return False
            try:
                pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                return False
        return False

    def _handle(self, connection) -> None:
        connection.settimeout(30)
        verb = request_id = None
        reply: dict[str, Any] = {"returncode": 2, "stdout": "", "stderr": ""}
        try:
            chunks, size = [], 0
            while size <= _MAX_REQUEST and (chunk := connection.recv(65536)):
                chunks.append(chunk)
                size += len(chunk)
            # Checked before the request is even parsed; read first so the refusal reaches the client.
            if not self._peer_inside(connection):
                raise _BrokerRefusal("the peer is not a process of this write boundary")
            if size > _MAX_REQUEST:
                raise _BrokerRefusal("the request is too large")
            try:
                request = json_depth.loads(b"".join(chunks), max_depth=512)
            except (ValueError, RecursionError):
                request = None
            if not isinstance(request, dict) or set(request) != {"verb", "request_id", "payload"}:
                raise _BrokerRefusal("the request is malformed")
            raw_verb, raw_request_id, payload = request["verb"], request["request_id"], request["payload"]
            verbs = (
                _AGY_PUBLISH_VERBS if self.agy_publish is not None else
                _SLOTS_VERIFY_VERBS
                if getattr(self, "slots_verify_only", False)
                else _AGY_TURN_VERBS if self.agy_review and self.agy_turn
                else _AGY_REVIEW_VERBS if self.agy_review else _BROKER_VERBS
            )
            if not isinstance(raw_verb, str) or raw_verb not in verbs:
                raise _BrokerRefusal("the verb is not one of " + ", ".join(verbs))
            verb = raw_verb
            if not (isinstance(raw_request_id, str) and _REQUEST_ID.fullmatch(raw_request_id)) or not isinstance(payload, dict):
                raise _BrokerRefusal("the request is malformed")
            # Keep replay detection and receipt correlation without storing caller text.
            request_id = hashlib.sha256(raw_request_id.encode("ascii")).hexdigest()
            if verb in _STATELESS_VERBS:
                # Stateless read-only polling verb: skip unbounded replay tracking so long slot waits
                # or repeated probes cannot exhaust host broker memory.
                with self.state:
                    if self.closed:
                        raise _BrokerRefusal("the read-only boundary is closing")
                reply = getattr(self, "_" + verb.replace("-", "_"))(payload)
            else:
                with self.state:
                    if request_id in self.seen:
                        raise _BrokerRefusal("the request id was already used: a request runs once")
                    self.seen.add(request_id)
                with self.serial:
                    if self.closed:
                        raise _BrokerRefusal("the read-only boundary is closing")
                    self.caller = connection
                    if self.agy_review:
                        reply = self._review(verb, payload)
                    else:
                        reply = getattr(self, "_" + verb.replace("-", "_"))(payload)
        except _BrokerRefusal as exc:
            reply["stderr"] = f"write boundary broker refused: {exc}\n"
        except TimeoutError:
            reply["stderr"] = "write boundary broker refused: the request timed out\n"
        except Exception as exc:  # a host step that fails is reported, never retried
            reply.update(returncode=1, stderr=f"write boundary broker failed: {type(exc).__name__}\n")
        with self.state:
            if verb in _STATELESS_VERBS:
                if sum(record["verb"] == verb for record in self.records) < _MAX_RELEASE_VERIFY_RECORDS:
                    self.records.append({"verb": verb, "request_id": request_id, "returncode": reply["returncode"],
                                         "refused": reply["stderr"][:200] if reply["returncode"] == 2 else None})
            else:
                self.records.append({"verb": verb, "request_id": request_id, "returncode": reply["returncode"],
                                     "refused": reply["stderr"][:200] if reply["returncode"] == 2 else None})
        connection.sendall(json.dumps(reply).encode())

    def _test_slots_release_verify(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Verify live release queue and holder tickets from the host PID namespace (no caller paths)."""
        if payload:
            raise _BrokerRefusal("test-slots-release-verify takes an empty payload")
        state = test_slots.verified_release_state(os.environ)
        return {"returncode": 0, "stdout": json.dumps(state, sort_keys=True), "stderr": ""}

    def _page_browser(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Start this run's page-check browser on the host side, or stop it (``ops/page_browser``, #3154).

        The caller names only its request, the port of its own site and when to give up. The browser has its own
        namespaces and an empty home: it reaches this run's exchange directory and the system files every review
        sandbox shows. A request can wait here longer than its caller did, so a start that expired or whose caller is
        gone touches nothing, and a stop ends only the browser it names.
        """
        name, port, deadline = payload.get("browser"), payload.get("port"), payload.get("deadline")
        stop = payload == {"action": "stop", "browser": name}
        start = (payload == {"action": "start", "browser": name, "port": port, "deadline": deadline}
                 and type(deadline) is float and type(port) is int
                 and 1024 <= port <= 65535)  # not-a-parameter: unprivileged ports
        if not (isinstance(name, str) and _REQUEST_ID.fullmatch(name)) or not (start or stop):
            raise _BrokerRefusal("page-browser takes start with a port from 1024 to 65535 and a deadline, or stop")
        current = self.page_browser
        if stop and (current is None or current.name != name):
            return {"returncode": 0, "stdout": "{}", "stderr": ""}
        if start and (time.monotonic() >= payload["deadline"] or _hung_up(self.caller)):
            late = {"reason_code": "browser_startup_timeout", "detail": "the request waited longer than its caller"}
            return {"returncode": 1, "stdout": json.dumps(late), "stderr": "browser_startup_timeout\n"}
        if current is not None:
            current.stop()
            self.page_browser = None
        if stop:
            return {"returncode": 0, "stdout": "{}", "stderr": ""}
        if self.page_exchange is None:
            raise _BrokerRefusal("this run has no page browser")
        browser = HostBrowser(self.page_exchange, payload["port"], name)
        with self.state:  # known to cleanup before anything of it runs
            if self.closed:
                raise _BrokerRefusal("the read-only boundary is closing")
            self.page_browser = browser
        try:
            devtools = browser.start(min(time.monotonic() + _PAGE_BROWSER_START_S, payload["deadline"]))
        except PageBrowserError as exc:
            self.page_browser = None
            return {"returncode": 1, "stdout": json.dumps({"reason_code": exc.reason_code, "detail": exc.detail}),
                    "stderr": f"{exc.reason_code}: {exc.detail}\n"}
        return {"returncode": 0, "stdout": json.dumps({"devtools": devtools}), "stderr": ""}

    def _supervisor_liveness(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Whether one exact run's supervisor lives, read from the host's own record and /proc (``null``: unknown).

        The caller names only the run. A PID or start time from inside the sandbox is never accepted.
        """
        from lu_machinery.dispatcher import store
        from lu_machinery.fleet.pr_identity import supervisor_liveness

        task_id, nonce = payload.get("task_id"), payload.get("run_nonce")
        if (set(payload) != {"task_id", "run_nonce"} or not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id)
                or not isinstance(nonce, str) or not _REQUEST_ID.fullmatch(nonce)):
            raise _BrokerRefusal("supervisor-liveness takes one task_id and its run_nonce")
        alive = supervisor_liveness(store.read(task_id, nonce))
        return {"returncode": 0, "stdout": json.dumps({"alive": alive}), "stderr": ""}

    # -- launch-bound facts --------------------------------------------------------------------------------------

    def _resolve_repository(self) -> tuple[str, bool] | _BrokerRefusal:
        """The primary's origin on github.com and whether it is private, or the refusal every GitHub verb gets.

        It must be a registered repository (decision A6, as amended for #565 by designated approval C-5541):
        with a public role, or with a private role, where every admitted verb is bound to this task's own
        repository, branch and PR, so the host login never moves private content anywhere but back to its own
        repository. An unknown or unresolved origin is refused.
        """
        try:
            boundary = self.read_boundary
            url = _git(boundary.repository, "config", "--get", "remote.origin.url", git_dir=boundary.common)
        except Refused:
            return _BrokerRefusal("the primary's origin is not a github.com repository")
        if not url.isascii() or not (match := _GITHUB_REMOTE.fullmatch(url.strip())):
            return _BrokerRefusal("the primary's origin is not a github.com repository")
        slug = match.group(1)
        if agy_sandbox.public_repository(slug):
            return slug, False
        if agy_sandbox.private_repository(slug):
            return slug, True
        return _BrokerRefusal("the primary's origin is not a registered repository")

    def _private(self) -> bool:
        """Whether the launch's repository is a registered private one (its verbs and reads are then narrowed)."""
        frozen = getattr(self, "launch_repository", None)
        return isinstance(frozen, tuple) and frozen[1]

    def _repository_slug(self) -> str:
        """The launch's repository, the only one every GitHub verb acts on (frozen when the broker started)."""
        frozen = self.launch_repository
        if isinstance(frozen, _BrokerRefusal):
            raise _BrokerRefusal(str(frozen))
        return frozen[0]

    def _gh_json(self, argv: list[str]) -> Any:
        """One fresh read through the shared GitHub client (its budget and Retry-After admission apply)."""
        from lu_machinery.common import github_client

        proc = github_client.run(["gh", *argv], capture_output=True, text=True, check=False,
                                 timeout=_BROKER_TIMEOUTS["gh"], fresh=True)
        try:
            return json_depth.loads(proc.stdout, max_depth=512) if proc.returncode == 0 else None
        except (TypeError, ValueError):
            return None

    def _pull_request(self, payload: dict, *states: str) -> tuple[int, str, dict]:
        """The PR in ``payload["pr"]``, checked live on GitHub: same repository, head branch the dispatched one.

        For a private repository (#565 round 1, F1) the PR must also be the task's one authorized PR: the launch's
        ``--pr`` when it names one, else the PR this method bound on the task's first PR operation, which had to be
        open, from this repository, with the dispatched branch as head and the default branch as base. A head
        branch name alone never authorizes a PR: a closed or historical PR of the same branch, or one against
        another base, is refused.
        """
        number = payload.get("pr")
        if type(number) is not int or not 0 < number < 10**8:
            raise _BrokerRefusal("pr must be a PR number")
        slug = self._repository_slug()
        self._claimed({"repo": payload.get("repo")}, slug)
        private = self._private()
        authorized = self._authorized_pr() if private else None
        if authorized is not None and number != authorized:
            raise _BrokerRefusal(f"the PR is not this task's own PR ({authorized}) in a private repository")
        facts = self._gh_json(["pr", "view", str(number), "--repo", slug, "--json",
                               "state,headRefName,headRefOid,isCrossRepository,baseRefName"])
        if not isinstance(facts, dict):
            raise _BrokerRefusal("the PR cannot be read on GitHub")
        branch = self.read_boundary.target.removeprefix("refs/heads/")
        if facts.get("isCrossRepository") is not False or facts.get("headRefName") != branch:
            raise _BrokerRefusal("the PR's head is not this task's dispatched branch")
        if private:
            if facts.get("baseRefName") != self._default_branch(slug):
                raise _BrokerRefusal("the PR's base is not the repository's default branch")
            if authorized is None:
                if facts.get("state") != "OPEN":
                    raise _BrokerRefusal("a private task binds only its open PR as its own")
                self.bound_pr = number
        if facts.get("state") not in states:
            raise _BrokerRefusal(f"the PR is not {' or '.join(states)}")
        return number, slug, facts

    def _authorized_pr(self) -> int | None:
        """The private task's one authorized PR: the launch's ``--pr``, else its bound own PR, else none yet."""
        launch_pr = getattr(self.read_boundary.args, "pr", None)
        return launch_pr if launch_pr is not None else getattr(self, "bound_pr", None)

    def _default_branch(self, slug: str) -> str:
        """The repository's default branch on GitHub: the only base a worker's PR gets."""
        facts = self._gh_json(["repo", "view", slug, "--json", "defaultBranchRef"])
        name = (facts or {}).get("defaultBranchRef", {}).get("name") if isinstance(facts, dict) else None
        if not (isinstance(name, str) and _BRANCH.fullmatch(name)):
            raise _BrokerRefusal("the repository's default branch cannot be read on GitHub")
        return name

    def _claimed(self, payload: dict, slug: str) -> None:
        """Refuse a named repository other than the launch's own."""
        if not isinstance(slug, str) or not slug or not slug.isascii():
            raise _BrokerRefusal("repo is not this task's repository")
        repo = payload.get("repo")
        if repo is not None and not (isinstance(repo, str) and repo.isascii() and repo.lower() == slug.lower()):
            raise _BrokerRefusal("repo is not this task's repository")
    # -- host steps ----------------------------------------------------------------------------------------------

    def _run(self, argv: list[str], timeout_key: str, *, stdin: bytes | None = None,
             env: dict[str, str] | None = None, cwd: Path | None = None) -> dict:
        task_id = self.agy_review[0] if self.agy_review else self.publish_boundary.args.task_id
        env = {**_host_child_env(task_id), **(env or {})}
        if cwd is None and not self.agy_review:
            cwd = self.publish_boundary.repository
        with self.state:  # cleanup kills every live step, so none may start once it has begun
            if self.closed:
                raise _BrokerRefusal("the write boundary is closing")
            # A fixed argv built by this class from validated fields, never a shell.
            child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.children.add(child)
        try:
            out, err = child.communicate(stdin, timeout=_BROKER_TIMEOUTS[timeout_key])
            returncode = child.returncode
        except subprocess.TimeoutExpired:
            child.kill()
            out, err = child.communicate()
            returncode, err = 124, err + b"\nwrite boundary broker: the host step timed out\n"
        finally:
            with self.state:
                self.children.discard(child)
        return {"returncode": returncode, "stdout": out[:_MAX_REQUEST].decode("utf-8", "replace"),
                "stderr": err[:_MAX_REQUEST].decode("utf-8", "replace")}

    def _module(self, module: str, argv: list[str], timeout_key: str, stdin: bytes | None = None,
                cwd: Path | None = None, *, entry: str = "main") -> dict:
        code = (f"import sys; sys.path.insert(0, sys.argv[1]); from {_PACKAGE}.{module} import {entry}; "
                f"raise SystemExit({entry}(sys.argv[2:]))")
        package_parent = str(machinery_path("dispatcher/write_boundary.py").parents[2])
        return self._run([sys.executable, "-I", "-c", code, package_parent, *argv], timeout_key, stdin=stdin, cwd=cwd)

    def _review(self, verb: str, payload: dict) -> dict:
        if self.agy_review is None:
            raise _BrokerRefusal("the AGY review owner is unavailable")
        return self._module("fleet_comms.peer_relay", [*self.agy_review, verb], verb,
                            stdin=json.dumps(payload).encode(), entry="local_review_main")

    def _require_fleet_route(self) -> None:
        # Without the relay the CLI would operate on the peer's own Fleet store.
        if self.deferred_delivery is not None and not os.environ.get("LU_FLEET_COMMS_RELAY", "").strip():
            raise _BrokerRefusal("placed Fleet relay is unavailable")

    def _fleet_usage(self, payload: dict) -> dict:
        """A placed reader can ask for its own weekly percentage. No caller-supplied selectors or credentials."""
        from lu_machinery.fleet.usage import parse_placed_usage

        if payload or self.deferred_delivery is None or not os.environ.get("LU_PLACED_LAUNCH"):
            raise _BrokerRefusal("usage requires a placed launch and no options")
        self._require_fleet_route()
        result = self._run([str(project_interpreter()), "-I", "-m", "lu_machinery.fleet.usage", "json"], "fleet-usage")
        try:
            remaining = parse_placed_usage(result["returncode"], result["stdout"])
        except ValueError:
            raise _BrokerRefusal("weekly allowance unavailable") from None
        return {"returncode": 0, "stdout": json.dumps({"remaining_pct": remaining}), "stderr": ""}

    def _fleet_deliveries(self, payload: dict) -> dict:
        """Bind the inbox to the launch, and only ack a lease returned to this worker."""
        from lu_machinery.fleet_comms import peer_relay

        if self.final_delivery is None or self.final_publish_attempted:
            raise _BrokerRefusal("this launch has no active Fleet reply target")
        self._require_fleet_route()
        task = self.publish_boundary.args.task_id
        if payload.get("task") != task or payload.get("verb") not in ("receive", "ack"):
            raise _BrokerRefusal("only receive and ack for this task are allowed")
        try:
            request = peer_relay.parse_request(json.dumps(payload))
        except peer_relay.Refused as exc:
            raise _BrokerRefusal(exc.code) from exc
        if request["verb"] == "ack" and self.reply_lease != (request["delivery_id"], request["fence_token"]):
            raise _BrokerRefusal("ack must match the reply and fence received by this task")
        argv = [str(project_interpreter()), "-I", "-m", "lu_machinery.fleet_comms", *peer_relay._command(request)]
        reply = self._run(argv, "fleet-deliveries")
        if reply["returncode"] != 0:
            raise _BrokerRefusal("Fleet delivery operation did not return success")
        if request["verb"] == "receive":
            delivery = json_depth.loads(reply["stdout"], max_depth=512)["delivery"]
            if delivery is not None:
                # The dispatcher may reply under its session name. The inbox, not the sender
                # label, determines who may read and acknowledge this delivery.
                if delivery["recipient"] != task:
                    raise _BrokerRefusal("the delivery is not addressed to this task")
                self.reply_lease = (delivery["delivery_id"], delivery["fence_token"])
        return reply

    def _fleet_publish(self, payload: dict) -> dict:
        if self.final_delivery is None:
            # Say why and how to recover (#551); each text covers every case _final_delivery or the launcher leaves.
            raise _BrokerRefusal("this launch has no final Fleet delivery target: " + (
                "its task record binds no valid recipient other than this task (a parent task ID, when "
                "present, takes precedence over dispatch --initiator); ask the dispatcher to correct the parent "
                "task ID or, for a top-level dispatch, to pass a valid --initiator seat such as claude-cto, "
                "and relaunch" if self.publish_boundary.args.task_artifacts else
                "it was launched without task artifacts; ask the dispatcher to relaunch it through a native "
                "read-only route (Claude, Codex, Cursor or OpenCode, not Savant), which grants them"))
        if self.final_publish_attempted:
            raise _BrokerRefusal("the final Fleet publication has already been attempted")
        if set(payload) != {"channel", "body", "sender", "recipient"}:
            raise _BrokerRefusal("fleet-publish takes channel, body, sender and one recipient")
        recipient, key = self.final_delivery
        task_id = self.publish_boundary.args.task_id
        sender, target = payload["sender"], payload["recipient"]
        if not (isinstance(sender, str) and sender == task_id and isinstance(target, str) and target == recipient):
            raise _BrokerRefusal("the sender must be this task and the recipient must be its dispatcher")
        channel, body = payload["channel"], payload["body"]
        if not isinstance(channel, str) or not _FLEET_CHANNEL.fullmatch(channel):
            raise _BrokerRefusal("channel is malformed")
        try:
            encoded = body.encode("utf-8") if isinstance(body, str) and body.strip() else b""
        except UnicodeEncodeError:
            encoded = b""
        if not 0 < len(encoded) <= _MAX_FINAL_BODY:
            raise _BrokerRefusal(f"body must be non-empty UTF-8 text of at most {_MAX_FINAL_BODY} bytes")
        # Reserve full-send's literal question prefix. Consume each attempt before host I/O, under
        # the broker's serial lock. Separate run keys also cover format-correction launches.
        question = encoded.lstrip().startswith(b"question:")
        if question:
            self._require_fleet_route()
            if self.question_publish_attempted:
                raise _BrokerRefusal("the Fleet question has already been attempted")
            self.question_publish_attempted = True
            key = key.replace("dispatch-final:", "dispatch-question:", 1)
        else:
            self.final_publish_attempted = True
        if not question and (deferred := getattr(self, "deferred_delivery", None)) is not None:
            _write_private(deferred, json.dumps({
                "key": key, "channel": channel, "sender": task_id, "recipient": recipient, "body": body,
            }, ensure_ascii=False).encode(), 0o600)
            return {"returncode": 0, "stdout": '{"status":"deferred"}\n', "stderr": ""}
        argv = [str(project_interpreter()), "-I", "-m", "lu_machinery.fleet_comms", "channel", "publish",
                channel, "-", "--sender", task_id, "--source", "read-only-worker", "--recipient", recipient,
                *(("--kind", "question") if question else ()), "--idempotency-key", key]
        reply = self._run(argv, "fleet-publish", stdin=encoded)
        if reply["returncode"] != 0:
            return {"returncode": reply["returncode"], "stdout": "",
                    "stderr": f"Fleet {'question' if question else 'final'} publication did not return success\n"}
        return reply

    def _github_read(self, payload: dict) -> dict:
        """A named read of this repository through the publisher's fixed GET templates."""
        if getattr(self, "deferred_delivery", None) is not None:
            raise _BrokerRefusal("Named GitHub reads are disabled for placed runs")
        if not set(payload) <= {"name", "number", "sha", "repo", "paginate"} or "name" not in payload:
            raise _BrokerRefusal("github-read takes name, number, sha, repo and paginate")
        name, paginate = payload["name"], payload.get("paginate", False)
        if type(paginate) is not bool:
            raise _BrokerRefusal("paginate must be true or false")
        if not isinstance(name, str) or name not in GITHUB_READS:
            raise _BrokerRefusal("name must be one of " + ", ".join(sorted(GITHUB_READS)))
        fields = []
        if (number := payload.get("number")) is not None:
            if type(number) is not int or not 0 < number < 10**12:
                raise _BrokerRefusal("number must be a positive id")
            fields += ["--number", str(number)]
        if (sha := payload.get("sha")) is not None:
            if not is_commit_id(sha):
                raise _BrokerRefusal("sha must be a full commit id")
            fields += ["--sha", sha]
        slug = self._repository_slug()
        self._claimed({"repo": payload.get("repo")}, slug)
        if self._private():
            self._private_read_scope(name, number, sha)
        reply = self._module("publish.github", ["read", name, "--repo", slug, *fields,
                                               *(["--paginate"] if paginate else [])], "gh")
        if reply["returncode"] != 0:
            return {"returncode": reply["returncode"], "stdout": "", "stderr": "GitHub read did not return success\n"}
        return reply

    def _private_read_scope(self, name: str, number: int | None, sha: str | None) -> None:
        """Refuse a private repository's read that is not the authorized PR or its checks (C-5541).

        The authorized PR is the one the launch names (``--pr``, frozen from the task record: a review's PR),
        else the task's own PR bound by ``_pull_request`` (open, dispatched head branch, default base, checked
        live). Its checks are read by commit: this task's branch tip, or the authorized PR's live head. Reads by another id (a workflow run, a check
        run, another PR or issue) are refused, so no unrelated private content reaches a worker.
        """
        launch_pr = getattr(self.read_boundary.args, "pr", None)
        if name in _PRIVATE_PR_READS and number is not None and sha is None:
            if launch_pr is not None:
                if number != launch_pr:
                    raise _BrokerRefusal("a private repository's read names a PR other than this task's")
                return
            # The task's own PR only: bound on its first PR operation, never a same-named branch's other PR (F1).
            self._pull_request({"pr": number}, "OPEN", "MERGED", "CLOSED")
            return
        if name in _PRIVATE_SHA_READS and sha is not None and number is None:
            if sha == self.read_boundary.current_tip():
                return
            if (authorized := self._authorized_pr()) is not None:
                _number, _slug, facts = self._authorized_pull_request(authorized)
                if sha == facts.get("headRefOid"):
                    return
            raise _BrokerRefusal("a private repository's read names a commit other than this task's PR head")
        raise _BrokerRefusal("a private repository's github-read is only this task's PR (pull, pr-files, commits, "
                             "comments, reviews, timeline, issue by its number) and its checks (checks, commit by "
                             "its head)")

    def _authorized_pull_request(self, number: int) -> tuple[int, str, dict]:
        """The launch's own PR (``--pr``) read live: same repository, not from a fork."""
        slug = self._repository_slug()
        facts = self._gh_json(["pr", "view", str(number), "--repo", slug, "--json",
                               "state,headRefName,headRefOid,isCrossRepository,baseRefName"])
        if not isinstance(facts, dict) or facts.get("isCrossRepository") is not False:
            raise _BrokerRefusal("the task's PR cannot be read on GitHub")
        return number, slug, facts

    def cleanup(self) -> None:
        import socket

        with self.state:
            self.closed = True
            children = list(self.children)
        # On Linux, close() does not wake a thread blocked in accept(); shutdown() does (accept fails with EINVAL),
        # so the serve thread exits now instead of every boundary waiting out the join's whole timeout.
        with contextlib.suppress(OSError):
            self.server.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self.server.close()
        for child in children:
            if child.poll() is None:
                with contextlib.suppress(OSError):
                    child.kill()
        with self.state:
            browser, self.page_browser = self.page_browser, None
        if browser is not None:
            browser.stop()  # a start that still waits gives up first
        # Within one 5 s budget, so the receipt keeps the record of every request whose step was just killed.
        deadline = time.monotonic() + 5
        self.thread.join(timeout=5)
        with self.state:
            connections = list(self.connections)
        for thread in connections:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))


def _config_override_projection(env: dict[str, str] | os._Environ[str]) -> tuple[Path | None, list[str], list[int]]:
    """Project a root-owned host config override dir read-only inside bwrap's user namespace.

    Inside ``--unshare-user``, root-owned files appear as the overflow uid (65534), which
    ``config_layer``'s trust check refuses. Reading and verifying the root-owned files on the
    host and binding them via ``--tmpfs`` + ``--ro-bind-data`` + ``--remount-ro`` makes them
    user-owned and kernel-enforced read-only inside the sandbox, matching ``agy_sandbox``.
    """
    from lu_machinery.config_layer import (
        CONFIG_DIR_ENV,
        ConfigLayerError,
        default_override_files,
        protected_override_dir,
    )

    if host_context.agy_projected_host_binding(env):
        # The launcher has already checked the host binding and mounted any default overrides.
        # Resolve against that binding alone so an ambient LU_CONFIG_DIR cannot select another path.
        try:
            expected = protected_override_dir(env={host_context.CONTEXT_ENV: str(host_context.DEFAULT_PATH)})
            configured = env.get(CONFIG_DIR_ENV)
            if not configured and (expected is None or not os.path.lexists(expected)):
                return None, [], []
            if expected is not None and configured == str(expected):
                info = expected.lstat()
                if (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                        and os.statvfs(expected).f_flag & os.ST_RDONLY):
                    return None, [], []
        except (ConfigLayerError, host_context.HostContextError, OSError):
            pass
        raise Refused("config_override_unprojectable: unvalidated_projection")
    if env.get(CONFIG_DIR_ENV):
        return None, [], []
    try:
        projection = default_override_files()
    except ConfigLayerError as exc:
        raise Refused(f"config_override_unprojectable: {exc.code}") from None
    if projection is None:
        return None, [], []
    config_dir, config_entries = projection
    argv: list[str] = ["--perms", "0555", "--tmpfs", str(config_dir)]
    descriptors: list[int] = []
    try:
        for entry_name, entry_bytes in config_entries:
            fd = agy_sandbox._data_descriptor(entry_bytes)
            descriptors.append(fd)
            argv += ["--perms", "0444", "--ro-bind-data", str(fd), str(config_dir / entry_name)]
        argv += ["--remount-ro", str(config_dir), "--setenv", CONFIG_DIR_ENV, str(config_dir)]
    except BaseException:
        for fd in descriptors:
            os.close(fd)
        raise
    return config_dir, argv, descriptors


class _Boundary:
    def __init__(self, args: argparse.Namespace, receipt: dict):
        self.args, self.receipt = args, receipt
        self.worktree = Path(args.worktree).resolve(strict=True)
        self.base = Path(args.scratch)
        self.process: subprocess.Popen[bytes] | None = None
        self.egress: Any = None
        self.broker: _Broker | None = None
        self.relay: Any = None
        self.sources_capture: BinaryIO | None = None
        self.gh: Any = None
        self.created = False
        self.created_interpreter = False
        self.created_outputs: list[Path] = []
        self.config_proj_fds: list[int] = []
        self.status_read: int | None = None
        self.init_lock = threading.Lock()
        self.init: int | None = None
        # A write run's baseline: each path of its writable view and that file's Git mode, object id and SHA-256.
        self.manifest: dict[str, tuple[str, str, bytes]] | None = {} if args.mode == "workspace-write" else None
        # And the start commit's paths below the read paths that the view left out, sorted.
        self.left_out: list[str] = []
        # (provider, source_dir, run_nonce, account, log_file) for allowlisted session export on cleanup.
        self.session_export: tuple[str, Path, str | None, str | None, Path | None] | None = None

    def run(self) -> int:
        if reason := unavailable():
            raise Refused(reason)
        from lu_machinery.review.isolation import ReviewIsolationError, _resolve_fixed_system_executable

        try:
            bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
        except ReviewIsolationError as exc:
            raise Refused("bubblewrap is unavailable") from exc
        # The private HOME layer uses bubblewrap overlays (--overlay-src, bubblewrap 0.10 and later).
        if not agy_sandbox.supports_overlay(bwrap):
            raise Refused("bubblewrap 0.10 or later is required (--overlay-src)")
        command = self.args.command[1:] if self.args.command[:1] == ["--"] else self.args.command
        if not command or not Path(command[0]).is_absolute():
            raise Refused("the provider executable is not an absolute path")
        cli_entry: Path | None = None
        if self.args.cursor_build is not None:
            command = [self._cursor_build(command[0]), *command[1:]]
            cli_entry = Path(command[0]).resolve(strict=True)
        if self.args.grok_build:
            command = [self._grok_build(command), *command[1:]]
            cli_entry = Path(command[0]).resolve(strict=True)
        git_dir =Path(_git(self.worktree, "rev-parse", "--absolute-git-dir").strip()).resolve(strict=True)
        common = Path(_git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
                      ).resolve(strict=True)
        repository = common.parent
        if main_checkout_root(self.worktree).resolve(strict=True) != repository or common.name != ".git":
            raise Refused("store_primary_disagreement")
        if git_dir == common or git_dir.parent != common / "worktrees":
            raise Refused("the task does not run in a linked worktree of the primary")
        if not self.worktree.is_relative_to(repository) and _overlaps(self.worktree, Path.home()):
            raise Refused("the worktree overlaps HOME outside the primary")
        dot_git = self.worktree / ".git"
        if dot_git.is_symlink() or not dot_git.is_file():
            raise Refused("the worktree's .git is not a link file")
        self.branch = _git(self.worktree, "symbolic-ref", "-q", "HEAD").strip()
        if not self.branch.startswith("refs/heads/"):
            raise Refused("the worktree is not on a branch")
        self.tip = _git(self.worktree, "rev-parse", "--verify", "HEAD^{commit}").strip()
        self.target = self.branch
        self.common, self.git_dir, self.repository = common, git_dir, repository
        # The primary's own Git state stays read-only inside; that includes
        # its checked-out branch when the ref is a loose file (a packed one is covered by packed-refs).
        self.protected = [name for name in _PRIMARY_GIT_FILES if os.path.lexists(common / name)]
        try:
            primary_branch = _git(repository, "symbolic-ref", "-q", "HEAD").strip()
        except Refused:  # a detached primary has no checked-out branch; its HEAD file is protected
            primary_branch = ""
        if primary_branch.startswith("refs/heads/") and (common / primary_branch).is_file():
            self.protected.append(primary_branch)
        home = Path(os.environ.get("HOME") or Path.home()).resolve(strict=True)
        root = ensure_scratch_root().resolve()
        # The private layers must lie outside the overlay lowers and the read-only primary bind.
        for name, path in (("HOME", home), ("the primary", repository)):
            if root.is_relative_to(path):
                raise Refused(f"the scratch root is inside {name}")
        if not _under(self.base, [root]) or self.base.parent.resolve() != root:
            raise Refused("the scratch is not directly under the scratch root")

        self.base.mkdir(mode=0o700)  # exclusive: an existing scratch is never reused
        self.created = True
        boundary, tmp = self.base / "boundary", self.base / "tmp"
        layer_names = ("home-upper", "home-work")
        layers = {name: self.base / name for name in layer_names}
        for directory in (boundary, tmp, *layers.values()):
            directory.mkdir(mode=0o700)
        try:
            state_context = host_context.project_sandbox_state(boundary) if self.args.snapshot_bytes is None else None
        except host_context.HostContextError as exc:
            raise Refused(f"sandbox_host_state_context_invalid: {exc.code}: {exc}") from exc
        except OSError as exc:
            raise Refused("sandbox_host_state_context_invalid") from exc
        for name, source in _PROJECTED.items():
            _write_private(boundary / name, source.read_bytes(), 0o500)
        if self.args.snapshot_bytes is not None:
            self.receipt["snapshot"] = _snapshot(repository, self.tip, self.args.read_path,
                                                 boundary / Path(SNAPSHOT_INSIDE).name, self.args.snapshot_bytes,
                                                 self.manifest, None if self.manifest is None else self.left_out)

        from lu_machinery.config_layer import ConfigLayerError, protected_override_dir

        try:
            config_override_dir = protected_override_dir()
        except (ConfigLayerError, host_context.HostContextError):
            raise Refused("config_override_dir_invalid") from None

        config_override_check = (
            (_resolved(config_override_dir) or config_override_dir)
            if config_override_dir is not None
            else None
        )
        outputs = []
        for raw in self.args.output or []:
            path = Path(raw)
            resolved = Path(os.path.realpath(path)) if path.is_absolute() else path
            if (not path.is_absolute() or path.is_symlink() or _overlaps(resolved, common)
                    or _overlaps(resolved, self.worktree)):
                raise Refused("a declared output is not a plain path outside Git metadata and the worktree")
            if config_override_check is not None and _overlaps(resolved, config_override_check):
                raise Refused("config_override_dir_writable_refused")
            if not path.exists():
                _write_private(path, b"", 0o600)
                self.created_outputs.append(path)
            elif not path.is_file():
                raise Refused("a declared output is not a regular file")
            outputs.append(Path(os.path.realpath(path)))
        record = {}
        placement_launch = getattr(self.args, "placement_launch", None)
        state_dir = Path(self.args.receipt).parent if placement_launch is not None else None
        if state_dir is not None:
            # The peer worker wrote this private input beside the receipt. An identical task id on this
            # host must never supply the launch identity or delivery recipient.
            record = json_depth.loads((state_dir / "task.json").read_bytes(), max_depth=64)
            if not isinstance(record, dict):
                raise Refused("placement_boundary_identity_missing")
        elif self.args.mode == "read-only":
            from lu_machinery.dispatcher import store as task_store

            record = task_store.read(self.args.task_id, missing_ok=True) or {}
        opencode = self.args.sources_mcp == "opencode"
        openai_api = bool(self.args.openai_api_key)
        if placement_launch is not None:
            # Check the projection against the peer's private launch record, never the CLI flag alone.
            sources_required = agy_sandbox.placed_sources_required(record.get("agent", ""), record.get("options", {}))
            retain_sources = is_ukrainian_content_task(record.get("options", {}))
            if self.args.sources_mcp is not None and (
                not sources_required or self.args.sources_mcp != record.get("agent")
            ):
                raise Refused("placement_sources_projection_invalid")
        else:
            sources_required = is_ukrainian_content_task(record) if opencode else is_ukrainian_review(record)
            retain_sources = sources_required
        if sources_required and (self.args.sources_mcp is None or self.args.no_sources_relay
                                 or (self.args.sources_mcp == "codex" and self.args.codex_auth is None)):
            raise Refused("sources_mcp_required: task needs a Sources MCP projection and relay")
        final_delivery = None
        deferred_delivery = None
        if placement_launch is not None:
            nonce = record.get("run_nonce")
            if (record.get("task_id") != self.args.task_id or record.get("mode") != "read-only"
                    or not isinstance(nonce, str) or not _REQUEST_ID.fullmatch(nonce)):
                raise Refused("placement_boundary_identity_missing")
            self.receipt["launch_id"] = f"{self.args.task_id}:{nonce}:{placement_launch}"
            final_delivery = _final_delivery(record, self.args.task_id, nonce)
            deferred_delivery = Path(self.args.receipt).with_name("final-delivery")
        gemini_key = None
        if self.args.gemini_api_key_file is not None:
            from lu_machinery.dispatcher.providers import opencode as opencode_provider

            key_file = Path(self.args.gemini_api_key_file)
            if not key_file.is_absolute() or any(
                    _overlaps(Path(os.path.realpath(key_file)), root) for root in (repository, self.worktree)):
                raise Refused("the Gemini API key file is not an absolute path outside the primary and worktree")
            try:
                gemini_key = opencode_provider.read_gemini_api_key(key_file)
            except ValueError as exc:
                raise Refused(str(exc)) from None
        credentials = []
        logins: dict[Path, tuple[Path, bytes]] = {}  # login directory -> its task-local copy, original login
        for raw in self.args.credential or []:
            path = Path(raw)
            # Bound where it resolves: a HOME named through a link holds no mount point of its own.
            resolved = Path(os.path.realpath(path)) if path.is_absolute() else path
            # A login directory (credential_files) is bound whole so the CLI's rename-over save lands in it; it
            # must be a directory below HOME, never HOME or anything holding it.
            login_directory = (not openai_api) and resolved.is_dir() and resolved != home and resolved.is_relative_to(home)
            if (path.is_symlink() or not (resolved.is_file() or login_directory)
                    or _overlaps(resolved, repository) or _overlaps(resolved, self.worktree)):
                raise Refused("a credential is not a regular file or a login directory below HOME outside the "
                              "primary and worktree")
            if login_directory and resolved not in logins:
                # The worker writes only a task-local copy: nothing it plants there reaches the host directory or
                # the host's readers of the login. A refreshed login is saved back after the run (_save_login).
                try:
                    original = _read_login(resolved)
                except ValueError as exc:
                    raise Refused(f"the login directory's {_LOGIN_FILE} is unusable ({exc})") from None
                copy = self.base / f"login-{len(logins)}"
                copy.mkdir(mode=0o700)
                _write_private(copy / _LOGIN_FILE, original, 0o600)
                logins[resolved] = (copy, original)
            credentials.append(resolved)

        if _under(_interpreter_root(), _MASKED_ROOTS):
            # Those roots stay writable inside, so a worker could move the installation's parent aside and plant
            # its own interpreter at the fixed Sources command's path (review F1 of PR 492, F2 of PR 528).
            raise Refused("the Sources interpreter is installed below a writable private root (/tmp, /run, /dev/shm)")
        # The run's view (decision A4). HOME's lower layer is empty but for the mount points below; the data
        # roots outside it are empty too. Restored read-only: the toolchain, the public checkouts (the primary and
        # the product) without their private runtime state, and this task's own records. The selected login stays
        # a writable bind so a refresh is kept; no other provider configuration is restored.
        from lu_machinery.dispatcher.runtime_context import shared_root, task_reads

        product = _product_checkout()
        # A snapshot run sees no checkout, worktree or Git metadata at all: its tools read the snapshot only,
        # and the OS view, not just OpenCode's permission rules, keeps everything else out of reach.
        snapshot_only = self.args.snapshot_bytes is not None
        # Read-only OpenAI API-key runs deny bash and never execute .venv/bin/python; omitting the alias prevents
        # projecting an escaping symlink into the worktree (F1).
        link_interpreter = not snapshot_only and not openai_api
        review_venv = None
        if link_interpreter:
            try:
                if self.args.mode == "read-only":
                    review_venv = agy_sandbox._review_venv(repository, self.worktree, boundary,
                                                            told_main=os.environ.get(agy_sandbox.REVIEW_MAIN_ENV))
                self.created_interpreter = agy_sandbox._link_interpreter(self.worktree, review_venv)
            except Refused:
                raise
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                raise Refused("the project interpreter cannot be exposed in the worktree") from exc
        checkouts = [] if snapshot_only else [repository, *([product] if product is not None and product != repository
                                                            else [])]
        toolchain = _toolchain(home, command[0], self.args.provider_env, package=not snapshot_only,
                               review_venv=review_venv)
        data = list(dict.fromkeys(found for root in _DATA_ROOTS if (found := _resolved(root)) is not None
                                  and found.is_dir() and found != Path("/")))
        if state_dir is None:
            own = task_reads(self.args.task_id)
        else:
            own = [path for path in (state_dir / "final.rules-core", state_dir / "final.launch-prompt",
                                     state_dir / "output-schema.json",
                                     state_dir / ".codex-schemas" / f"{self.args.task_id}.json") if path.is_file()]
            own.extend(path for path in task_reads(self.args.task_id, root=state_dir) if path.is_dir())
        base_masks, base_restores = [*_MASKED_ROOTS, *data, home], [*toolchain, *checkouts]
        context_path = Path(os.environ.get(host_context.CONTEXT_ENV, str(host_context.DEFAULT_PATH)))
        sensitive = _private_state(checkouts)
        if state_dir is not None:
            peer_state = Path(self.args.placement_state)
            if (not peer_state.is_absolute() or peer_state.resolve() != peer_state or not peer_state.is_dir()
                    or not state_dir.is_relative_to(peer_state) or state_dir.resolve(strict=True) != state_dir
                    or not self.worktree.is_relative_to(peer_state) or _overlaps(state_dir, self.worktree)
                    or any(_overlaps(peer_state, path) for path in checkouts)
                    or any(path.is_relative_to(peer_state) for path in toolchain)):
                raise Refused("placement_boundary_state_path_invalid")
            # Mask active and released peer data together. Restore this worktree and its inputs below.
            sensitive.append(peer_state)
        if self.args.task_artifacts:
            artifacts, nonce = grant_task_artifacts(self.args.task_id, record, Path(self.args.receipt), self.receipt,
                                                    (common, self.worktree), placed=state_dir is not None)
            outputs.append(artifacts)
            final_delivery = _final_delivery(record, self.args.task_id, nonce)
        context_paths = [context_path, host_context.DEFAULT_PATH]
        if placement_launch is not None and (original_context := os.environ.get(PLACEMENT_HOST_CONTEXT_ENV)):
            context_paths.append(Path(original_context))
        for source in context_paths:
            resolved_context = _resolved(source)
            if resolved_context is not None and resolved_context.is_file() and resolved_context not in sensitive:
                sensitive.append(resolved_context)
        private = [path for path in sensitive if not _hidden(path, base_masks, base_restores)]
        # One emptied directory covers everything below it, including another private path there.
        private = [path for path in private if not any(other != path and other.is_dir() and path.is_relative_to(other)
                                                       for other in private)]
        # A release or its advertised resources may live below /run or /tmp: restore the shared skills there,
        # never their siblings or the rest of the task store.
        shared = _resolved(shared_root())
        projected_reads = [shared] if shared is not None and shared.is_dir() and _under(shared, _MASKED_ROOTS) else []
        config_proj_dir, config_proj_argv, config_proj_fds = _config_override_projection(os.environ)
        self.config_proj_fds = config_proj_fds
        config_ro_probe: Path | None = None
        config_explicit_env: Path | None = None
        if config_proj_dir is not None:
            config_ro_probe = config_proj_dir
        elif config_override_dir is not None and config_override_dir.is_dir():
            resolved_cfg = _resolved(config_override_dir)
            if resolved_cfg is not None:
                config_explicit_env = resolved_cfg
                if _hidden(resolved_cfg, base_masks, base_restores) or _under(resolved_cfg, (*_MASKED_ROOTS, *data, home)):
                    if resolved_cfg not in projected_reads:
                        projected_reads.append(resolved_cfg)
                else:
                    config_ro_probe = resolved_cfg
        restores = [*base_restores, *own, *([] if snapshot_only else [self.worktree]), *outputs, *credentials, tmp,
                    boundary, *projected_reads, *([config_proj_dir] if config_proj_dir is not None else []),
                    *([cli_entry] if cli_entry is not None else [])]
        if self.args.runtime is not None:
            restores.append(Path(self.args.runtime))
        if self.args.codex_auth is not None:
            restores.append(self.base / _CODEX_HOME)
        slot_mounts, slot_env = self._test_slots(boundary) if not snapshot_only else ([], {})
        if slot_mounts:
            restores.append(test_slots._default_pool())
        sources_mcp = self._cursor_sources_mcp(boundary, home)
        if sources_mcp is not None:
            restores.append(sources_mcp)
        cursor_config = self._cursor_permissions()
        if cursor_config is not None:
            restores.append(home / _CURSOR_CLI_CONFIG_HOME)
        login, login_reads = self._claude_login(home, repository)
        restores += [*([login[1]] if login else []), *login_reads]
        masks = [*base_masks, *private]
        state_stub = None
        stub_after_private_masks = False
        if state_context is not None and state_context.state_root != home:
            state = state_context.state_root
            covering_restores = [path for path in base_restores if state.is_relative_to(path)]
            stub_after_private_masks = any(state.is_relative_to(path) for path in private)
            if stub_after_private_masks or _hidden(state, base_masks, covering_restores):
                state_stub = state
                restores.append(state_stub)
        named_home = Path(os.environ.get("HOME") or Path.home()).absolute()
        # HOME named through a link the view empties (below a data root, a private tmpfs or a checkout's emptied
        # state) stays a link to the overlay. Every bind is at a resolved path, so nothing else is below the name.
        alias = named_home if named_home != home and _hidden(named_home, masks, restores) else None
        if alias is not None:
            restores.append(alias)
        sockets = [path for path in _listening_socket_paths()
                   if not _hidden(path, masks, restores) and os.path.lexists(path)]
        nonce = uuid.uuid4().hex
        probes = self._probes(repository, common, sockets, outputs, tmp, nonce, snapshot_only,
                              lambda path: not _hidden(path, masks, restores))
        probes += self._view_probes(home, data, masks, restores, private, credentials, own, nonce, state_dir)
        agy_home = None
        if state_dir is not None and record.get("agent") == "agy":
            agy_home = tmp / "home"
            self._placed_agy(record, agy_home, probes)
        if state_dir is not None:
            probes.append({"op": "create", "path": str(state_dir / f".canary-{nonce}"), "expect_any": ["EROFS"]})
            probes.append({"op": "stat", "path": str(state_dir / "task.json"), "expect_any": ["ENOENT"]})
        if opencode:
            probes.extend({"op": "write_open", "path": str(path), "expect_any": ["EROFS"]} for path in credentials)
        for path in projected_reads:
            probes.append({"op": "create", "path": str(path / f".write-boundary-canary-{nonce}"), "expect_any": ["EROFS"]})
        if config_ro_probe is not None:
            probes.append({
                "op": "create",
                "path": str(config_ro_probe / f".write-boundary-canary-{nonce}"),
                "expect_any": ["EROFS", "EACCES"],
            })
        if link_interpreter:
            probes.append({"op": "stat", "path": str(self.worktree / ".venv/bin/python"), "expect_any": ["OK"]})
        if review_venv:
            probes.append({"op": "create", "path": str(review_venv / f".write-boundary-canary-{nonce}"),
                           "expect_any": ["EROFS"]})
        if state_context is not None:
            probes.extend([
                {"op": "stat", "path": str(state_context.state_root), "expect_any": ["OK"]},
                {"op": "read_byte", "path": str(state_context.path), "expect_any": ["OK"]},
                {"op": "write_open", "path": str(state_context.path), "expect_any": ["EROFS"]},
            ])
        if state_stub is not None:
            probes.append({"op": "create", "path": str(state_stub / f".canary-{nonce}"), "expect_any": ["EROFS"]})
        if cli_entry is not None:
            probes.extend([
                {"op": "stat", "path": str(cli_entry), "expect_any": ["OK"]},
                # Use chmod rather than write_open: a running ELF binary returns ETXTBSY on
                # write_open even on a read-only mount, whereas chmod tests the mount itself.
                {"op": "chmod", "path": str(cli_entry), "expect_any": ["EROFS"]},
            ])
        if slot_mounts:
            pool_target = test_slots._default_pool()
            probes.append({"op": "create", "path": str(pool_target / f".canary-{nonce}"), "expect_any": ["EROFS"]})
            probes.extend({"op": "stat", "path": str(target), "expect_any": ["OK"]}
                          for _flag, _source, target in slot_mounts)
            if any(target.name == test_slots.MEMORY_FILE for _, _, target in slot_mounts):
                probes.append({"op": "write_open", "path": str(pool_target / test_slots.MEMORY_FILE),
                               "expect_any": ["EROFS"]})
            if any(target.name == test_slots.RELEASE_QUEUE_DIR for _, _, target in slot_mounts):
                probes.append({"op": "create", "path": str(pool_target / test_slots.RELEASE_QUEUE_DIR / f".canary-{nonce}"),
                               "expect_any": ["EROFS"]})
                probes.append({"op": "rename", "path": str(pool_target / test_slots.RELEASE_QUEUE_DIR),
                               "expect_any": ["EBUSY", "EROFS"]})
            probes.extend({"op": "rename", "path": str(pool_target / name), "expect_any": ["EBUSY", "EROFS"]}
                          for name in ("queue", "holders", "pool.lock"))
            probes.append({"op": "write_open", "path": str(pool_target / "pool.lock"), "expect_any": ["OK"]})
        self.receipt["canary"] = {"probes_planned": len(probes), "passed": False}
        self.receipt["view"] = {"data_roots": len(data), "toolchain": len(toolchain), "checkouts": len(checkouts),
                                "private_masks": len(private), "own_records": len(own)}

        lower = self.base / "home-lower"
        lower.mkdir(mode=0o700)
        if cursor_config is not None:
            (lower / _CURSOR_CLI_CONFIG_HOME).parent.mkdir(mode=0o700, parents=True)
            _write_private(lower / _CURSOR_CLI_CONFIG_HOME, cursor_config, 0o600)
        root_mounts = ["--ro-bind", "/", "/"]
        if agy_home is not None and self.receipt["inputs"]:
            # A read-only bind of / cannot acquire a new /agy-inputs mount point. Use bubblewrap's
            # empty root, preserving top-level aliases and the same read-only directory mounts.
            root_mounts = ["--ro-bind", str(self.base / "agy-inputs"), agy_sandbox.INPUT_MOUNT]
            for entry in sorted(Path("/").iterdir()):
                if str(entry) in ("/dev", "/proc", agy_sandbox.INPUT_MOUNT):
                    continue
                if entry.is_symlink():
                    root_mounts += ["--symlink", os.readlink(entry), str(entry)]
                elif entry.is_dir():
                    root_mounts += ["--ro-bind", str(entry), str(entry)]
            root_mounts += ["--dir", "/dev", "--dir", "/proc", "--remount-ro", "/"]
        argv = [
            str(bwrap), "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session",
            *root_mounts, "--dev", "/dev", "--proc", "/proc",
            *(arg for masked in (*_MASKED_ROOTS, *data) for arg in ("--tmpfs", str(masked))),
            "--overlay-src", str(lower), "--overlay", str(layers["home-upper"]), str(layers["home-work"]), str(home),
        ]
        # A descendant restore needs a mount point, but it does not expose the host state directory.
        if state_stub is not None and not stub_after_private_masks:
            argv += ["--perms", "0700", "--tmpfs", str(state_stub)]
        for path in base_restores:
            argv += ["--ro-bind", str(path), str(path)]
        for path in private:
            argv += ["--tmpfs", str(path)] if path.is_dir() else ["--ro-bind", "/dev/null", str(path)]
        if state_stub is not None and stub_after_private_masks:
            argv += ["--perms", "0700", "--tmpfs", str(state_stub)]
        if state_dir is not None:
            # Keep the private view even when no child mounts create it. Never bind the host task record.
            argv += ["--perms", "0700", "--dir", str(state_dir)]
        if state_context is not None:
            argv += ["--setenv", host_context.CONTEXT_ENV, str(state_context.path)]
        if login is not None:  # the selected login's private projection; its key file and credential go on top
            argv += ["--bind", str(login[0]), str(login[1])]
        for path in (*own, *login_reads):
            argv += ["--ro-bind", str(path), str(path)]
        if not snapshot_only:
            argv += ["--ro-bind", str(common), str(common)]
            for name in self.protected:
                argv += ["--ro-bind", str(common / name), str(common / name)]
            argv += ["--ro-bind", str(self.worktree), str(self.worktree),
                     "--ro-bind", str(dot_git), str(dot_git)]
        for path in credentials:
            # DeepSeek and OpenRouter use static keys. Shell access needs no writable shared login.
            source = logins[path][0] if path in logins else path
            argv += ["--ro-bind" if opencode else "--bind", str(source), str(path)]
        if cli_entry is not None:
            # Unified Grok Build 2.x installs agent-host under ~/.grok/bin or ~/.grok/downloads,
            # which the login-directory bind over ~/.grok would otherwise hide. Pre-create only the
            # mount point inside the task-local login copy when nested there, and bind the identified
            # entry point read-only at its resolved path without exposing any sibling files.
            for login_target, (login_copy, _orig) in logins.items():
                if cli_entry.is_relative_to(login_target) and cli_entry != login_target:
                    mountpoint = login_copy / cli_entry.relative_to(login_target)
                    mountpoint.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if not os.path.lexists(mountpoint):
                        _write_private(mountpoint, b"", 0o400)
            argv += ["--ro-bind", str(cli_entry), str(cli_entry)]
        for path in outputs:
            argv += ["--bind", str(path), str(path)]
        argv += ["--bind", str(tmp), str(tmp), "--ro-bind", str(boundary), str(boundary)]
        for flag, source, target in slot_mounts:
            argv += [flag, str(source), str(target)]
        runtime = tmp
        if self.args.runtime is not None:
            from lu_machinery.agent_runtime.read_only_tmp import dispatch_lease

            runtime = Path(self.args.runtime)
            if runtime != dispatch_lease(self.args.task_id) or runtime.is_symlink() or not runtime.is_dir():
                raise Refused("the runtime is not this read-only task's scratch lease")
            argv += ["--bind", str(tmp), str(runtime)]
        for path in projected_reads:
            argv += ["--ro-bind", str(path), str(path)]
        if config_proj_argv:
            argv += config_proj_argv
        elif config_explicit_env is not None:
            from lu_machinery.config_layer import CONFIG_DIR_ENV

            argv += ["--setenv", CONFIG_DIR_ENV, str(config_explicit_env)]
        codex_home = None
        if self.args.codex_auth is not None:
            codex_home = self._codex_home(credentials)
            # Codex writes its state there, but the trusted Sources definition stays read-only (as review F1).
            argv += ["--bind", str(codex_home), str(codex_home),
                     "--ro-bind", str(codex_home / "config.toml"), str(codex_home / "config.toml")]
        if sources_mcp is not None:
            # Cursor reads it from HOME; the definition stays read-only there.
            argv += ["--ro-bind", str(boundary / _SOURCES_MCP), str(sources_mcp)]
        # No GitHub credential is readable inside (PUBLISH-CRED-1113): the host login's known stores are empty.
        for path in _github_credential_paths(home):
            if not _hidden(path, masks, restores):
                argv += ["--tmpfs", str(path)] if path.is_dir() else ["--ro-bind", "/dev/null", str(path)]
        for path in sockets:
            argv += ["--ro-bind", "/dev/null", str(path)]
        # A Savant run gets no GitHub relay at all: its tools read only the snapshot.
        if not self.args.no_github_relays or deferred_delivery is not None:
            self.broker = _Broker(self, boundary / "broker.sock", final_delivery=final_delivery,
                                  deferred_delivery=deferred_delivery)
        elif slot_mounts:
            self.broker = _Broker(self, boundary / "broker.sock", slots_verify_only=True)
        argv += ["--ro-bind", str(boundary), _INSIDE]
        if self.broker is not None and not self.broker.slots_verify_only:
            self.broker.page_exchange = boundary / PAGE_BROWSER_INSIDE.name
            self.broker.page_exchange.mkdir(mode=0o700)
            argv += ["--bind", str(self.broker.page_exchange), str(PAGE_BROWSER_INSIDE)]
        if self.manifest is not None:
            # A write run edits its own copy of the view; only the draft taken after it exits leaves (``_draft``).
            argv += ["--bind", str(boundary / Path(SNAPSHOT_INSIDE).name), SNAPSHOT_INSIDE]
        interpreter = sources_command()[0]
        # The emptied roots are read-only, so no worker moves a restored path's parent aside to plant files there.
        if alias is not None:
            argv += ["--symlink", str(home), str(alias)]
        emptied = [path for path in (*data, *private) if path.is_dir() and path != home and path not in restores]
        if state_stub is not None and state_stub not in emptied:
            emptied.append(state_stub)
        argv += [arg for path in emptied for arg in ("--remount-ro", str(path))]
        _home_lower(lower, home, argv)
        # Reviews read GitHub through the host's read-only gh relay: the reviewer holds
        # no GitHub login and the egress proxy refuses GitHub, so without it ``gh pr view``/``pr checks`` fail.
        (boundary / "bin").mkdir(mode=0o700)
        _write_private(boundary / "json_depth.py", Path(json_depth.__file__).read_bytes(), 0o400)
        if not self.args.no_github_relays:
            _write_private(boundary / "bin" / "gh", agy_sandbox._GH_SHIM.format(interpreter=interpreter).encode(), 0o500)
            self.gh = agy_sandbox._GhBroker(boundary / "gh.sock", self.worktree)
        try:
            # Sources goes through the read-only AGY boundary's relay. Providers reach it through
            # ``sources_command``. A Savant run has none: nothing inside reaches a host service.
            if self.args.no_sources_relay:
                self.receipt["sources"] = {"status": "disabled"}
            else:
                from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets

                readers, _writers = sources_tool_sets()
                # Neither stream holds the calls in the form a Ukrainian verdict is checked against, so keep the relay's.
                if retain_sources and (self.args.sources_mcp == "claude" or self.args.gemini_api_key_file is not None):
                    path = sources_capture_path(Path(self.args.receipt).parent, self.args.task_id, record.get("run_nonce"))
                    if state_dir is not None:
                        path.parent.mkdir(mode=0o700, exist_ok=True)
                    logs_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        fd = safe_open_below(logs_fd, path.name, os.O_WRONLY | os.O_CREAT)
                    finally:
                        os.close(logs_fd)
                    self.sources_capture = os.fdopen(fd, "wb", buffering=0)
                    self.sources_capture.truncate()
                env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR") if name in os.environ}
                capture = {"capture": self.sources_capture} if self.sources_capture is not None else {}
                self.relay = agy_sandbox.SourcesRelay(boundary / "sources.sock", frozenset(readers), env,
                                                      placed=state_dir is not None,
                                                      on_failure=self._stop_for_sources if state_dir is not None else None,
                                                      **capture)
        except Exception as exc:
            reason = "relay_setup" if state_dir is not None else f"{type(exc).__name__}: {exc}"[:200]
            self.receipt["sources"] = {"status": "unavailable", "reason": reason}
            if sources_required:
                raise Refused("sources_mcp_unavailable: the task's Sources relay could not start") from exc
        argv += ["--cap-drop", "ALL", "--chdir", SNAPSHOT_INSIDE if snapshot_only else str(self.worktree)]
        if openai_api:
            # Verify credential isolation against the final projected worktree after all projection and mount setup
            # completes and before launching bubblewrap (F1).
            from lu_machinery.dispatcher.providers.opencode import worktree_escaping_symlink

            try:
                escaped = worktree_escaping_symlink(self.worktree)
            except OSError:
                raise Refused("read-only OpenAI API worktree symlink check failed") from None
            if escaped is not None:
                raise Refused("read-only OpenAI API worktree contains a symlink resolving outside the worktree")

        networks = github_networks() if placement_launch is None else tuple(self.args.placement_github_network)
        egress: Callable[..., agy_sandbox.MonitorReadEgress] = agy_sandbox.MonitorReadEgress
        if gemini_key is not None:
            from lu_machinery.dispatcher.gemini_api_relay import GeminiApiEgress

            egress = partial(GeminiApiEgress, api_key=gemini_key)
        self.egress = egress(
            boundary / "egress.sock", monitor=self.args.monitor_reads, refused_domains=GITHUB_DOMAINS,
            refused_networks=networks, upload_ceiling=self.args.upload_ceiling)
        report_read, report_write = os.pipe()
        go_read, go_write = os.pipe()
        _write_private(boundary / "plan.json", json.dumps(
            {"report_fd": report_write, "go_fd": go_read, "probes": probes}).encode(), 0o444)
        argv += [interpreter, "-I", str(boundary / "canary.py"), str(boundary / "plan.json"), "--",
                 interpreter, "-I", str(boundary / "forwarder.py"), str(boundary / "egress.sock"), *command]
        status_read = status_write = None
        if self.manifest is not None or state_dir is not None:
            # A write run's draft and a placed run's Sources stop path wait for the sandbox's PID-namespace
            # init, whose exit ends every process inside (``_sandbox_init``); bubblewrap names it on this
            # descriptor.
            status_read, status_write = os.pipe()
            self.status_read = status_read  # open until bubblewrap exits: it writes its exit status there too
            argv[1:1] = ["--json-status-fd", str(status_write)]
        self.receipt["bwrap"] = str(bwrap)
        self.receipt["argv_sha256"] = __import__("hashlib").sha256(json.dumps(argv).encode()).hexdigest()
        env = {key: value for key, value in self.args.provider_env.items()
               if key not in {"SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "TMUX", "TMUX_PANE"}
               and not _github_credential_variable(key)}
        # The bwrap argv selects the projection. Never forward the source path or internal scratch key.
        env.pop(host_context.CONTEXT_ENV, None)
        env.pop(PLACED_BOUNDARY_KEY_ENV, None)
        if gemini_key is not None:
            env.pop(opencode_provider.GEMINI_ACCOUNTS_FILE_ENV, None)
        (tmp / "scratch").mkdir(mode=0o700)
        (tmp / "run").mkdir(mode=0o700)
        (tmp / "task").mkdir(mode=0o700)
        # The namespace has no DNS or route out; Node's own fetch uses the forwarder's proxy only when told to.
        # The host's task scratch (/var/tmp/<task-id>) is read-only inside, so it moves under TMPDIR too,
        # pre-created so reviewers can use $LU_TASK_SCRATCH immediately, and goes with the boundary's scratch.
        env.update(TMPDIR=str(runtime), LU_SCRATCH_ROOT=str(runtime / "scratch"), XDG_RUNTIME_DIR=str(runtime / "run"),
                   LU_TASK_SCRATCH=str(runtime / "task"), GIT_TERMINAL_PROMPT="0", NODE_USE_ENV_PROXY="1", **{BROKER_ENV: _BROKER_INSIDE})
        if login is not None:
            # Native Claude/Bun consult these before the generic TMPDIR fallback (review/isolation.py).
            env.update(CLAUDE_CODE_TMPDIR=str(runtime), CLAUDE_TMPDIR=str(runtime), BUN_TMPDIR=str(runtime))
        env["PATH"] = str(boundary / "bin") + os.pathsep + env.get("PATH", os.defpath)
        if agy_home is not None:
            from lu_machinery.agent_runtime import agy_accounts

            env["HOME"] = str(agy_home)
            for name in (*agy_accounts.AMBIENT_AUTH_ENV, agy_accounts.ACCOUNTS_FILE_ENV, "XDG_CONFIG_HOME", "FLEET_COMMS_ROOT"):
                env.pop(name, None)
        if codex_home is not None:
            env["CODEX_HOME"] = str(codex_home)
        env.pop(test_slots.PRIORITY_ENV, None)
        if not snapshot_only:
            for name in (test_slots.ENABLE_ENV, test_slots.COUNT_ENV, test_slots.WAIT_ENV, test_slots.DIR_ENV,
                         test_slots.HOLDER_ENV, test_slots.SESSION_ENV, test_slots.PRIORITY_ENV):
                env.pop(name, None)
            env.update(slot_env)
        if (store := _pre_commit_store(home, self.args.provider_env)) is not None and (found := _resolved(store)) is not None and found.is_dir():
            # The store is restored at its resolved path (``_toolchain``); a link on pre-commit's lookup path, such
            # as HOME's .cache, is not in the view, so pre-commit is told the directory it resolves on the host.
            env["PRE_COMMIT_HOME"] = str(found)
        if agy_home is not None:
            agy_log = None
            if "--log-file" in command:
                idx = command.index("--log-file")
                if idx + 1 < len(command):
                    agy_log = Path(command[idx + 1])
            self.session_export = (
                "agy", agy_home / ".gemini" / "antigravity-cli",
                record.get("run_nonce") if isinstance(record.get("run_nonce"), str) else None,
                record.get("agy_account") if isinstance(record.get("agy_account"), str) else None,
                agy_log,
            )
        elif codex_home is not None:
            self.session_export = (
                "codex", codex_home,
                record.get("run_nonce") if isinstance(record.get("run_nonce"), str) else None,
                record.get("codex_account") if isinstance(record.get("codex_account"), str) else None,
                None,
            )
        elif login is not None:
            self.session_export = (
                "claude", login[0],
                record.get("run_nonce") if isinstance(record.get("run_nonce"), str) else None,
                record.get("claude_account") if isinstance(record.get("claude_account"), str) else None,
                None,
            )
        if raw := record.get("options", {}).get("continuation"):
            from lu_machinery.dispatcher.session_continue import prepare

            if self.session_export is None:
                raise Refused("continue_session_home_missing")
            prepare(raw, Path(SNAPSHOT_INSIDE) if snapshot_only else self.worktree, self.session_export[1],
                    Path(self.args.placement_state) if self.args.placement_state else None)
        try:
            # argv is the fixed bubblewrap binary and launcher-validated paths; env is the dispatcher's
            # provider environment, passed on deliberately (the provider runs inside with it).
            fds = (report_write, go_read, *(() if status_write is None else (status_write,)), *self.config_proj_fds)
            process = subprocess.Popen(argv, env=env, cwd=self.worktree, pass_fds=fds)  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
            self.process = process
        finally:
            os.close(report_write)
            os.close(go_read)
            if status_write is not None:
                os.close(status_write)
            self._close_config_proj_fds()
        init = None
        try:
            outcomes = self._report(report_read)
            (boundary / "plan.json").unlink()  # the run must not read which private paths were probed
            failed = [probe for probe in outcomes or [] if probe.get("outcome") not in probe.get("expect_any", [])]
            passed = (isinstance(outcomes, list) and len(outcomes) == len(probes) and not failed and all(
                {key: probe.get(key) for key in planned} == planned for probe, planned in zip(outcomes, probes,
                                                                                              strict=True)))
            for option, label in _GEMINI_PRIVATE.items():
                for probe in outcomes or []:  # the receipt and a refusal never say where the key or its binding lies
                    if getattr(self.args, option) is not None and probe.get("path") == getattr(self.args, option):
                        probe["path"] = label
            self.receipt["canary"].update(probes=outcomes, passed=passed)
            if not passed:
                raise Refused("the write boundary canary failed: " + ", ".join(
                    f"{probe.get('op')} {probe.get('path')} gave {probe.get('outcome')}" for probe in failed[:5]))
            if slot_mounts:
                self.receipt["test_slots"] = {"bound": True, "pool_size": int(slot_env[test_slots.COUNT_ENV])}
            if status_read is not None:
                init = self._sandbox_init(status_read, process.pid)
                with self.init_lock:
                    self.init = init
            os.write(go_write, b"1")
        finally:
            os.close(go_write)
            os.close(report_read)
        self.receipt["status"] = "ran"
        returncode = process.wait()
        self.receipt["returncode"] = returncode
        if state_dir is not None and self.relay is not None and self.relay.placed_failure:
            raise Refused(f"placement_sources_{self.relay.placed_failure}")
        if agy_home is not None and state_dir is not None and retain_sources and self.args.sources_mcp == "agy":
            # AGY can leave a completed step's body only in its temporary home. Export it before cleanup.
            from lu_machinery.agent_runtime.adapters.agy import export_saved_step_outputs

            app = agy_home / ".gemini" / "antigravity-cli"
            if any(path.is_symlink() for path in (agy_home, app.parent, app)):
                raise Refused("placement_agy_home_invalid")
            payload = {"schema": "agy-tool-results.v1", "calls": export_saved_step_outputs(app)}
            _write_private(agy_sandbox.tool_results_file(state_dir / "final"), json.dumps(payload).encode())
        if logins:  # the sandbox has stopped: what its copy holds now is final
            # Both grok and cursor runs share ~/.grok/auth.json on Grok Build 2.x; verify any refreshed
            # login under the host-wide lock and keep auth.json.known-good before replacing the host copy.
            verify = _login_verifier(self.args)
            self.receipt["login_save"] = [_save_login(target, copy, original, verify)
                                          for target, (copy, original) in logins.items()]
        if self.args.cursor_build is not None or self.args.grok_build:
            self._cli_build_stable(command[0])
        if self.args.codex_auth is not None and returncode != 0:
            from lu_machinery.dispatcher.providers.codex import task_home_policy

            # The sandbox has stopped, and its task-local CODEX_HOME goes with this scratch: a typed policy
            # refusal survives only here (#1083). The supervisor binds the thread to the run's own stdout.
            if (policy := task_home_policy(self.base / _CODEX_HOME)) is not None:
                self.receipt["codex_policy"] = policy
        self.receipt["import"] = {"status": "unchanged", "before": self.tip, "after": self.tip}
        if self.manifest is not None and init is not None:
            try:
                # Nothing inside may still write to the view while the host reads it.
                if not _readable(init, _CANARY_TIMEOUT):
                    raise Refused("savant_draft_refused: the sandbox's processes did not stop")
                if returncode == 0:  # a failed provider keeps its own failure; its partial edits are not drafted
                    if self.egress is not None:
                        # Nothing inside sends any more; stopped, the egress's upload ceiling state is final.
                        try:
                            self.egress.cleanup()
                        except Refused:
                            raise  # a cancel arriving here stays a cancel
                        except Exception:
                            raise Refused("savant_draft_refused: the run's egress did not stop") from None
                        if self.egress.ceiling_reached:
                            raise Refused("savant_draft_refused: the run reached its upload ceiling")
                    self.receipt["import"].update(self._draft(boundary / Path(SNAPSHOT_INSIDE).name))
            except _Cancelled:
                raise  # a cancelled launch is the run's own end, never a draft refusal
            except Refused as exc:
                self.receipt["import"].update(status="refused", reason=str(exc))
        return returncode

    def _stop_for_sources(self) -> None:
        # A client can treat a failed server as optional. Terminate the sandbox's PID-namespace
        # init and wait for it and bubblewrap to exit before returning EOF to the client, even if
        # the earlier stateless probe succeeded. Killing bubblewrap alone is asynchronous and
        # leaves init alive long enough for the client to exit on EOF and run a fallback.
        with self.init_lock:
            init = self.init
            if init is not None:
                with contextlib.suppress(OSError):
                    signal.pidfd_send_signal(init, signal.SIGKILL)
                _readable(init, _CANARY_TIMEOUT)
            if self.process is not None:
                with contextlib.suppress(OSError):
                    self.process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.process.wait(timeout=_CANARY_TIMEOUT)

    def _sandbox_init(self, descriptor: int, launcher: int) -> int:
        """A pidfd of the sandbox's PID-namespace init, from bubblewrap's first ``--json-status-fd`` document.

        The init is bubblewrap's own child (its parent is checked after the pidfd is open, so a reused number is
        refused). The pidfd becomes readable when the init exits, and the kernel ends and reaps every other process
        of the namespace before that exit completes.
        """
        buffer, deadline = b"", time.monotonic() + _CANARY_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _readable(descriptor, remaining):
                raise Refused("the sandbox's init was not reported in time")
            chunk = os.read(descriptor, 4096)
            buffer += chunk
            try:
                document, _end = json_depth.raw_decode(buffer.decode("utf-8").lstrip(), max_depth=4)
                break
            except (ValueError, RecursionError):
                if not chunk or len(buffer) > 65536:
                    raise Refused("the sandbox's init report is unreadable") from None
        pid = document.get("child-pid") if isinstance(document, dict) else None
        if type(pid) is not int or pid <= 1:
            raise Refused("the sandbox's init report names no process")
        pidfd = os.pidfd_open(pid)
        try:
            parent = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            parent = -1
        if parent != launcher:
            os.close(pidfd)
            raise Refused("the sandbox's init is not bubblewrap's child")
        return pidfd

    def _placed_agy(self, record: dict, home: Path, probes: list[dict]) -> None:
        """As in the local AGY sandbox, only a private login copy and verified input copies reach AGY."""
        from lu_machinery.agent_runtime import agy_accounts
        from lu_machinery.agent_runtime.review_mcp import _real_agy_token

        account = record.get("agy_account")
        try:
            canonical = agy_accounts.resolve_agy_account_label(account)
        except ValueError:
            raise Refused("placement_agy_account_invalid") from None
        if account != canonical or self.args.credential:
            raise Refused("placement_agy_account_invalid")
        try:
            token = (_real_agy_token().read_bytes() if account == agy_accounts.DEFAULT_AGY_ACCOUNT
                     else agy_accounts.read_agy_account_login(account))
        except (OSError, ValueError) as exc:
            raise Refused("placement_agy_login_unavailable") from exc
        if not token:
            raise Refused("placement_agy_login_unavailable")
        login = home.joinpath(*agy_accounts.LOGIN_PARTS)
        login.parent.mkdir(mode=0o700, parents=True)
        _write_private(login, token)
        probes.append({"op": "stat", "path": str(login), "expect_any": ["OK"]})
        if self.args.sources_mcp == "agy":
            from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets

            _, writers = sources_tool_sets()
            command, *args = sources_command()
            config = home / ".gemini" / "config"
            config.mkdir(mode=0o700)
            _write_private(config / "mcp_config.json", json.dumps({"mcpServers": {"sources": {
                "command": command, "args": args,
            }}}).encode())
            _write_private(login.parent / "settings.json", json.dumps({"permissions": {
                "deny": [f"mcp(sources/{name})" for name in writers],
            }}).encode())
        items = json_depth.loads(record["options"].get("inputs", "[]"), max_depth=64)
        confirmed = agy_sandbox.confirm_inputs(items, repo_root=self.repository)
        self.receipt.update(agy_account=account, inputs=agy_sandbox._input_proof(confirmed))
        if confirmed:
            directory = self.base / "agy-inputs"
            directory.mkdir(mode=0o700)
            for item in confirmed:
                _write_private(directory / str(item["index"]), item["data"])
                probes.extend([{"op": "stat", "path": item["mount"], "expect_any": ["OK"]},
                               {"op": "write_open", "path": item["mount"], "expect_any": ["EROFS"]}])

    def _claude_login(self, home: Path, repository: Path) -> tuple[tuple[Path, Path] | None, list[Path]]:
        """The selected Claude login's projection, wherever it lives: a private directory bound at its resolved
        path, and the read-only reads its key helper needs.

        The directory holds copies of the state its launch guard binds (#10619) and the CLI reads at start: the
        user settings, legacy global config and policy caches whole, the global config only as its ``env`` map
        and account and organisation ids. The CLI may rewrite them there; the directory goes with the run's
        scratch. A subscription receives only its short-lived access record. An API-key login's key helper
        (C-2643) must be ``cat <absolute file>``: that file is its selected credential, restored read-only; any
        other form is refused, since what it reads cannot be named. A profile store the CLI would prefer to the
        login is refused too. Nothing else of the login directory, and nothing of another login, is visible.
        """
        from lu_machinery.agent_runtime.env_sanitize import (
            CLAUDE_POLICY_CACHE_NAMES,
            CLAUDE_PROFILE_STORE_ENTRIES,
            claude_profile_store_dirs,
        )

        if self.args.claude_login is None:
            return None, []
        login = Path(self.args.claude_login)
        if not login.is_absolute() or not login.is_dir():
            raise Refused("--claude-login is not an absolute login directory")
        login = login.resolve(strict=True)
        if home.is_relative_to(login) or _overlaps(login, repository) or _overlaps(login, self.worktree):
            raise Refused("the Claude login directory overlaps HOME itself or the checkout")
        for store in claude_profile_store_dirs(os.environ):
            if any(os.path.lexists(store / name) for name in CLAUDE_PROFILE_STORE_ENTRIES):
                raise Refused("a Claude profile store would replace the selected login; it is not projected")
        copies: dict[Path, bytes] = {}
        for name in (*_CLAUDE_LOGIN_FILES, *CLAUDE_POLICY_CACHE_NAMES, _CLAUDE_GLOBAL_CONFIG):
            path = login / name
            try:
                status = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(status.st_mode) or status.st_size > _MAX_LOGIN_FILE:
                raise Refused("a Claude login file is not a regular file of bounded size")
            data = path.read_bytes()
            if name == _CLAUDE_GLOBAL_CONFIG:
                try:
                    config = json_depth.loads(data, max_depth=512)
                except ValueError:
                    raise Refused("the Claude global config is not JSON") from None
                if not isinstance(config, dict):
                    raise Refused("the Claude global config is not a JSON object")
                kept: dict[str, Any] = {key: config[key] for key in ("env",) if key in config}
                if isinstance(account := config.get("oauthAccount"), dict):
                    kept["oauthAccount"] = {key: account.get(key) for key in ("accountUuid", "organizationUuid")}
                data = json.dumps(kept).encode()
            copies[path] = data
        reads = []
        try:
            helper = json_depth.loads(copies.get(login / "settings.json", b"{}"), max_depth=512).get("apiKeyHelper")
        except (ValueError, AttributeError):
            helper = None
        access = None
        if helper is not None:
            words = shlex.split(helper) if isinstance(helper, str) else []
            key = Path(words[1]) if len(words) == 2 and words[0] == "cat" else None
            if key is None or not key.is_absolute() or key.is_symlink() or not key.is_file():
                raise Refused("the selected Claude key helper is not 'cat <absolute file>'")
            reads.append(Path(os.path.realpath(key)))
        elif os.path.lexists(login / ".credentials.json"):
            from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused
            from lu_machinery.agent_runtime.codex_accounts import checked_claude_access
            from lu_machinery.review.isolation import ReviewIsolationError

            try:
                access = checked_claude_access(login, home)
            except (OSError, ClaudeAccountRefused, ReviewIsolationError):
                raise Refused("claude_account_credentials_unavailable") from None
        projection = self.base / "claude-login"
        projection.mkdir(mode=0o700)
        for path, content in copies.items():
            _write_private(projection / path.name, content, 0o600)
        self.receipt["claude_login"] = {"copies": sorted(path.name for path in copies), "key_file": bool(reads)}
        if access is not None:
            # Mount a directory, not the current inode. The timer replaces the file by rename.
            reads.append(access)
            (projection / ".credentials.json").symlink_to(access / ".credentials.json")
        return (projection, login), reads

    def _codex_home(self, credentials: list[Path]) -> Path:
        """Project the task-local CODEX_HOME into this run's private scratch and return it.

        It holds the trusted Sources definition and a link to the selected account's ``auth.json``, which a
        ``--credential`` bind keeps writable for a token refresh. Nothing else of the real home is a layer
        of the run (A2: CLI overrides merge into the loaded layers rather than replace them). It sits beside
        TMPDIR, not in it: Codex creates no helper PATH aliases under its temporary directory.
        """
        auth = Path(self.args.codex_auth)
        if auth.is_absolute():
            auth = Path(os.path.realpath(auth))
        if not auth.is_absolute() or auth.name != "auth.json":
            raise Refused("--codex-auth is not an absolute auth.json path")
        home = self.base / _CODEX_HOME
        home.mkdir(mode=0o700)
        config = codex_home_config().encode()
        _write_private(home / "config.toml", config, 0o600)
        linked = auth.is_file()
        if linked:
            os.symlink(auth, home / "auth.json")
        self.receipt["codex_home"] = {"config_sha256": hashlib.sha256(config).hexdigest(),
                                      "auth": "linked" if linked else "absent",
                                      "auth_writable": auth in credentials}
        return home

    def _test_slots(self, boundary: Path) -> tuple[list[tuple[str, Path, Path]], dict[str, str]]:
        """Project only the verified host pool entries needed by governed tests."""
        try:
            if not test_slots.enabled():
                self.receipt["test_slots"] = {"bound": False, "reason": "disabled"}
                return [], {}
            entries, settings = test_slots.prepare_launcher_pool(os.environ)
        except test_slots.SlotError as exc:
            self.receipt["test_slots"] = {"bound": False, "reason": exc.reason}
            return [], {}
        target = test_slots._default_pool()
        source = boundary / "test-slots"
        source.mkdir(mode=0o700)
        mounts = [("--ro-bind", source, target)]
        # Keep the root read-only and the entries pinned. The sandbox cannot add slots or replace a
        # lock inode while a host test holds it. The host pool root and any unrelated entries stay hidden.
        for path in entries:
            placeholder = source / path.name
            if path.is_dir():
                placeholder.mkdir(mode=0o700)
            else:
                _write_private(placeholder, b"", 0o600)
            mounts.append(("--ro-bind" if path.name in test_slots.READONLY_POOL_ENTRIES else "--bind", path, target / path.name))
        self.receipt["test_slots"] = {"bound": False, "reason": "canary_unproven"}
        return mounts, settings

    def _cursor_sources_mcp(self, boundary: Path, home: Path) -> Path | None:
        """Stage Cursor's read-only Sources configuration and return its mount point."""
        if self.args.sources_mcp != "cursor":
            return None
        config = cursor_sources_mcp_config().encode()
        _write_private(boundary / _SOURCES_MCP, config, 0o600)
        self.receipt["sources_mcp"] = {"provider": "cursor", "config_sha256": hashlib.sha256(config).hexdigest()}  # not-a-parameter: MCP receipt format
        return home / _CURSOR_MCP_HOME

    def _cursor_build(self, executable: str) -> str:
        """Identify the unified Grok Build 2.x binary behind ``cursor-agent``, record it, refuse formal reviews or
        unrecognised builds, and return the identified entry point so a repointed alias cannot start another binary.
        """
        from lu_machinery.dispatcher.providers.cursor import CliBuildError, admit_build, cli_build

        try:
            build = cli_build(executable, self.args.provider_env)
            self.receipt["cli_build"] = build
            admit_build(build, formal=self.args.cursor_build == "legacy")
        except CliBuildError as exc:
            raise Refused(str(exc)) from None
        return build["entry_point"]

    def _grok_build(self, command: list[str]) -> str:
        """Identify the native ``grok`` build this run starts and record it with the model and effort the run requests,
        or refuse an unknown build; return its entry point, so a repointed alias cannot start another build.

        The CLI reports the model it ran but not its effort, so the receipt names the requested effort as such.
        """
        from lu_machinery.dispatcher.providers.grok import CliBuildError, cli_build

        try:
            self.receipt["cli_build"] = build = cli_build(command[0], self.args.provider_env, command)
        except CliBuildError as exc:
            raise Refused(str(exc)) from None
        return build["entry_point"]

    def _cli_build_stable(self, executable: str) -> None:
        """Whether the started CLI still resolves to the recorded entry point and bytes once the provider has exited.

        The provider is started by the same path, so an update that moved or rewrote the entry point while this run
        set up or ran leaves ``stable`` false, and ``verify`` refuses the run: its receipt cannot name the build.
        """
        from lu_machinery.dispatcher.providers.cursor import CliBuildError, entry_point_digest

        build = self.receipt["cli_build"]
        current: tuple[str, str] | None
        try:
            current = entry_point_digest(executable)
        except CliBuildError:
            current = None
        build["stable"] = current == (build["entry_point"], build["sha256"])

    def _cursor_permissions(self) -> bytes | None:
        """A read-only Cursor run's permission profile, else None.

        Without the Sources partition no Sources tool is allowed, and Cursor refuses an MCP call no rule allows.
        """
        if self.args.sources_mcp != "cursor":
            return None
        from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
        from lu_machinery.dispatcher.providers.cursor import read_only_cli_config

        try:
            readers, writers = sources_tool_sets()
        except Exception:  # Sources is optional; the shell rules are not
            readers, writers = (), ()
        config = read_only_cli_config(readers, writers).encode()
        self.receipt["cursor_permissions"] = {"config_sha256": hashlib.sha256(config).hexdigest()}
        return config

    def _probes(self, repository: Path, common: Path, sockets: list[Path], outputs: list[Path], tmp: Path,
                nonce: str, snapshot_only: bool = False,
                visible: Callable[[Path], bool] = lambda _path: True) -> list[dict]:
        """The canary's probes. ``visible`` says whether a host path is present inside the view (not emptied by a
        mask): the read-only bind can only be probed on a file the sandbox can see."""
        probes: list[dict] = []
        mount_refusal = ("EROFS", "EBUSY")

        def expect(op: str, path: Path | str, *outcomes: str, port: int | None = None) -> None:
            probes.append({"op": op, "path": str(path), "expect_any": list(outcomes), **({"port": port} if port else {})})

        if self.args.no_sources_relay:
            expect("stat", _SOURCES_INSIDE, "ENOENT")  # no host service is reachable through the boundary
        if snapshot_only:
            # Absent, not merely read-only: the worktree, the primary's tracked files and its Git metadata.
            expect("stat", self.worktree, "ENOENT")
            expect("stat", common / "HEAD", "ENOENT")
            # Even a mode-locked primary must be absent from a snapshot.
            expect("stat", repository, "ENOENT")
            if self.manifest is None:
                expect("create", Path(SNAPSHOT_INSIDE) / f".write-boundary-canary-{nonce}", "EROFS")
            else:  # a write run's own copy of the view takes edits; the probe leaves nothing behind
                expect("scratch_cycle", Path(SNAPSHOT_INSIDE) / f".write-boundary-canary-{nonce}", "OK")
            return self._common_probes(probes, expect, sockets, outputs, tmp, nonce)
        absent = repository / f".write-boundary-canary-{nonce}"
        if (tracked := _writable_tracked_file(repository, visible)) is not None:
            expect("write_open", tracked, "EROFS")
            expect("chmod", tracked, "EROFS")
        locked = not _owner_writable(repository, stat.S_ISDIR)
        if locked:
            root = repository.lstat()
            if not stat.S_ISDIR(root.st_mode) or root.st_uid != os.geteuid() or root.st_mode & 0o222:
                raise Refused("cannot prove the read-only bind on an inaccessible or foreign primary root")
            # An owner can reapply the current mode even to a 0555 directory. Require
            # EROFS here before accepting permission denials on the absent paths.
            expect("chmod", repository, "EROFS")
        for op in ("create", "mkdir", "rename", "unlink"):
            expect(op, absent, *("EROFS", "EACCES") if locked else ("EROFS",))
        for name in self.protected:
            path = common / name
            if path.is_dir():
                expect("create", path / f"canary-{nonce}", "EROFS")
            else:
                expect("write_open", path, "EROFS")
                expect("unlink", path, *mount_refusal)
            expect("rename", path, *mount_refusal)  # read-only parent or mount point: neither can be replaced
        dot_git = self.worktree / ".git"
        expect("write_open", dot_git, "EROFS")
        expect("rename", dot_git, *mount_refusal)
        # The worktree and Git stay read-only; HOME and TMPDIR are positive writable controls.
        for directory in (self.worktree, common / "objects"):
            expect("create", directory / f".write-boundary-canary-{nonce}", "EROFS")
        return self._common_probes(probes, expect, sockets, outputs, tmp, nonce)

    def _common_probes(self, probes: list[dict], expect: Callable, sockets: list[Path], outputs: list[Path],
                       tmp: Path, nonce: str) -> list[dict]:
        """Probes every view shares: writable HOME and TMPDIR, declared outputs, no loopback, bus or host socket."""
        for directory in (Path(os.environ.get("HOME") or Path.home()), tmp):
            expect("scratch_cycle", directory / f".write-boundary-canary-{nonce}", "OK")
        for path in outputs:
            if path.is_dir():
                expect("scratch_cycle", path / f".write-boundary-canary-{nonce}", "OK")
                expect("create", path.parent / f".write-boundary-canary-{nonce}", "EROFS")
            else:
                expect("write_open", path, "OK")
        for port in _LOOPBACK_PORTS:
            expect("connect_tcp", "127.0.0.1", "ECONNREFUSED", "ENETUNREACH", port=port)
        # The fixed Sources command cannot be redirected: its directory is a mount point and its interpreter's
        # installation is read-only.
        expect("rename", _INSIDE, "EBUSY")
        expect("create", _interpreter_root() / f".write-boundary-canary-{nonce}", "EROFS")
        if (abstract := agy_sandbox._host_abstract_socket()) is not None:
            expect("connect_abstract", abstract, "ECONNREFUSED")
        for path in sockets:
            expect("connect_unix", path, "ECONNREFUSED")
        runtime_dir = Path(f"/run/user/{os.getuid()}")
        for masked in (runtime_dir / "bus", os.environ.get("SSH_AUTH_SOCK"), "/run/dbus/system_bus_socket"):
            if masked and os.path.lexists(masked):
                expect("connect_unix", masked, "ENOENT")
        return probes

    def _view_probes(self, home: Path, data: list[Path], masks: list[Path], restores: list[Path], private: list[Path],
                     credentials: list[Path], own: list[Path], nonce: str, task_view: Path | None = None) -> list[dict]:
        """Canary checks of the view (decision A4): hidden host paths are absent, restored ones are present.

        Negative controls: the other providers' logins, each emptied private path, and every hidden entry below
        HOME and the data roots, found by walking from them through the restored paths' parents (bounded by
        ``_MAX_HIDDEN_PROBES``). They test existence or emptiness only and never read a file's content.
        Positive controls: the selected login, the checkouts and this task's own records are present.
        """
        probes: list[dict] = []
        seen: set[Path] = set()

        def absent(path: Path) -> None:
            if path not in seen and len(seen) < _MAX_HIDDEN_PROBES and _hidden(path, masks, restores):
                seen.add(path)
                probes.append({"op": "stat", "path": str(path), "expect_any": ["ENOENT"]})

        others = []
        for agent in ("claude", "codex", "agy", "opencode"):
            with contextlib.suppress(Exception):
                others += credential_files(agent, dict(os.environ))
        from lu_machinery.agent_runtime.agy_accounts import bound_login_files

        # A bound AGY account's login is proved absent whatever the view's masks say: a binding the masks miss
        # fails the canary instead of leaving that subscription's login readable to this worker.
        for path in bound_login_files(dict(os.environ)):
            probes.append({"op": "stat", "path": str(path), "expect_any": ["ENOENT"]})
            seen.add(path)
        for option, label in _GEMINI_PRIVATE.items():  # the relay's key and its binding are proved absent inside
            if (private_file := getattr(self.args, option)) is not None:
                if not _hidden(Path(private_file), masks, restores):
                    raise Refused(f"{label} lies where the run's view would show it")
                probes.append({"op": "stat", "path": private_file, "expect_any": ["ENOENT"]})
        for path in others:
            for name in (path, Path(os.path.realpath(path))):
                if name not in credentials:
                    absent(name)
        for path in private:
            if not path.is_dir():
                # /dev/null on a nodev mount refuses the open (EACCES); either way nothing of the file is readable.
                probes.append({"op": "read_byte", "path": str(path), "expect_any": ["EMPTY", "EACCES"]})
        # Breadth first from HOME, each emptied private directory and the data roots, into restored paths' parents.
        for start in (home, *(path for path in private if path.is_dir()), *data):
            pending, walked = [start], 0
            while pending and walked < 64:
                directory, walked = pending.pop(0), walked + 1
                try:
                    children = sorted(directory.iterdir())
                except OSError:
                    continue
                for child in children[:_MAX_PROBES_PER_DIRECTORY]:
                    if child in restores:
                        continue
                    # Descend through the empty launch directory, still checking each unmounted child.
                    if (child in masks or (task_view is not None and task_view.is_relative_to(child))
                            or any(restore != child and restore.is_relative_to(child) for restore in restores)):
                        pending.append(child)
                    else:
                        absent(child)
        for path in (*credentials, *own):
            probes.append({"op": "stat", "path": str(path), "expect_any": ["OK"]})
        # The fixed Sources interpreter's parents below an emptied root cannot be moved aside (review F1): HOME's
        # come from its read-only lower layer (EXDEV), a data root's or private root's tmpfs is read-only.
        interpreter = _interpreter_root()
        for root in (home, *data, *(path for path in private if path.is_dir())):
            if interpreter.is_relative_to(root) and interpreter != root:
                top = root / interpreter.relative_to(root).parts[0]
                probes.append({"op": "rename", "path": str(top), "expect_any": ["EXDEV", "EROFS", "EBUSY"]})
                break
        for path in private:
            if path.is_dir():
                probes.append({"op": "create", "path": str(path / f".write-boundary-canary-{nonce}"),
                               "expect_any": ["EROFS"]})
        if self.args.codex_auth is not None:
            # The task-local Codex configuration holds the trusted Sources definition: it refuses a write.
            probes.append({"op": "write_open", "path": str(self.base / _CODEX_HOME / "config.toml"),
                           "expect_any": ["EROFS"]})
        if self.args.sources_mcp == "cursor":
            probes.append({"op": "write_open", "path": str(home / _CURSOR_MCP_HOME), "expect_any": ["EROFS"]})
            # A read-only Cursor run's permission profile is present where Cursor reads it.
            probes.append({"op": "stat", "path": str(home / _CURSOR_CLI_CONFIG_HOME), "expect_any": ["OK"]})
        return probes

    def _report(self, descriptor: int) -> list | None:
        chunks: list[bytes] = []
        deadline = time.monotonic() + _CANARY_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            if not _readable(descriptor, remaining):
                break
            chunk = os.read(descriptor, 65536)
            if not chunk:
                with contextlib.suppress(ValueError):
                    report = json_depth.loads(b"".join(chunks), max_depth=512)
                    return report.get("probes") if isinstance(report, dict) else None
                return None
            chunks.append(chunk)
        raise Refused("the write boundary canary did not report in time")

    def _read_view(self, view: Path, needles: tuple[bytes, ...], accounts: re.Pattern[bytes] | None
                   ) -> dict[str, bytes]:
        """Every regular file of the view, read once below directory descriptors that never follow a link.

        Each component is opened with ``O_NOFOLLOW`` relative to its parent's descriptor, so no entry a sandbox
        process plants can lead outside the view. An entry that is not a directory or a single-link regular file,
        an excluded, unprintable or screened name, a path over ``MAX_VIEW_PATH_BYTES``, more than
        ``MAX_VIEW_ENTRIES`` entries or more than ``--snapshot-bytes`` bytes of content and paths refuse the draft;
        the listing is read lazily, so memory stays within those bounds. Refusals never name the entry: names are
        the model's.
        """
        assert self.args.snapshot_bytes is not None
        refusal, limit = "savant_draft_refused", self.args.snapshot_bytes
        files: dict[str, bytes] = {}
        total = entries = 0
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        pending = [""]
        try:  # the view root is the sandbox's too: it can take away its permissions
            root = os.open(view, flags | os.O_DIRECTORY)
        except OSError as exc:
            raise Refused(f"{refusal}: the view could not be read ({type(exc).__name__})") from None

        def below(prefix: str) -> int:
            # One component at a time: O_NOFOLLOW holds for each, not only the last.
            current = os.dup(root)
            for part in prefix.split("/")[:-1]:
                try:
                    nested = os.open(part, flags | os.O_DIRECTORY, dir_fd=current)
                finally:
                    os.close(current)
                current = nested
            return current

        try:
            while pending:
                prefix = pending.pop()
                directory = below(prefix)
                try:
                    with os.scandir(directory) as listing:
                        for entry in listing:
                            entries += 1
                            if entries > MAX_VIEW_ENTRIES:
                                raise Refused(f"{refusal}: the view holds more than {MAX_VIEW_ENTRIES} entries")
                            relative = prefix + entry.name
                            if (not relative.isprintable() or _sensitive(os.fsencode(relative), needles, accounts)
                                    or any(_SNAPSHOT_EXCLUDED.fullmatch(part) for part in relative.split("/"))):
                                raise Refused(f"{refusal}: an entry has an excluded, unprintable or screened name")
                            encoded = len(os.fsencode(relative))
                            if encoded > MAX_VIEW_PATH_BYTES:
                                raise Refused(f"{refusal}: a path is longer than {MAX_VIEW_PATH_BYTES} bytes")
                            # Paths count against the budget too, as at snapshot time: they are kept in memory.
                            total += encoded
                            if total > limit:
                                raise Refused(f"{refusal}: the edited view holds more than {limit} bytes")
                            try:
                                descriptor = os.open(entry.name, flags, dir_fd=directory)
                            except OSError:
                                raise Refused(f"{refusal}: an entry is not a directory or a regular file") from None
                            try:
                                info = os.fstat(descriptor)
                                if stat.S_ISDIR(info.st_mode):
                                    if relative.count("/") + 1 >= MAX_VIEW_DEPTH:
                                        raise Refused(f"{refusal}: the view nests deeper than {MAX_VIEW_DEPTH} levels")
                                    pending.append(relative + "/")
                                    continue
                                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                                    raise Refused(f"{refusal}: an entry is not a directory or a single-link regular file")
                                total += info.st_size
                                if total > limit:
                                    raise Refused(f"{refusal}: the edited view holds more than {limit} bytes")
                                data = os.read(descriptor, info.st_size + 1) if info.st_size else b""
                                if len(data) != info.st_size:
                                    raise Refused(f"{refusal}: a file changed while it was read")
                                files[relative] = data
                            finally:
                                os.close(descriptor)
                finally:
                    os.close(directory)
        except OSError as exc:
            raise Refused(f"{refusal}: the view could not be read ({type(exc).__name__})") from None
        finally:
            os.close(root)
        return files

    def _draft(self, view: Path) -> dict:
        """A write run's edits of its view as a Git patch against the start commit, written to ``--draft-patch-fd``.

        ``run`` calls it only after the run's init has exited (``_sandbox_init``). Each file is read once
        (``_read_view``), and Git gets those bytes, never the view's paths. More than ``MAX_DRAFT_PATHS`` edits,
        an edit outside ``--owned-path``, a new file outside the read paths or at, above or below a path the view
        left out (``_holds``), and edited bytes the view's own screen would refuse (``_sensitive``) refuse the
        draft. The primary is only read, for the changed files' blobs (``cat-file``); Git builds the before and
        after trees of the changed paths in a private bare repository that shares nothing with it, and the tree
        delta must be exactly the validated paths. Settlement checks the paths again. An empty dict means nothing
        changed.
        """
        from lu_machinery.dispatcher.ownership import outside_owned

        assert self.manifest is not None and self.args.snapshot_bytes is not None
        refusal, limit = "savant_draft_refused", self.args.snapshot_bytes
        needles, accounts = _screen(refusal)
        files = self._read_view(view, needles, accounts)
        edits: dict[str, str | None] = {}  # path: the Git mode of its new bytes, or None when deleted
        for path, data in files.items():
            baseline = self.manifest.get(path)
            if baseline is None or hashlib.sha256(data).digest() != baseline[2]:
                edits[path] = baseline[0] if baseline else "100644"
        edits.update(dict.fromkeys(self.manifest.keys() - files.keys()))
        if not edits:
            return {}
        if len(edits) > MAX_DRAFT_PATHS:
            raise Refused(f"{refusal}: the run edited more than {MAX_DRAFT_PATHS} files")
        if outside := outside_owned(edits, self.args.owned_path):
            raise Refused(f"{refusal}: {len(outside)} edited path(s) lie outside the owned paths")
        if any(_sensitive(files[path], needles, accounts) for path, mode in edits.items() if mode is not None):
            raise Refused(f"{refusal}: an edit holds a private key, a token, a configured secret or a host name")
        # A new file goes only where the run saw the start commit: below a --read-path (all of it without one),
        # where the snapshot listed every path. There it must not be, sit above or sit below a path the view left
        # out (by name, kind or content): Git would replace what the run never read. The primary is not read for
        # this; the snapshot's own listing answers it.
        reads = [path.rstrip("/") for path in self.args.read_path]
        for path in edits:
            if path in self.manifest:
                continue
            if reads and not any(path == read or path.startswith(read + "/") for read in reads):
                raise Refused(f"{refusal}: a new file lies outside the --read-path view")
            if _holds(self.left_out, path):
                raise Refused(f"{refusal}: a new file names a path of the start commit that the view left out")
        changed = sorted(path for path in edits if path in self.manifest)
        # The only read of the primary after the run: the changed files' own blobs, by id, never fetching.
        originals = _cat_blobs(self.repository, [self.manifest[path][1] for path in changed], refusal)
        # The draft's own repository holds just the changed paths before and after; it shares nothing with the
        # primary, so no Git step can write or freshen the primary's objects.
        work = self.base / "draft"
        work.mkdir(mode=0o700)
        draft = work / "draft.git"
        object_format = "sha256" if len(self.tip) == 64 else "sha1"
        _plain_git(work, "init", "--bare", "-q", "--template=", f"--object-format={object_format}", str(draft),
                   refusal=refusal)
        env = {"GIT_INDEX_FILE": str(work / "index")}

        def blob(data: bytes) -> str:
            return _plain_git(draft, "hash-object", "-w", "--no-filters", "--stdin", data=data,
                              refusal=refusal).decode().strip()

        def tree(entries: list[str]) -> str:
            _plain_git(draft, "update-index", "-z", "--index-info", data="".join(entries).encode(), env=env,
                       refusal=refusal)
            return _plain_git(draft, "write-tree", env=env, refusal=refusal).decode().strip()

        before = tree([f"{self.manifest[path][0]} {blob(data)}\t{path}\0"
                       for path, data in zip(changed, originals, strict=True)])
        # Deletions first, so a file may replace a deleted directory and a directory a deleted file.
        after = tree([f"0 {'0' * len(self.tip)}\t{path}\0" if mode is None else f"{mode} {blob(files[path])}\t{path}\0"
                      for path, mode in sorted(edits.items(), key=lambda item: item[1] is not None)])
        delta = _plain_git(draft, "diff-tree", "-r", "-z", "--name-only", "--no-renames", before, after,
                           refusal=refusal)
        if {os.fsdecode(name) for name in delta.split(b"\0") if name} != set(edits):
            raise Refused(f"{refusal}: Git's tree change differs from the validated edits")
        patch = _plain_git_bounded(draft, "diff-tree", "-r", "-p", "--binary", "--full-index", "--no-renames",
                                   "--no-ext-diff", "--no-textconv", before, after, max_bytes=4 * limit,
                                   refusal=refusal)
        # Into the supervisor's unnamed file: an interrupted or late write leaves nothing anyone can find, and
        # settlement names it only for a done run whose receipt gives this size and digest.
        try:
            written = 0
            while written < len(patch):
                if not (count := os.pwrite(self.args.draft_patch_fd, patch[written:], written)):
                    raise OSError("short write")
                written += count
        except OSError:
            raise Refused(f"{refusal}: the patch could not be written") from None
        return {"status": "drafted", "patch_sha256": hashlib.sha256(patch).hexdigest(), "paths": sorted(edits),
                "bytes": len(patch)}

    def current_tip(self) -> str:
        """The dispatched branch's tip as the worker sees it now (its private layer, else the launch tip)."""
        return self.tip

    def _close_config_proj_fds(self) -> None:
        while self.config_proj_fds:
            fd = self.config_proj_fds.pop()
            with contextlib.suppress(OSError):
                os.close(fd)

    def cleanup(self) -> None:
        self._close_config_proj_fds()
        with self.init_lock:
            init = self.init
            self.init = None
            if init is not None:
                with contextlib.suppress(OSError):
                    signal.pidfd_send_signal(init, signal.SIGKILL)
                _readable(init, _CANARY_TIMEOUT)
                os.close(init)
        if self.process is not None and self.process.poll() is None:
            # bwrap is the PID namespace's parent: every process of the sandbox ends with it.
            with contextlib.suppress(OSError):
                self.process.kill()
            self.process.wait()
        if self.status_read is not None:
            os.close(self.status_read)
            self.status_read = None
        if self.receipt.get("status") in ("ran", "interrupted") and "import" not in self.receipt:
            # Read-only mounts leave the branch tip unchanged, including interrupted runs.
            self.receipt["import"] = {"status": "unchanged", "before": self.tip, "after": self.tip}
        if self.gh is not None:
            self.gh.cleanup()
            self.receipt["github_reads"] = list(self.gh.records)
        if self.relay is not None:
            with contextlib.suppress(Exception):
                self.relay.cleanup()
            self.receipt["sources"] = self.relay.evidence()
        if self.sources_capture is not None:
            try:
                self.sources_capture.close()
            except OSError:
                self.receipt.setdefault("sources", {})["capture_sha256"] = None
        if self.broker is not None:
            with contextlib.suppress(Exception):
                self.broker.cleanup()
            self.receipt["broker"] = list(self.broker.records)
        if self.egress is not None:
            with contextlib.suppress(Exception):
                self.egress.cleanup()
            self.receipt["egress"] = list(self.egress.records)
            self.receipt["egress_overflow_count"] = self.egress.overflow_count
            if isinstance(self.egress, agy_sandbox.MonitorReadEgress):
                self.receipt["monitor_reads"] = self.egress.monitor_evidence()
            if self.args.gemini_api_key_file is not None:
                self.receipt["gemini_api"] = self.egress.gemini_evidence()
            if self.egress.upload_ceiling is not None:
                self.receipt["upload_ceiling"] = {"limit": self.egress.upload_ceiling, "sent": self.egress.uploaded,
                                                  "reached": self.egress.ceiling_reached}
        for path in self.created_outputs:
            with contextlib.suppress(OSError):
                if path.stat().st_size == 0:
                    path.unlink()
        if self.created_interpreter:
            with contextlib.suppress(OSError):
                (self.worktree / ".venv").unlink()
        if self.created:
            if self.session_export is not None and self.receipt.get("status") in ("ran", "interrupted"):
                self._export_session()
            try:
                _remove(self.base)
            except OSError as exc:
                self.receipt["cleanup"] = f"residue: {type(exc).__name__}"

    def _export_session(self) -> None:
        """Export only allowlisted conversation/transcript files before ``_remove`` deletes the scratch."""
        from lu_machinery.dispatcher import session_retention

        if self.session_export is None:
            return
        provider, source_dir, run_nonce, account, log_file = self.session_export
        dest_root = Path(self.args.placement_state) if self.args.placement_state else None
        server = "peer" if self.args.placement_state else "main"
        try:
            self.receipt["session"] = session_retention.export_sandbox_session(
                provider, source_dir, task_id=self.args.task_id, run_nonce=run_nonce,
                account=account, server=server, log_file=log_file, dest_root=dest_root,
                trusted_root=self.base,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self.receipt["session"] = session_retention.missing_session(
                provider, server=server, account=account, reason=f"export_error:{type(exc).__name__}",
            )


def call_main(argv: list[str]) -> int:
    """``call <verb>``: send one broker request from inside a write boundary; the payload is JSON on stdin."""
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.dispatcher.write_boundary call",
        description="Send a named GitHub read or task-bound Fleet request to the read-only boundary's host broker.\n"
                    "The payload is one JSON object on stdin; docs/runbooks/write-worker-boundary.md lists each verb's "
                    "fields.",
        epilog="Example:\n  echo '{\"name\": \"pull\", \"number\": 123}' | python -m lu_machinery.dispatcher.write_boundary call github-read\n"
               "Outputs: the host step's stdout and stderr.\n"
               "Exit codes: the host step's status; 2 when the broker refuses the request or no broker is present.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("verb", choices=_BROKER_VERBS, help="Named broker operation")
    args = parser.parse_args(argv)
    if broker_path() is None:
        print("write boundary broker: not inside a write boundary", file=sys.stderr)
        return 2
    try:
        payload = json_depth.loads(sys.stdin.read() or "{}", max_depth=512)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        print("write boundary broker: the payload is not one JSON object", file=sys.stderr)
        return 2
    reply = broker_call(args.verb, payload)
    sys.stdout.write(str(reply.get("stdout", "")))
    sys.stderr.write(str(reply.get("stderr", "")))
    code = reply.get("returncode")
    return code if type(code) is int and 0 <= code < 256 else 1


def _pr_number(text: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,7}", text):
        raise argparse.ArgumentTypeError("--pr must be a PR number")
    return int(text)


def _positive_bytes(value: str) -> int:
    if not (value.isascii() and value.isdecimal() and len(value) <= 12 and int(value) > 0):
        raise argparse.ArgumentTypeError("expected a positive byte count")
    return int(value)


def read_path(value: str) -> str:
    """A repository-relative path in Git's form: no absolute, dot, empty or control-character component."""
    parts = value.removesuffix("/").split("/")  # raw components: PurePosixPath would drop "." ones
    if (not value or len(value) > 4096 or value.startswith(("/", "-")) or not value.isprintable()
            or any(part in ("", ".", "..") for part in parts)):
        raise argparse.ArgumentTypeError("expected a repository-relative path such as lu_machinery/config")
    return value


def main(argv: list[str]) -> int:
    if argv[:1] == ["call"]:
        return call_main(argv[1:])
    parser = argparse.ArgumentParser(
        prog="lu_machinery.dispatcher.write_boundary",
        description="Run one dispatched provider inside the dispatcher's bubblewrap boundary (#423, #100).\n"
                    "Internal launcher used by the worker; not run by hand.",
        epilog="Example (internal):\n  python -m lu_machinery.dispatcher.write_boundary --task-id review-628 "
               "--worktree /path/to/worktree --scratch /path/to/scratch --receipt /path/to/receipt -- /usr/bin/true\n"
               "Outputs: the provider's stdout and stderr; the boundary receipt at --receipt.\n"
               f"Exit codes: the provider's status, or {REFUSED} when the boundary refuses to start it.\n"
               "Related: docs/runbooks/write-worker-boundary.md",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--task-id", required=True, help="Dispatched task id, for example review-628")
    parser.add_argument("--worktree", required=True, help="Absolute path of the linked review worktree")
    parser.add_argument("--scratch", required=True, help="This task's private boundary scratch directory")
    parser.add_argument("--receipt", required=True, help="Boundary receipt output path")
    parser.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only",
                        help="The dispatch mode; workspace-write only for a Savant run with --snapshot-bytes, "
                        "--draft-patch-fd and --no-github-relays, whose tools edit their own copy of the view "
                        "(default: read-only)")
    parser.add_argument("--draft-patch-fd", type=int, help="An inherited descriptor of an empty, unnamed regular "
                        "file (O_TMPFILE) that takes a workspace-write run's patch against the start commit after "
                        "the run exits, e.g. 3 (default: none)")
    parser.add_argument("--owned-path", action="append", default=[],
                        help="A path a workspace-write run's draft may change, e.g. docs/x.md; repeatable, "
                        "required with --draft-patch-fd (default: none)")
    parser.add_argument("--runtime", help="The read-only Codex task's existing private scratch lease")
    parser.add_argument("--pr", type=_pr_number, help="The PR the task record names (a review's PR); in a private "
                        "repository github-read acts on this PR only (default: the open PR "
                        "of the dispatched branch against the default branch, bound on first use)")
    parser.add_argument("--output", action="append", help="A declared output file the provider writes")
    parser.add_argument("--task-artifacts", action="store_true",
                        help="Grant this read-only task its own persistent artifacts and final Fleet delivery")
    parser.add_argument("--placement-launch", type=_positive_bytes,
                        help="Placed read-only launch number, e.g. 1. Defer final delivery to main. Only launches "
                             "with --pr get the public read-only gh shim. Sources requires a matching task and "
                             "projection (default: local launch)")
    parser.add_argument("--placement-github-network", action="append", type=ipaddress.ip_network, default=[],
                        help="GitHub egress range verified by main, repeatable and required for placed launches")
    parser.add_argument("--placement-state", help="Peer state directory to mask, required for placed launches")
    parser.add_argument("--credential", action="append", help="A provider credential file, or login directory, a refresh rewrites")
    parser.add_argument("--claude-login", help="The selected Claude login directory; its guard-bound state is "
                        "projected as private copies")
    parser.add_argument("--codex-auth", help="The selected Codex account's auth.json, linked into a task-local "
                        "CODEX_HOME that holds only the Sources server")
    parser.add_argument("--sources-mcp", choices=(*_SOURCES_MCP_ROUTES, "agy"),
                        help="Sources projection used by the read-only provider (default: none)")
    parser.add_argument("--openai-api-key", action="store_true",
                        help="Read-only OpenCode OpenAI API-key launch: omit the worktree .venv alias and refuse "
                             "escaping symlinks in the final projected worktree (default: false)")
    parser.add_argument("--gemini-api-key-file",
                        help="Host path of the Gemini API key the launcher's relay adds to this read-only OpenCode "
                             "run's Neon requests, e.g. /path/to/key; the file never enters the view (default: no relay)")
    parser.add_argument("--gemini-api-accounts-file",
                        help="Host path of the account binding that names the key files, e.g. /path/to/accounts.json; "
                             "required with --gemini-api-key-file and kept out of the view (default: none)")
    parser.add_argument("--cursor-build", choices=("any", "legacy"),
                        help="Identify and record the cursor-agent build the provider is; legacy also refuses every "
                        "other build, for a run that can become a review of record (default: no check)")
    parser.add_argument("--grok-build", action="store_true",
                        help="Identify and record the native grok build the provider is, with its requested model and "
                        "effort, and refuse any other build (default: no check)")
    parser.add_argument("--upload-ceiling", type=_positive_bytes,
                        help="At most this many bytes sent upstream by the whole run, e.g. 16777216 (default: none)")
    parser.add_argument("--no-github-relays", action="store_true",
                        help="Start neither GitHub read relay nor the gh shim inside (default: both start)")
    parser.add_argument("--no-sources-relay", action="store_true",
                        help="Start no Sources relay, so its socket is absent inside (default: it starts)")
    parser.add_argument("--monitor-reads", action="store_true",
                        help="Let the egress proxy answer GET reads of the Monitor API's read routes for a local "
                             "read-only launch with GitHub relays (default: every Monitor read is refused)")
    parser.add_argument("--snapshot-bytes", type=_positive_bytes,
                        help="Write a read-only snapshot of the published start commit at most this large, e.g. "
                        f"67108864, at {SNAPSHOT_INSIDE} (default: none)")
    parser.add_argument("--read-path", action="append", default=[], type=read_path,
                        help="Repository path the snapshot is limited to, e.g. lu_machinery/config; repeatable, "
                        f"at most {MAX_READ_PATHS} (default: the whole tree)")
    parser.add_argument("--host-env", action="append", default=[],
                        help="NAME=VALUE of the dispatcher's host configuration, for the launcher only (default: none)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Provider argv after --; executable must be absolute")
    args = parser.parse_args(argv)
    if len(args.read_path) > MAX_READ_PATHS or (args.read_path and args.snapshot_bytes is None):
        parser.error(f"--read-path needs --snapshot-bytes and is repeatable at most {MAX_READ_PATHS} times")
    write = args.mode == "workspace-write"
    if args.placement_launch is not None:
        if write or args.snapshot_bytes is not None:
            parser.error("--placement-launch requires a read-only launch without a snapshot")
        # A placed PR review can use the same public-only gh shim as a local review.
        # Deferred delivery still disables the separate broker's named github-read verb.
        args.no_github_relays = args.no_github_relays or args.pr is None
        args.no_sources_relay = args.no_sources_relay or args.sources_mcp is None
        if args.placement_state is None or not any(network.version == 4 for network in args.placement_github_network):
            parser.error("--placement-launch requires peer state and a verified GitHub network list")
    elif args.placement_github_network or args.placement_state is not None:
        parser.error("--placement-github-network and --placement-state require --placement-launch")
    elif args.sources_mcp == "agy":
        parser.error("--sources-mcp agy requires --placement-launch")
    if args.task_artifacts and (write or (args.no_github_relays and args.placement_launch is None)):
        parser.error("--task-artifacts requires read-only mode and the host broker")
    if args.monitor_reads and (write or args.no_github_relays or args.placement_launch is not None):
        parser.error("--monitor-reads requires a local read-only launch with GitHub relays (not Savant or placed)")
    if args.openai_api_key and (
            write or args.placement_launch is not None or args.snapshot_bytes is not None
            or args.sources_mcp != "opencode" or len(args.credential or ()) != 1):
        parser.error("--openai-api-key requires read-only --sources-mcp opencode with one --credential "
                     "and no --placement-launch or --snapshot-bytes")
    if (args.gemini_api_key_file is None) != (args.gemini_api_accounts_file is None):
        parser.error("--gemini-api-key-file and --gemini-api-accounts-file need each other")
    if args.gemini_api_key_file is not None and (
            write or args.placement_launch is not None or args.snapshot_bytes is not None or args.openai_api_key
            or args.sources_mcp != "opencode" or args.credential):
        parser.error("--gemini-api-key-file requires read-only --sources-mcp opencode without --credential, "
                     "--openai-api-key, --placement-launch or --snapshot-bytes")
    if write != (args.draft_patch_fd is not None) or write != bool(args.owned_path) or (
            write and (args.snapshot_bytes is None or args.upload_ceiling is None or not args.no_github_relays
                       or not args.no_sources_relay or args.sources_mcp is not None)):
        parser.error("--mode workspace-write needs --draft-patch-fd, --owned-path, --snapshot-bytes, "
                     "--upload-ceiling, --no-github-relays and --no-sources-relay, without --sources-mcp; "
                     "--draft-patch-fd and --owned-path need it")
    if write:
        try:
            info = os.fstat(args.draft_patch_fd)
            os.set_inheritable(args.draft_patch_fd, False)  # never into the sandbox or a Git step
        except (OSError, OverflowError):
            info = None
        # Only the supervisor's own fresh, unnamed file: never a named one a write could reach by path.
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 0 or info.st_size != 0:
            parser.error("--draft-patch-fd must name an empty, unnamed regular file")
    receipt = {"schema": SCHEMA, "task_id": args.task_id, "mode": args.mode, "status": "refused", "started_at": _now()}
    if not _TASK_ID.fullmatch(args.task_id):
        receipt["reason"] = "unsafe task id"
        _write_receipt(Path(args.receipt), receipt)
        return REFUSED
    args.provider_env = dict(os.environ)  # the provider's own environment, before the host context is applied
    args.provider_env.pop(PLACEMENT_HOST_CONTEXT_ENV, None)
    args.provider_env.pop(agy_sandbox.REVIEW_MAIN_ENV, None)
    for name in _PLACED_FLEET_ENV:
        # Only the placed unit's host options may select the relay. The sandbox never gets these settings.
        args.provider_env.pop(name, None)
        if args.placement_launch is not None:
            os.environ.pop(name, None)
    for item in args.host_env:
        name, equals, value = item.partition("=")
        placed_fleet = args.placement_launch is not None and name in _PLACED_FLEET_ENV
        if (name not in _HOST_CONTEXT and not placed_fleet) or not equals or "\0" in value:
            receipt["reason"] = f"--host-env names an unknown variable: {name[:40]}"
            _write_receipt(Path(args.receipt), receipt)
            return REFUSED
        # The launcher's own host steps read it; the provider keeps its own environment.
        if value or name in _HOST_EMPTY_IS_SET or placed_fleet:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    if not os.path.isabs(os.environ.get("LU_AGY_ACCOUNTS_FILE") or os.sep):
        # Resolved here it would name another file than the dispatcher admitted, and the canary would miss b's login.
        receipt["reason"] = "LU_AGY_ACCOUNTS_FILE is relative"
        _write_receipt(Path(args.receipt), receipt)
        return REFUSED
    boundary = None

    def cancelled(_signum, _frame):
        raise _Cancelled("cancelled")

    previous = signal.signal(signal.SIGTERM, cancelled)
    try:
        boundary = _Boundary(args, receipt)
        return boundary.run()
    except Exception as exc:  # every failure refuses; nothing falls back to an unsandboxed run
        if receipt["status"] != "ran":
            receipt["reason"] = str(exc) if isinstance(exc, Refused) else f"setup failed: {type(exc).__name__}: {exc}"[:500]
            print(f"write boundary refused: {receipt['reason']}", file=sys.stderr)
            return REFUSED
        receipt.update(status="interrupted", reason=f"{exc if isinstance(exc, Refused) else type(exc).__name__}")
        return REFUSED
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if boundary is not None:
                boundary.cleanup()
        finally:
            receipt["finished_at"] = _now()
            _write_receipt(Path(args.receipt), receipt)
            signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
