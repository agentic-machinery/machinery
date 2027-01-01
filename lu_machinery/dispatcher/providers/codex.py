"""Codex exec flags and JSONL output, extracted from the existing adapter."""

import contextlib
import copy
import hashlib
import io
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

from lu_machinery.agent_runtime.adapters.codex import _sources_read_only_flags
from lu_machinery.agent_runtime.adapters.codex_events import classify_provider_message, codex_outcome, parse_exec_stream
from lu_machinery.agent_runtime.attempt_safe_read import AttemptReadError, safe_read_attempt_file
from lu_machinery.agent_runtime.sources_read_only import sources_server_path, sources_tool_sets
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.dispatcher.providers import is_ukrainian_content_task, load_product_sources_server
from lu_machinery.dispatcher.providers.stream_json import SOURCES_SERVER
from lu_machinery.dispatcher.types import Invocation, ParsedResult, SafetyFilterRefusal, TaskSpec, mcp_failure_counts
from lu_machinery.orchestration.task_record_causes import SUBJECT_POLICY_REFUSAL_CAUSE

_LOG = logging.getLogger(__name__)

# JSON Schema keywords that OpenAI strict structured output refuses; a schema with any of them is normalized
# before Codex receives it. A fact of the provider's API, so the provider owns it: building a launch must not
# import product modules, which a machinery-only runtime cannot (the 0.1.48 contract canary).
_OPENAI_STRICT_FORBIDDEN_KEYWORDS = frozenset({
    "allOf", "oneOf", "not", "if", "then", "else", "dependentRequired", "dependentSchemas", "propertyNames",
    "patternProperties", "minProperties", "maxProperties", "uniqueItems", "$schema", "$id",
})

# Both launch modes skip approvals, and Codex then refuses before running any command that holds a literal `rm` with a
# force option, nested shells, `env`, `sudo` and `trap` actions included (its dangerous-command check, ForcedRm). Every
# Codex rejection in seven days of worker sessions was this class (#2115), so the worker learns the rule up front.
_SHELL_RULES = (
    "Shell commands: Codex refuses, without running it, any command that contains `rm` with a force option "
    "(`-f`, `-rf`, `-fr`, `--force` or any flag group with `f`), wherever it appears: in a pipeline, a list, "
    "`if` or `for`, `$(...)`, `bash -c`, `env`, `sudo` or a `trap` action. Delete without the force option: "
    "`rm -r -- <path>` or `rm -- <file>`; commands run without a terminal, so rm does not prompt. When the path may "
    "be missing, guard it: `test ! -e <path> || rm -r -- <path>`."
)

# Failure codes (agent_runtime) for a provider that cannot take the run now: usage limits and no capacity.
_OUT_OF_CAPACITY = frozenset({"rate_limited", "provider_overloaded"})
_POLICY_REFUSALS = frozenset({"cyber_policy", "bio_policy", "misalignment_policy_violation"})
_POLICY_MESSAGE_CODES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cyber_policy", re.compile(r"This (?:request|content) (?:was|has been) flagged for (?:possible )?cyber")),
    (
        "bio_policy",
        re.compile(r"This (?:request|content) (?:was|has been) flagged for (?:possible )?(?:biological\b|bio\b)"),
    ),
    (
        "misalignment_policy_violation",
        re.compile(
            r"This request (?:violated the misalignment policy\.|was blocked due to a misalignment policy violation\.)"
        ),
    ),
)
_STDERR_EXCERPT = 500
_CREATE_PROCESS_REJECTION = re.compile(r'''\bCreateProcess\s*\{\s*message\s*:\s*(?P<message>["']?Rejected\b)''')
UNKNOWN_EXEC_REJECTION = "exec_rejection_unknown"
EXEC_REJECTION_REASONS = frozenset({
    UNKNOWN_EXEC_REJECTION, "exec_policy_rejected", "exec_launch_failed",
    "exec_launch_failed_os_error_2", "exec_launch_failed_os_error_7",
})
_EXEC_POLICY_REASONS = frozenset({
    "blocked by policy",
    "rm -f style commands are not permitted. Use a safer approach",
    "approval required by policy, but AskForApproval is set to Never",
    "approval required by policy, but AskForApproval::Granular.sandbox_approval is false",
    "approval required by policy rule, but AskForApproval::Granular.rules is false",
})
# A terminal style prefix can end immediately before the first diagnostic word.
_STDERR_CAUSE_START = r"(?:\b|(?:\x1b\[|\x9b)[0-9;:]*m)"
_STDERR_CAUSE_PATTERNS = {
    "rate_limit": r"hit your usage limit|rate limit exceeded|unexpected status 429",
    "auth": r"not logged in|authentication failed|unexpected status 401",
    "network": r"temporary failure in name resolution|failed to resolve host|connection refused",
    "permission": r"permission denied|operation not permitted|sandbox refused",
    "process_terminated": r"killed by signal|signal: 9 \(SIGKILL\)|signal: 15 \(SIGTERM\)",
}


# MCP client failures in Codex's own stderr log lines (#2466). Only the startup notice names its server; an rmcp
# transport failure or a tool-router startup failure names none. The phase is the MCP step that failed.
_CODEX_LOG_PREFIX = r"^(?:\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+)?"
_MCP_STARTUP_UNAVAILABLE = re.compile(
    _CODEX_LOG_PREFIX + r'WARN\s+codex_mcp_startup: MCP server unavailable server_name="(?P<server>[\w.-]{1,64})"'
)
_MCP_TRANSPORT_CLOSED = re.compile(_CODEX_LOG_PREFIX + r"ERROR\s+rmcp::transport::worker: worker quit with fatal: ")
_MCP_ROUTER_STARTUP = re.compile(
    _CODEX_LOG_PREFIX + r"ERROR\s+codex_core::tools::router: error=(?P<phase>[a-z][a-z/_-]{0,63}) failed: "
    r"failed to get client: MCP startup failed"
)


@dataclass(frozen=True)
class CodexParsedResult(ParsedResult):
    exec_rejection_reasons: tuple[str, ...] = ()


def mcp_failure(line: str) -> tuple[str, str, str] | None:
    """Return ``(server, phase, attribution)`` for a Codex MCP client start or transport failure line.

    A dispatched Codex run configures exactly one MCP server, Sources (``build`` and the write boundary's
    task-local ``codex_home_config``), so a failure line that names no server is that server's; the attribution
    says which rule named it, ``line`` or ``sole_configured_server``. ``mcp_failures`` withdraws the second rule
    for a run whose log names another server.
    """
    if match := _MCP_STARTUP_UNAVAILABLE.match(line):
        return match["server"], "initialize", "line"
    if _MCP_TRANSPORT_CLOSED.match(line):
        return SOURCES_SERVER, "transport", "sole_configured_server"
    if match := _MCP_ROUTER_STARTUP.match(line):
        return SOURCES_SERVER, match["phase"], "sole_configured_server"
    return None


def mcp_failures(stderr: str) -> list[tuple[str, str, str]]:
    """Every MCP failure in a Codex stderr log, each ``(server, phase, attribution)`` as ``mcp_failure`` reads it.

    When the log names a server other than Sources, Sources was not the run's only server (a workspace-write run
    also loads its account's ``config.toml``), so a failure that names no server is recorded as ``unknown`` and
    ``unnamed`` rather than credited to Sources.
    """
    failures = [failure for line in jsonl_lines(stderr) if (failure := mcp_failure(line.strip())) is not None]
    if any(attribution == "line" and server != SOURCES_SERVER for server, _, attribution in failures):
        return [
            ("unknown", phase, "unnamed") if attribution == "sole_configured_server" else (server, phase, attribution)
            for server, phase, attribution in failures
        ]
    return failures


def exec_rejection_reason(line: str) -> str | None:
    """Classify a Codex process rejection without returning its command or diagnostic text."""
    match = _CREATE_PROCESS_REJECTION.search(line)
    if match is None:
        return None

    wrapper = line[match.start("message"):].rstrip()
    if not wrapper.endswith("}"):
        return UNKNOWN_EXEC_REJECTION
    wrapper = wrapper[:-1].rstrip()
    # Rust Debug quotes the message and the Rejected payload independently.
    # Unsupported escapes or a truncated diagnostic fall back to the safe unknown code.
    try:
        if wrapper.startswith('"'):
            wrapper = json_depth.loads(wrapper, max_depth=1)
        payload = wrapper.removeprefix("Rejected").strip()
        if payload.startswith("(") and payload.endswith(")"):
            payload = payload[1:-1].strip()
        if payload.startswith('"'):
            payload = json_depth.loads(payload, max_depth=1)
    except (ValueError, RecursionError):
        return UNKNOWN_EXEC_REJECTION

    if payload.startswith("Failed to create unified exec process:"):
        if payload.endswith(" (os error 2)"):
            return "exec_launch_failed_os_error_2"
        if payload.endswith(" (os error 7)"):
            return "exec_launch_failed_os_error_7"
        return "exec_launch_failed"
    if payload.startswith("Command denied by sandbox:"):
        return "exec_launch_failed"
    command, delimiter, reason = payload.rpartition("` rejected: ")
    if payload in _EXEC_POLICY_REASONS or (
        delimiter and command.startswith("`")
        and (reason in _EXEC_POLICY_REASONS
             or (reason.startswith("policy forbids commands starting with `") and reason.endswith("`")))
    ):
        return "exec_policy_rejected"
    return UNKNOWN_EXEC_REJECTION


def _provider_literal_type(value: object) -> str:
    """Return the JSON Schema scalar type required by OpenAI strict mode."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    raise ValueError("Codex structured-output const/enum values must be JSON scalars")


def _normalize_provider_schema_types(value: object) -> None:
    """Add strict-validator type annotations without changing constraints."""
    if isinstance(value, list):
        for item in value:
            _normalize_provider_schema_types(item)
        return
    if not isinstance(value, dict):
        return
    for key, item in list(value.items()):
        if key in {"properties", "$defs"} and isinstance(item, Mapping):
            for subschema in item.values():
                _normalize_provider_schema_types(subschema)
            continue
        _normalize_provider_schema_types(item)
    if "type" in value:
        return
    if "const" in value:
        value["type"] = _provider_literal_type(value["const"])
    elif "enum" in value:
        enum_types = {_provider_literal_type(item) for item in value["enum"]}
        value["type"] = next(iter(enum_types)) if len(enum_types) == 1 else sorted(enum_types)
    elif {"properties", "required"}.intersection(value):
        value["type"] = "object"
    elif {"items", "minItems", "maxItems"}.intersection(value):
        value["type"] = "array"


def _normalize_codex_strict_node(value: object) -> None:
    """Translate schema keywords to OpenAI strict mode without mangling property names."""
    if isinstance(value, list):
        for item in value:
            _normalize_codex_strict_node(item)
        return
    if not isinstance(value, dict):
        return
    if "oneOf" in value and "anyOf" not in value:
        value["anyOf"] = value.pop("oneOf")
    for keyword in _OPENAI_STRICT_FORBIDDEN_KEYWORDS:
        value.pop(keyword, None)
    if "$ref" in value:
        reference = value["$ref"]
        value.clear()
        value["$ref"] = reference
        return
    if value.get("type") == "object":
        properties = value.get("properties")
        if isinstance(properties, Mapping):
            value["additionalProperties"] = False
            value["required"] = list(properties)
    for key, item in list(value.items()):
        if key in {"properties", "$defs"} and isinstance(item, Mapping):
            for subschema in item.values():
                _normalize_codex_strict_node(subschema)
            continue
        _normalize_codex_strict_node(item)


def _needs_openai_strict(node: object) -> bool:
    if isinstance(node, dict):
        if bool(_OPENAI_STRICT_FORBIDDEN_KEYWORDS & node.keys()):
            return True
        for key, value in node.items():
            if key in {"properties", "$defs"} and isinstance(value, Mapping):
                if any(_needs_openai_strict(subschema) for subschema in value.values()):
                    return True
                continue
            if _needs_openai_strict(value):
                return True
        return False
    if isinstance(node, list):
        return any(_needs_openai_strict(value) for value in node)
    return False


def openai_strict_schema(document: dict, *, wrapped: bool = False) -> dict:
    """The schema Codex can bind. The receipt schema is unchanged.

    Strict mode rejects ``if``, unrequired properties, and forbidden keywords.
    ``missing_capabilities`` is legal on the receipt only when correctness is
    uncertain, so the bound schema omits it. A Codex reply never carries the field,
    which the receipt already accepts, and a correct reply still cannot smuggle one in.
    """
    from lu_machinery.dispatcher.change_report import transport

    # Resolve references before strict normalization drops $id and siblings of $ref.
    schema = transport(document) if wrapped else copy.deepcopy(document)
    payload = schema["properties"]["payload"] if wrapped else schema
    properties = payload.get("properties")
    if isinstance(properties, dict):
        properties.pop("missing_capabilities", None)
    _normalize_provider_schema_types(schema)
    _normalize_codex_strict_node(schema)
    if not isinstance(schema, dict):
        raise ValueError("codex: output schema is not an object")
    return schema


def _strict_schema_path(spec: TaskSpec, document: dict) -> str:
    directory = spec.final_file.parent / ".codex-schemas"
    path = directory / f"{spec.task_id}.json"
    from lu_machinery.dispatcher.change_report import transport

    wire = openai_strict_schema(document, wrapped=True) if _needs_openai_strict(document) else transport(document)
    content = json.dumps(wire, separators=(",", ":")).encode("utf-8")
    derived_digest = hashlib.sha256(content).hexdigest()
    spec.options["provider_output_schema_sha256"] = derived_digest
    if spec.options.get("dry_run") == "True":
        return str(path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError:
        path.unlink(missing_ok=True)
        fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    verified = safe_read_attempt_file(path, trusted_root=directory)
    if hashlib.sha256(verified).hexdigest() != derived_digest:
        raise ValueError("codex strict output schema verification failed")
    try:
        now = time.time()
        for stale in directory.glob("*.json"):
            if stale != path and stale.stat().st_mtime < now - 3600:
                stale.unlink(missing_ok=True)
    except OSError:
        pass
    return str(path)


def _toml_inline_table(mapping: Mapping[str, str]) -> str:
    return "{" + ",".join(f"{json.dumps(key)}={json.dumps(value)}" for key, value in mapping.items()) + "}"


def _workspace_sources_transport(
    spec: TaskSpec | None = None,
    child_env: dict[str, str] | None = None,
) -> list[str]:
    """The Sources transport flags for a workspace-write run, from ``product_root()/.mcp.json``.

    Write workers run outside the boundary, so no task-local config.toml defines Sources. Supports
    both HTTP ``url`` (with headers kept out of argv via ``env_http_headers``) and stdio
    ``command``/``args``/``env`` (scoped to the MCP child via ``mcp_servers.sources.env`` so it
    never alters the scrubbed Codex agent process environment)/``cwd`` entries from the product
    checkout's ``.mcp.json`` (never the task worktree). Fails closed on malformed entries or when
    Sources is missing on a Ukrainian-content task; warns when missing on other tasks.
    """
    server = load_product_sources_server("codex")
    if server is None:
        if spec is not None and is_ukrainian_content_task(spec.options):
            raise ValueError(
                f"codex_sources_mcp_unavailable: product .mcp.json declares no active {SOURCES_SERVER!r} "
                "MCP server for this Ukrainian-content write task"
            )
        _LOG.warning(
            "codex_sources_mcp_unavailable: product .mcp.json declares no active %r MCP server; "
            "continuing without dispatcher-configured Sources transport",
            SOURCES_SERVER,
        )
        return []
    if server.url is not None:
        flags = ["-c", "mcp_servers.sources.url=" + json.dumps(server.url)]
        if server.headers:
            header_env_map: dict[str, str] = {}
            for index, (header, value) in enumerate(server.headers.items()):
                env_name = f"LU_CODEX_SOURCES_HEADER_TOKEN_{index}"
                header_env_map[header] = env_name
                if child_env is not None:
                    child_env[env_name] = value
            flags += ["-c", "mcp_servers.sources.env_http_headers=" + _toml_inline_table(header_env_map)]
        return flags
    assert server.command is not None
    flags = [
        "-c",
        "mcp_servers.sources.command=" + json.dumps(server.command),
        "-c",
        "mcp_servers.sources.args=" + json.dumps(list(server.args)),
    ]
    if server.env:
        flags += ["-c", "mcp_servers.sources.env=" + _toml_inline_table(server.env)]
    if server.cwd is not None:
        flags += ["-c", "mcp_servers.sources.cwd=" + json.dumps(server.cwd)]
    return flags


def build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    from lu_machinery.dispatcher.checks import check_model_admission
    from lu_machinery.dispatcher.write_boundary import PLACEMENT_HOST_CONTEXT_ENV

    prompt = spec.prompt_file.read_bytes()
    check_model_admission(spec.agent, spec.model, spec.mode, spec.options, prompt)
    child_env = env.copy()
    argv = ["codex", "exec", "--json", "-C", str(spec.worktree), "-m", spec.model, "-o", str(spec.final_file)]
    if spec.options.get("output_schema_path") is not None:
        from lu_machinery.dispatcher.output_schema import load

        document = load(spec.options)
        schema_path = _strict_schema_path(spec, document)
        argv += ["--output-schema", schema_path]
    if spec.effort is not None:
        argv += ["-c", f"model_reasoning_effort={spec.effort}"]
    if spec.options.get("orchestrator_stream"):
        from lu_machinery.lib.context_profiles import resolve_coordinator_profile

        profile = resolve_coordinator_profile(spec.agent, spec.model)
        compact_limit = profile.get("coordinator_auto_compact_tokens") if profile else None
        if type(compact_limit) is int and compact_limit > 0:
            argv += ["-c", f"model_auto_compact_token_limit={compact_limit}"]
    # The worker's shell commands (push gate, nested dispatch, Fleet) read the task binding from the environment
    # the dispatcher, or the read-only boundary inside its sandbox, gave Codex. A project's .codex/config.toml can
    # narrow what Codex passes its shell (inherit = "core" keeps only HOME, PATH, TMPDIR and the like; #2109), so
    # the launch pins the shell to that whole credential-free environment. Codex's default excludes stay on: names
    # containing KEY, SECRET or TOKEN (the Sources header tokens included) never reach the shell.
    argv += ["-c", 'shell_environment_policy.inherit="all"', "-c", "shell_environment_policy.ignore_default_excludes=false"]
    # The launch's one developer_instructions setting; the common launch boundary puts the rules core before it.
    argv += ["-c", "developer_instructions=" + json.dumps(_SHELL_RULES)]
    # Hosted connectors run on the provider's side, out of the egress proxy's sight (#7181). Sources is the
    # read-only boundary's relay for reviews; only Sources readers are enabled in either mode. A
    # workspace-write run has no boundary config, so the argv also names the server's transport.
    placed = bool(os.environ.get(PLACEMENT_HOST_CONTEXT_ENV))
    if spec.mode == "read-only" and placed and sources_server_path() is None:
        if is_ukrainian_content_task(spec.options) or b"mcp__sources__" in prompt:
            raise ValueError("codex_sources_undeclared: mcp__sources__ tools are unavailable")
        sources = ["-c", f"mcp_servers.{SOURCES_SERVER}.enabled=false",
                   "--disable", "plugins", "--disable", "skill_mcp_dependency_install"]
    else:
        sources = _sources_read_only_flags(sources_tool_sets()[0])
        if spec.mode == "workspace-write":
            sources = [*_workspace_sources_transport(spec, child_env), *sources]
    argv += ["--disable", "apps", *sources]
    if spec.mode in {"read-only", "workspace-write"}:
        # Read-only reviews use the supervisor's worktree/Git mounts; an inner sandbox cannot
        # start under --disable-userns. Write workers run directly, as the dispatching seat.
        argv += ["--dangerously-bypass-approvals-and-sandbox"]
    else:
        raise ValueError(f"codex: unsupported mode {spec.mode!r}")
    return Invocation(argv, prompt, child_env, spec.final_file)


def _fresh_failed_thread(stdout: str) -> UUID | None:
    """The one fresh thread of this exec stream when its one turn failed, else None."""
    stream = parse_exec_stream(stdout)
    outcome = codex_outcome(stream, resumed_session_id=None)
    if outcome.state != "failed" or outcome.thread_id is None or stream.turns_started != 1:
        return None
    thread = UUID(outcome.thread_id)
    return thread if thread.version == 7 else None


def terminal_rollout_policy_code(stdout: str, codex_home: Path) -> str | None:
    """Read the typed policy refusal for the one fresh turn bound to this exec stream."""
    thread = _fresh_failed_thread(stdout)
    return None if thread is None else _thread_policy_code(codex_home, thread)


def task_home_policy(codex_home: Path) -> dict[str, str] | None:
    """The typed policy refusal of the only rollout in a task-local CODEX_HOME, with its thread.

    The read-only boundary's launcher calls this once its sandbox has stopped and before it removes the home.
    No stdout binds the thread there, so the supervisor binds it later (``recorded_policy_code``).
    """
    try:
        # Two are already too many: a run that planted more files gets no recorded code.
        rollouts = _rollout_files(codex_home, (), 3, ".jsonl", 2)
        if len(rollouts) != 1:
            return None
        thread = UUID(rollouts[0][-1].removesuffix(".jsonl")[-36:])
    except (OSError, ValueError):
        return None
    if thread.version != 7:
        return None
    code = _thread_policy_code(codex_home, thread)
    return None if code is None else {"thread_id": str(thread), "code": code}


def recorded_policy_code(stdout: str, recorded: object) -> str | None:
    """The boundary-recorded policy refusal when it names this exec stream's one fresh failed thread."""
    thread = _fresh_failed_thread(stdout)
    if thread is None or not isinstance(recorded, dict) or set(recorded) != {"thread_id", "code"}:
        return None
    code = recorded["code"]
    if recorded["thread_id"] != str(thread) or not isinstance(code, str) or code not in _POLICY_REFUSALS:
        return None
    return code


def _thread_policy_code(codex_home: Path, thread: UUID) -> str | None:
    # Codex names the rollout by local creation date and the fresh thread ID.
    # The high 48 bits of UUIDv7 give UTC milliseconds (RFC 9562 §5.7).
    try:
        created = datetime.fromtimestamp((thread.int >> 80) / 1000, UTC).date()
        rollouts: list[tuple[str, ...]] = []
        for day_offset in (-1, 0, 1):
            day = created + timedelta(days=day_offset)
            with contextlib.suppress(FileNotFoundError):
                rollouts += _rollout_files(codex_home, (f"{day:%Y}", f"{day:%m}", f"{day:%d}"), 0,
                                           f"-{thread}.jsonl", 2)
        if len(rollouts) != 1:
            return None
        body = safe_read_attempt_file(codex_home.joinpath(*rollouts[0]), trusted_root=codex_home)
        return _rollout_policy_code(body, str(thread))
    except (AttemptReadError, OSError, OverflowError, ValueError, RecursionError):
        return None


_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _rollout_files(codex_home: Path, parts: tuple[str, ...], levels: int, suffix: str, limit: int) -> list[tuple[str, ...]]:
    """Up to ``limit`` paths, relative to ``codex_home``, of regular ``rollout-*<suffix>`` files exactly ``levels``
    real directories below ``sessions/<parts>``.

    A sandboxed run can write its own home, so every directory is opened without following a link, as the safe
    reader opens its components: a planted link is never walked, and the walk costs only what the run created.
    """
    found: list[tuple[str, ...]] = []

    def walk(fd: int, prefix: tuple[str, ...], depth: int) -> None:
        with os.scandir(fd) as scan:
            names = [entry.name for entry in scan
                     if (entry.is_dir(follow_symlinks=False) if depth else entry.is_file(follow_symlinks=False))]
        for name in names:
            if len(found) >= limit:
                return
            if not depth:
                if name.startswith("rollout-") and name.endswith(suffix):
                    found.append((*prefix, name))
                continue
            child = os.open(name, _DIRECTORY, dir_fd=fd)
            try:
                walk(child, (*prefix, name), depth - 1)
            finally:
                os.close(child)

    fd = os.open(codex_home, _DIRECTORY)
    try:
        for part in ("sessions", *parts):
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        walk(fd, ("sessions", *parts), levels)
    finally:
        os.close(fd)
    return found


def _rollout_policy_code(body: bytes, thread_id: str) -> str | None:
    # Require the one complete turn of the fresh thread. A later resume can append
    # to this file even though its output is absent from this invocation's stdout.
    if not body.endswith(b"\n"):
        return None
    turn_id: str | None = None
    code: object = None
    terminal_seen = False
    for index, line in enumerate(io.BytesIO(body)):
        if terminal_seen:
            return None
        event = json_depth.loads(line, max_depth=512)
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict):
            return None
        if index == 0:
            if event.get("type") != "session_meta" or payload.get("id") != thread_id:
                return None
        elif event.get("type") == "event_msg":
            kind = payload.get("type")
            if kind in ("task_started", "turn_started"):
                if turn_id is not None or not isinstance(payload.get("turn_id"), str):
                    return None
                turn_id = payload["turn_id"]
            elif kind in ("task_complete", "turn_complete"):
                if turn_id is None or payload.get("turn_id") != turn_id:
                    return None
                terminal_seen = True
                error = payload.get("error")
                code = error.get("codex_error_info") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code in _POLICY_REFUSALS else None


def _policy_refusal_code(message: str) -> str | None:
    """Return the closed policy code when ``message`` is a Codex terminal policy refusal, else None."""
    if classify_provider_message(message) != SUBJECT_POLICY_REFUSAL_CAUSE:
        return None
    text = message.lstrip()
    for code, pattern in _POLICY_MESSAGE_CODES:
        if pattern.match(text):
            return code
    return ""


def policy_refusal_error(code: str) -> str:
    """Format the closed task-record error string for a Codex policy refusal without raw text."""
    return f"codex: {SUBJECT_POLICY_REFUSAL_CAUSE} ({code})" if code else f"codex: {SUBJECT_POLICY_REFUSAL_CAUSE}"


def parse(
    stdout: str, stderr: str, returncode: int, final_text: str | None, output_schema: dict | None = None,
) -> ParsedResult:
    usage, error, completed = None, None, False
    terminal_seen, capacity, policy_code, stream_clean = False, None, None, True
    sources_calls: set[str] = set()
    final: list[str] = []  # agent messages after the last tool call, in stream order
    for line in jsonl_lines(stdout):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=512)
        except ValueError:
            error = error or "codex: invalid JSON stream"
            stream_clean = False
            continue
        if not isinstance(event, dict):
            error = error or "codex: invalid event"
            stream_clean = False
            continue
        if terminal_seen:
            error = error or "codex: event after terminal outcome"
            stream_clean = False
            continue
        kind = event.get("type", "")
        item = event.get("item")
        if kind in ("item.started", "item.completed") and isinstance(item, dict):
            # Messages after the last tool call are the reply; reasoning between them is not a tool call.
            if item.get("type") == "agent_message":
                if kind == "item.completed" and isinstance(item.get("text"), str):
                    final.append(item["text"])
            elif item.get("type") != "reasoning":
                final.clear()
        if (
            kind == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "mcp_tool_call"
            and item.get("server") == SOURCES_SERVER
            and item.get("status") == "completed"
            and item.get("error") is None
            and isinstance(item.get("id"), str)
        ):
            sources_calls.add(item["id"])
        if kind == "turn.completed":
            terminal_seen = True
            completed = True
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            continue
        elif kind == "turn.failed":
            terminal_seen = True
            error = error or "codex: terminal error"
            # Only the terminal event's own message classifies the run, never agent text or notices.
            failure = event.get("error")
            message = failure.get("message") if isinstance(failure, dict) else None
            if isinstance(message, str):
                classified = classify_provider_message(message)
                if classified in _OUT_OF_CAPACITY:
                    capacity = message
                elif classified == SUBJECT_POLICY_REFUSAL_CAUSE:
                    policy_code = _policy_refusal_code(message)
        elif isinstance(kind, str) and kind.startswith("turn.") and kind != "turn.started":
            terminal_seen = True
            error = error or "codex: unknown terminal outcome"
        payload = event.get("payload", event)
        if isinstance(payload, dict) and payload.get("type") == "token_count":
            info = payload.get("info")
            tokens = info.get("total_token_usage") if isinstance(info, dict) else None
            if isinstance(tokens, dict):
                usage = tokens
    text = final_text if isinstance(final_text, str) and final_text.strip() else None
    replies = [message.strip() for message in final if message.strip()]
    if output_schema is None and text is not None and len(replies) > 1 and final[-1] == text:
        # The last-message file holds only the last message; the reply is every message after the last tool
        # call, each its own paragraph as in Cursor's (#2015). A schema-bound reply stays the bound message.
        text = "\n\n".join(replies)
    sanitized = stderr.strip()
    exec_reasons = tuple(sorted({reason for line in jsonl_lines(sanitized) if (reason := exec_rejection_reason(line))}))
    failures = mcp_failure_counts(mcp_failures(sanitized))
    result = (
        partial(CodexParsedResult, exec_rejection_reasons=exec_reasons, mcp_failures=failures)
        if exec_reasons else partial(ParsedResult, mcp_failures=failures)
    )
    if capacity is not None and stream_clean:
        return result(text, usage, f"codex: {capacity}", rate_limited=True)
    if policy_code is not None and stream_clean:
        return result(
            None,
            usage,
            policy_refusal_error(policy_code),
            rate_limited=False,
            sources_mcp_call_count=len(sources_calls),
            safety_refusal=SafetyFilterRefusal(
                cause=SUBJECT_POLICY_REFUSAL_CAUSE,
                provider="openai",  # not-a-parameter: closed provider family label
            ),
        )
    if returncode:
        error = f"codex: exited with status {returncode}"
        from lu_machinery.orchestration.dispatch_admission import redact_paths
        from lu_machinery.secret_redactor import redact_text

        if exec_reasons:
            excerpt = " ".join(f"[stderr_cause={reason}]" for reason in exec_reasons)
        elif any(unicodedata.category(char) in {"Cc", "Cf"} for char in sanitized):
            excerpt = "[stderr excerpt withheld: control or format characters]"
            causes = [
                cause for cause, pattern in _STDERR_CAUSE_PATTERNS.items()
                if re.search(rf"{_STDERR_CAUSE_START}(?:{pattern})(?!\w)", sanitized, re.IGNORECASE)
            ]
            cause = causes[0] if len(causes) == 1 else "unknown"
            excerpt += f" [stderr_cause={cause}]"
        else:
            excerpt = " ".join(redact_paths(redact_text(sanitized) or "").split())
        if excerpt:
            error = f"{error}: {excerpt[:_STDERR_EXCERPT]}"
    return result(
        text, usage, error or (None if completed and text else "codex: missing completion or final text"),
        sources_mcp_call_count=len(sources_calls),
    )
