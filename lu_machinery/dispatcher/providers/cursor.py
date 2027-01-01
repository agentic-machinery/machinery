"""Cursor print-mode execution and assistant stream extraction."""

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
from collections.abc import Mapping
from pathlib import Path

from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.dispatcher.providers import has_ambient_sources_config, workspace_sources_refusal
from lu_machinery.dispatcher.providers.stream_json import SOURCES_SERVER, one_model
from lu_machinery.dispatcher.providers.stream_json import model_observer as _observe
from lu_machinery.dispatcher.types import Invocation, ParsedResult, TaskSpec
from lu_machinery.review.model_catalog import fast_variant_refusal

MODEL_SOURCE = "cursor-stream-json"
_LOG = logging.getLogger(__name__)

CLI = "cursor-agent"
# The two builds ``cursor-agent`` can name (machinery-infra #1777). The legacy Cursor CLI prints its date-and-commit
# version, which also names its ``versions/<version>/cursor-agent`` entry point. The unified Grok Build CLI (2.x)
# prints ``grok X.Y.Z (<commit>[, public A.B.C]) [unified]`` from its ``agent-host`` entry point
# (https://docs.grok.com/build/whats-new#faq; the bracket marker is an observed banner, 2026-12-01).
LEGACY, UNIFIED = "legacy", "unified"
_LEGACY_VERSION = re.compile(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}-[0-9a-f]{7,40}")
_UNIFIED_BANNER = re.compile(
    r"grok (2\.[0-9]{1,4}\.[0-9]{1,4}) \([0-9a-f]{7,40}(?:, public [0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})?\) \[unified\]")
_UNIFIED_ENTRY = re.compile(r"agent-host(?:-(2\.[0-9]{1,4}\.[0-9]{1,4}))?")
_VERSION_TIMEOUT = 30
_MAX_BANNER = 4096


class CliBuildError(ValueError):
    """A ``cursor-agent`` build that may not run this task; ``code`` is the typed refusal."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _version_banner(executable: str, env: Mapping[str, str]) -> str:
    """The one line ``executable --version`` prints: the fleet's bounded CLI runner (minimal environment, own process
    group, output and time limits), so no spawn, read or wait failure escapes as anything but a typed refusal."""
    from lu_machinery.cli_health.check import _run_bounded_command

    result, reason = _run_bounded_command(
        (executable, "--version"), env={name: env[name] for name in ("PATH", "HOME") if env.get(name)},
        timeout=_VERSION_TIMEOUT, combine_stderr=False)
    if result is None:
        raise CliBuildError("cursor_cli_build_unknown", f"--version did not run ({reason})")
    if result.returncode != 0:
        raise CliBuildError("cursor_cli_build_unknown", f"--version exited with status {result.returncode}")
    lines = result.text.strip().splitlines()
    if len(result.text) > _MAX_BANNER or len(lines) != 1:
        raise CliBuildError("cursor_cli_build_unknown", "--version did not print exactly one line")
    return lines[0].strip()


_MAX_BUILD_FILES = 20_000
_SINGLE_TURN_FLAG = "--single-turn"
_SINGLE_TURN_TOKENS = (b'"--single-turn"', b"'--single-turn'")
_MAX_CLI_SCRIPT_BYTES = 32 * 1024 * 1024


def _file_digest(path: str) -> str:
    """One regular file's SHA-256, never following a link and never blocking on a FIFO or device."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CliBuildError("cursor_cli_build_unknown", "the build holds a file that is not a regular file")
        handle, fd = os.fdopen(fd, "rb"), -1  # the file object owns the descriptor from here
        with handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_run_markers(path: str) -> None:
    """Check the marker directory without following links or reading live marker bodies."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    # Cursor can unlink a marker after enumeration when its process exits.
                    continue
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
                        or not re.fullmatch(r"[1-9][0-9]*", entry.name)):
                    raise CliBuildError("cursor_cli_build_unknown", "the .running directory holds an invalid PID marker")
    finally:
        os.close(fd)


def _tree_digest(root: Path) -> str:
    """The SHA-256 of a whole build directory: each regular file's relative path and digest, in sorted order.

    The legacy launcher is a shell script that runs the ``node`` and JavaScript beside it, so only the whole
    ``versions/<version>`` directory names the build that runs. The top-level ``.running`` directory is excluded
    after validating the PID marker entries that Cursor writes at startup and unlinks on exit. Symlinks and special
    files in the build are refused.
    """
    def refuse(exc: OSError) -> None:
        raise exc

    root_str = os.fspath(root)
    rows: list[str] = []
    for directory, subdirectories, files in os.walk(root_str, onerror=refuse):
        for name in subdirectories:
            if os.path.islink(os.path.join(directory, name)):
                raise CliBuildError("cursor_cli_build_unknown", "the build directory holds a link")
        if directory == root_str and ".running" in subdirectories:
            _validate_run_markers(os.path.join(directory, ".running"))
            subdirectories.remove(".running")
        for name in files:
            path = os.path.join(directory, name)
            rows.append(f"{os.path.relpath(path, root_str)}\0{_file_digest(path)}")
            if len(rows) > _MAX_BUILD_FILES:
                raise CliBuildError("cursor_cli_build_unknown", "the build directory holds too many files")
    return hashlib.sha256("\n".join(sorted(rows)).encode("utf-8", errors="surrogateescape")).hexdigest()


def entry_point_digest(executable: str) -> tuple[str, str]:
    """The entry point ``executable`` resolves to and the SHA-256 of the build it runs; any failure is a refusal.

    A legacy entry point in its ``versions/<version>`` directory is that whole directory; any other is its own file.
    """
    entry = os.path.realpath(executable)
    path = Path(entry)
    try:
        if path.name == CLI and path.parent.parent.name == "versions":
            # The launcher file itself must be a regular file; the tree digest then covers it and its payload.
            _file_digest(entry)
            return entry, _tree_digest(path.parent)
        return entry, _file_digest(entry)
    except OSError as exc:
        raise CliBuildError("cursor_cli_build_unknown", f"the entry point is unreadable ({type(exc).__name__})") from None


def cli_build(executable: str, env: Mapping[str, str]) -> dict[str, str]:
    """Which ``cursor-agent`` build ``executable`` is, from its version banner and entry point, or a refusal.

    The banner and the entry point must name the same build. A legacy banner whose entry point is ``agent-host``,
    a unified banner from any other entry point, a versioned entry point that names another version, and a banner
    neither build prints are refused (``cursor_cli_build_ambiguous``, ``cursor_cli_build_unknown``).
    """
    entry, digest = entry_point_digest(executable)
    banner = _version_banner(executable, env)
    if entry_point_digest(executable) != (entry, digest):
        raise CliBuildError("cursor_cli_build_ambiguous", "the entry point changed while its version was read")
    path = Path(entry)
    unified = _UNIFIED_BANNER.fullmatch(banner)
    if _LEGACY_VERSION.fullmatch(banner):
        channel, version = LEGACY, banner
        versions_dir = path.parent.parent.name == "versions"
        if path.name != CLI or (versions_dir and path.parent.name != version):
            raise CliBuildError("cursor_cli_build_ambiguous",
                                f"legacy version {version} from an entry point named {path.name!r} in {path.parent.name!r}")
    elif unified is not None:
        channel, version = UNIFIED, unified.group(1)
        named = _UNIFIED_ENTRY.fullmatch(path.name)
        if named is None or named.group(1) not in (None, version):
            raise CliBuildError("cursor_cli_build_ambiguous",
                                f"unified version {version} from an entry point named {path.name!r}")
    else:
        raise CliBuildError("cursor_cli_build_unknown", "the version banner names neither the legacy nor the unified build")
    return {"channel": channel, "version": version, "banner": banner, "entry_point": entry, "sha256": digest}


# The dispatch options that make a read-only run a review the verdict recorder can publish: a review branch or PR,
# or a bound review attempt (``store.review_binding``).
_REVIEW_IDENTITY_OPTIONS = ("branch", "pr", "review_attempt", "review_id", "attempt_id")


def formal_review(spec: TaskSpec) -> bool:
    """Whether a run can become a review of record: a read-only run pinned to a review branch, a PR or a bound
    review attempt. A contract canary is pinned to a head with none of them, so it may run on any recognised build
    and record it.
    """
    return spec.mode == "read-only" and any(spec.options.get(name) for name in _REVIEW_IDENTITY_OPTIONS)


def admit_build(build: Mapping[str, str], *, formal: bool) -> None:
    """Refuse a formal review on a build no qualification admits: only the legacy build reviews (phase 1 of #1777)."""
    if formal and build.get("channel") != LEGACY:
        raise CliBuildError("cursor_cli_build_unqualified",
                            f"{build.get('channel')} build {build.get('version')} is not qualified for formal review")


def supports_single_turn(build: Mapping[str, str]) -> bool:
    """Whether an identified legacy ``cursor-agent`` build registers ``--single-turn`` (#1933).

    Legacy installs execute ``<versions>/<version>/index.js`` beside the launcher script. Reading that
    regular file without following symlinks and under a byte cap verifies the hidden ``--single-turn``
    option exists before ``build()`` passes it; any other layout, unreadable file, or build without the
    option returns ``False`` so callers keep today's argv and strict attestation governs.
    """
    if build.get("channel") != LEGACY:
        return False
    entry_point = build.get("entry_point")
    if not isinstance(entry_point, str) or not entry_point:
        return False
    entry = Path(entry_point)
    if not entry.is_absolute() or entry.name != CLI or entry.parent.parent.name != "versions":
        return False
    script = entry.parent / "index.js"
    fd = -1
    try:
        fd = os.open(os.fspath(script), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_CLI_SCRIPT_BYTES:
            return False
        handle, fd = os.fdopen(fd, "rb"), -1
        with handle:
            payload = handle.read(_MAX_CLI_SCRIPT_BYTES + 1)
    except OSError:
        return False
    finally:
        if fd >= 0:
            os.close(fd)
    if len(payload) > _MAX_CLI_SCRIPT_BYTES:
        return False
    return any(token in payload for token in _SINGLE_TURN_TOKENS)


def _init_model(event: object) -> str | None:
    """The model a ``system``/``init`` event reports; no other event attests one."""
    if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init":
        model = event.get("model")
        if isinstance(model, str) and model.strip():
            return model
    return None


def _reported(event: object) -> tuple[str, ...]:
    model = _init_model(event)
    return () if model is None else (model,)


def model_observer(stdout_path):
    """Attest the running task's model from complete init events, under ``parse``'s exactly-one rule.

    The review recorder resolves a Cursor author from its task record, so a running author's PR is
    reviewable only once the record carries this attestation (#12014); settlement re-derives it from
    the whole stream.
    """
    return _observe(stdout_path, _reported)


def _shell_rule(claude_rule: str) -> str:
    """Cursor's form of one Claude ``Bash(cmd sub *)`` deny: ``Shell(cmd:sub*)``, the base command and an args glob.

    Cursor's ``*`` matches any text and a rule matches each command of a compound one
    (https://cursor.com/docs/cli/reference/permissions), so ``git:push*`` refuses ``git push`` with any arguments.
    """
    command, _, arguments = claude_rule.removeprefix("Bash(").removesuffix(")").removesuffix(" *").partition(" ")
    return f"Shell({command}:{arguments}*)"


def read_only_cli_config(readers: tuple[str, ...], writers: tuple[str, ...]) -> str:
    """The ``cli-config.json`` a read-only run reads: the permission profile of a read-only Claude run.

    ``--mode ask`` refused every shell call, ``git diff`` and ``sha256sum`` included (2026-11-15 bench). Cursor
    takes per-command rules only from this file and rewrites it at every start, so the write boundary puts a private
    copy at HOME's ``.cursor/cli-config.json``, discarded with the run's scratch. Every shell command
    runs except the Git and GitHub writes Claude's profile denies. Native WebFetch can run without prompting.
    File writes and the Sources tools that persist entries are denied, and deny wins over allow.
    ``allowlist`` approval with no ``--force`` refuses any other call that needs approval.
    Cursor's own sandbox stays off, as Claude's per-shell prefix is stripped: a nested
    bubblewrap cannot start, and the read-only whole-process boundary is the launcher's.
    """
    from lu_machinery.dispatcher.providers.claude import _READ_DENIES
    from lu_machinery.dispatcher.write_boundary import _CURSOR_SOURCES_SERVER as server

    deny = [_shell_rule(rule) for rule in _READ_DENIES.split(",") if rule.startswith("Bash(")]
    config = {
        "version": 1,
        # Cursor's schema requires ``editor``; a profile without it is a repair case, and a failed repair falls back
        # to Cursor's defaults, which allow only ``Shell(ls)`` (cursor-agent 2026.11.13).
        "editor": {"vimMode": False},
        "approvalMode": "allowlist",
        "autoAcceptWebSearch": True,
        "sandbox": {"mode": "disabled"},
        "permissions": {
            "allow": ["Shell(*)", "Read(*)", "WebFetch(*)", *(f"Mcp({server}:{name})" for name in readers)],
            "deny": ["Write(*)", *deny, *(f"Mcp({server}:{name})" for name in writers)],
        },
    }
    return json.dumps(config, indent=2) + "\n"


def workspace_write_cli_config(readers: tuple[str, ...], writers: tuple[str, ...]) -> str:
    """The per-invocation ``cli-config.json`` for a workspace-write Cursor run: allow readers, deny writers.

    Passed via ``CURSOR_CONFIG_DIR`` so ``~/.cursor/cli-config.json`` and ``HOME`` are never modified.
    Cursor evaluates explicit ``permissions.deny`` before ``--force`` auto-approval.
    """
    config = {
        "version": 1,
        "editor": {"vimMode": False},
        "approvalMode": "allowlist",
        "autoAcceptWebSearch": True,
        "sandbox": {"mode": "disabled"},
        "permissions": {
            "allow": ["Shell(*)", "Read(*)", "Write(*)", *(f"Mcp({SOURCES_SERVER}:{name})" for name in readers)],
            "deny": [*(f"Mcp({SOURCES_SERVER}:{name})" for name in writers)],
        },
    }
    return json.dumps(config, indent=2) + "\n"


def _workspace_config_dir(spec: TaskSpec, env: Mapping[str, str], *, require_server: bool) -> str | None:
    """Create a task-local ``CURSOR_CONFIG_DIR`` carrying ``cli-config.json`` with Sources writer denies."""
    from lu_machinery.common.repo_root import ProductRootError

    try:
        readers, writers = sources_tool_sets()
    except (FileNotFoundError, ProductRootError):
        if require_server:
            raise
        return None
    content = workspace_write_cli_config(readers, writers).encode("utf-8")
    scratch_raw = env.get("LU_TASK_SCRATCH")
    if isinstance(scratch_raw, str) and scratch_raw.strip():
        scratch = Path(scratch_raw)
        if not scratch.is_absolute() or scratch.is_symlink():
            raise ValueError("cursor_config_dir_unsafe: LU_TASK_SCRATCH must be an absolute non-symlink path")
        directory = scratch / "cursor-config"
        prune_parent: Path | None = None
    else:
        parent = spec.final_file.parent / ".cursor-configs"
        digest = hashlib.sha256(spec.task_id.encode("utf-8")).hexdigest()[:24]
        directory = parent / digest
        prune_parent = parent
    if spec.options.get("dry_run") == "True":
        return str(directory)
    if prune_parent is not None:
        if prune_parent.is_symlink():
            raise ValueError("cursor_config_dir_unsafe: .cursor-configs parent must not be a symlink")
        prune_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("cursor_config_dir_unsafe: config directory must not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(directory, dir_flags)
    except OSError as exc:
        raise ValueError(f"cursor_config_dir_unsafe: could not open config directory: {exc}") from None
    try:
        try:
            fd = safe_open_below(dir_fd, "cli-config.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        except OSError as exc:
            raise ValueError(f"cursor_config_dir_unsafe: could not write cli-config.json: {exc}") from None
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
    finally:
        os.close(dir_fd)
    if prune_parent is not None:
        try:
            now = time.time()
            for stale in prune_parent.iterdir():
                if stale != directory and not stale.is_symlink() and stale.is_dir() and stale.stat().st_mtime < now - 3600:
                    shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            pass
    return str(directory)


def build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    argv = [CLI, "-p", "--model", spec.model, "--output-format", "stream-json", "--trust"]
    argv += ["--workspace", str(spec.worktree)]
    child_env = env.copy()
    if spec.mode == "read-only":
        # The rules are read_only_cli_config's, never a workspace's own .cursor/cli.json. --approve-mcps loads the
        # projected Sources relay; only the tools that file allows run.
        argv += ["--disable-project-configs", "--approve-mcps"]
    elif spec.mode == "workspace-write":
        if refusal := workspace_sources_refusal(spec, env):
            raise ValueError(refusal)
        ambient = has_ambient_sources_config("cursor", worktree=spec.worktree, env=env)
        if not ambient:
            _LOG.warning(
                "cursor_sources_mcp_unavailable: cursor-agent CLI has no per-invocation MCP server flag or env var "
                "and neither %s/.cursor/mcp.json nor ~/.cursor/mcp.json defines an active %r server",
                spec.worktree,
                SOURCES_SERVER,
            )
        if (config_dir := _workspace_config_dir(spec, env, require_server=ambient)) is not None:
            child_env["CURSOR_CONFIG_DIR"] = config_dir
        argv += ["--approve-mcps", "--sandbox", "disabled", "--force"]
    else:
        raise ValueError(f"cursor: unsupported mode {spec.mode!r}")
    if spec.options.get("dry_run") != "True":
        # Before the provider starts: an unrecognised build never runs, and only the legacy build reviews. The
        # write boundary identifies again the executable it starts and records that build in its receipt.
        found = shutil.which(CLI, path=child_env.get("PATH", os.defpath))
        if found is None:
            raise CliBuildError("cursor_cli_build_unknown", f"{CLI} is not on PATH")
        formal = formal_review(spec)
        identified = cli_build(found, child_env)
        admit_build(identified, formal=formal)
        if formal and supports_single_turn(identified):
            argv.append(_SINGLE_TURN_FLAG)
    return Invocation(argv, spec.prompt_file.read_bytes(), child_env, None)


def parse(stdout: str, stderr: str, returncode: int, final_text: str | None) -> ParsedResult:
    parts, messages, result, error = [""], [], {}, None
    models = set()
    for line in jsonl_lines(stdout):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=512)
        except ValueError:
            error = "cursor: invalid JSON stream"
            continue
        if not isinstance(event, dict):
            error = "cursor: invalid event"
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            if (model := _init_model(event)) is not None:
                models.add(model)
        elif event.get("type") == "result":
            result = event
            if event.get("is_error") or event.get("subtype") != "success":
                error = "cursor: terminal result unsuccessful"
        elif event.get("type") == "error":
            error = "cursor: terminal error"
        elif event.get("type") == "tool_call":
            # Text before a tool call narrates the work; the reply is the turn after the last one.
            parts, messages = [""], []
        elif event.get("type") == "text" and isinstance(event.get("content"), str):
            parts[-1] += event["content"]
        elif event.get("role") == "assistant" or event.get("type") == "assistant":
            content = event.get("message", event)
            content = content.get("content") if isinstance(content, dict) else None
            if isinstance(content, list):
                content = "".join(
                    p["text"]
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
                )
            if isinstance(content, str) and content.strip():
                messages.append(content.strip())
                parts.extend([content, ""])
    # The terminal result concatenates the run's assistant messages with no separator, gluing
    # a trailing "VERDICT:" line onto the previous sentence; the separate messages keep it.
    # Only messages of the final turn remain, so narration before a tool call is not the reply.
    text = "\n\n".join(messages)
    if not text:
        text = result.get("result")
        if not isinstance(text, str) or not text.strip():
            text = "\n\n".join(p.strip() for p in parts if p.strip()) or None
    usage = result.get("usage")
    usage = usage if isinstance(usage, dict) else None
    if returncode:
        error = f"cursor: exited with status {returncode}"
    fast = any(fast_variant_refusal("cursor", name) for name in models)
    if fast:
        # Cursor may answer with another model than the one asked for. Merged work does not rescue such a run (#3980).
        error = "cursor: fast_model_reported: the run used a fast variant, which the fleet never accepts"
    return ParsedResult(
        text,
        usage,
        error or (None if result and text else "cursor: missing result"),
        one_model(models),
        incomplete=fast,
    )
