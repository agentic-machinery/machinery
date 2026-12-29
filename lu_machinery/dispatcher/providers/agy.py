"""AGY headless user-event envelope and terminal result extraction."""

import json
import logging
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from lu_machinery.agent_runtime.attempt_safe_read import AttemptReadError, safe_read_attempt_file
from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.common import json_depth, test_slots
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.dispatcher import agy_sandbox
from lu_machinery.dispatcher.providers import (
    has_ambient_sources_config,
    read_only_refusal,
    workspace_sources_refusal,
)
from lu_machinery.dispatcher.providers.stream_json import SOURCES_SERVER, one_model
from lu_machinery.dispatcher.providers.stream_json import model_observer as _observe
from lu_machinery.dispatcher.types import Invocation, ParsedResult, SafetyFilterRefusal, StartRefusal, TaskSpec
from lu_machinery.dispatcher.watchdog import deadlines
from lu_machinery.orchestration.task_record_causes import OUTPUT_CONTENT_FILTER_CAUSE

_LOG = logging.getLogger(__name__)

MODEL_SOURCE = "agy-stream-json"

_AGY_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_BACKGROUND_TERMINATED_RE = re.compile(r"terminating (?P<count>\d+) background task\(s\)")
_PRINT_TIMEOUT_PARTIAL_RE = re.compile(r"print timeout after (?P<duration>\S+) with turn in progress")
_GO_DURATION_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|µs|μs|ms|s|m|h))+")
_GO_DURATION_PART_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|μs|ms|s|m|h)")
_GO_DURATION_UNITS_S = {
    "h": 3600.0,  # not-a-parameter: Go time.Duration hour conversion
    "m": 60.0,  # not-a-parameter: Go time.Duration minute conversion
    "s": 1.0,  # not-a-parameter: Go time.Duration second conversion
    "ms": 1e-3,  # not-a-parameter: Go time.Duration millisecond conversion
    "us": 1e-6,  # not-a-parameter: Go time.Duration microsecond conversion
    "µs": 1e-6,  # not-a-parameter: Go time.Duration microsecond conversion
    "μs": 1e-6,  # not-a-parameter: Go time.Duration microsecond conversion
    "ns": 1e-9,  # not-a-parameter: Go time.Duration nanosecond conversion
}
# The model RPC is logged before it returns any conversation stream events.
_MODEL_REQUEST_RE = re.compile(rb"\bstreamGenerateContent\b")
# The provider log records the RPC in a glog record from its HTTP helper.
_MODEL_REQUEST_LOG_RE = re.compile(
    rb"(?m)^I[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}[ \t]+[0-9]+"
    rb"[ \t]+http_helpers\.go:[0-9]+\] URL: https://[^/\s]+/v1internal:streamGenerateContent\?alt=sse[ \t]+Trace: "
)
# One structured diagnostic line the CLI writes beside the terminal result.
# Status and code are the provider's own classification, the same role as
# Claude's api_error_status and Codex's terminal failure message.
_AGY_ERROR_PREFIX = "AGY_ERROR:"
_CAPACITY_STATUSES = frozenset({"RESOURCE_EXHAUSTED", "UNAVAILABLE"})
_CAPACITY_CODES = frozenset({429, 529})
# Provider output is never copied into the record (#12408): provider text can hold any value, and no
# redactor recognizes every secret form. Each field the record takes from AGY's output is a member of a
# closed set below or a validated typed value; retained_stream in the record points to the private logs.
UNRECOGNIZED = "unrecognized"
# Every terminal status seen in retained AGY streams; any other value records as unrecognized.
_TERMINAL_STATUSES = frozenset({"SUCCESS", "ERROR"})
# AGY's terminal error when --model names a model this account is not offered (live probe 2026-11-01).
_MODEL_SELECTION_REFUSAL = "invalid model selection"
# A known error-text prefix and the fixed class name the record carries for it; anything else is unclassified.
_ERROR_CLASSES = (("API error", "transport"), (_MODEL_SELECTION_REFUSAL, "model_selection"))
# The usage keys every retained AGY terminal result carries; only non-negative integers are kept.
_USAGE_KEYS = frozenset({"input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"})
_USAGE_MAX = 2**63 - 1
_BARE_UNSUCCESSFUL = "agy: terminal result unsuccessful"
_SCHEMA_REFUSAL = (
    "agy_output_schema_unsupported: AGY rejected the --json-schema argument; its text is in the task's retained stream"
)
_MODEL_UNAVAILABLE = "agy_model_unavailable: AGY does not offer the requested model to this account"
# AGY's terminal error when Gemini's generated output hits the copyright/recitation filter.
# Named apart from subject policy refusals so it never excludes Google as a reviewer.
_OUTPUT_COPYRIGHT_FILTER_PREFIX = (
    "agent executor error: generating and executing: "
    "A response attempt was blocked by content safety filters: "
    "The generated content was filtered because it may contain material that resembles existing copyrighted works."
)
_OUTPUT_COPYRIGHT_FILTER_ERROR = f"agy: {OUTPUT_CONTENT_FILTER_CAUSE} (copyright)"


@dataclass(frozen=True)
class AgyParsedResult(ParsedResult):
    # Settlement may accept this error only after validating the read-only result.
    terminal_warning: str | None = None
    schema_rejection: str | None = None


def _stderr_diagnostic(stderr: str) -> dict | None:
    """Read exactly one structured AGY_ERROR for the terminal failure.

    Ignore stderr prose. Keep the payload private and report only fixed classifications.
    """
    payloads = []
    # Newline only. str.splitlines() also breaks on U+2028/U+2029/U+0085, which
    # can sit inside the JSON this diagnostic parses (scripts JSONL guard).
    for line in stderr.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        if not line.startswith(_AGY_ERROR_PREFIX):
            continue
        try:
            payload = json_depth.loads(line[len(_AGY_ERROR_PREFIX) :].strip(), max_depth=512)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        payloads.append(payload)
    return payloads[0] if len(payloads) == 1 else None


def _stderr_capacity(diagnostic: dict) -> str | None:
    status, code = diagnostic.get("status"), diagnostic.get("error_code")
    # bool is an int. A true/false code is malformed even when the status name
    # is a capacity status, so it must not classify.
    if isinstance(code, bool):
        return None
    named = [status] if isinstance(status, str) and status in _CAPACITY_STATUSES else []
    if type(code) is int and code in _CAPACITY_CODES:
        named.append(str(code))
    return ", ".join(named) or None


def _usage(value: object) -> dict | None:
    """The known usage counters that are non-negative integers; every other key and value is dropped."""
    if not isinstance(value, dict):
        return None
    kept = {
        key: count for key, count in value.items()
        if key in _USAGE_KEYS and type(count) is int and 0 <= count <= _USAGE_MAX
    }
    return kept or None


def _agy_model_ids() -> frozenset[str]:
    """Every catalog identifier of a model that has an AGY wire id."""
    from lu_machinery.review.model_catalog import load_model_catalog

    ids = set()
    for model_id, spec in load_model_catalog()["models"].items():
        wire = spec.get("routing_wire_ids", {}).get("agy")
        if not isinstance(wire, str) or not wire:
            continue
        ids.update((model_id, wire, *spec.get("aliases", []), *spec.get("runtime_model_ids", [])))
    return frozenset(name for name in ids if isinstance(name, str) and name)


def transport_model(model: str) -> str:
    """The catalog's AGY wire id for a catalog model; any other request is unchanged.

    ``claude-opus-5-5`` is the catalog id and ``claude-opus-5-5-high`` is the id
    ``agy --model`` lists. They are not the same model. A request that is already the
    wire id stays that id.
    """
    from lu_machinery.review.model_catalog import load_model_catalog

    text = model.strip()
    if not text:
        return model
    models = load_model_catalog()["models"]
    wires = {
        spec.get("routing_wire_ids", {}).get("agy")
        for spec in models.values()
        if isinstance(spec.get("routing_wire_ids", {}).get("agy"), str)
    }
    if text in wires:
        return text
    folded = text.casefold()
    for model_id, spec in models.items():
        names = (model_id, *spec.get("aliases", []))
        if any(isinstance(name, str) and name.casefold() == folded for name in names):
            wire = spec.get("routing_wire_ids", {}).get("agy")
            return wire if isinstance(wire, str) and wire else model
    return model


def _init_models(event: object) -> tuple[str, ...]:
    """Models an ``init`` event reports. No other event attests one.

    A reported string that is not a catalog AGY model id attests ``unrecognized``, never itself.
    """
    if not isinstance(event, dict) or event.get("event") != "init":
        return ()
    reported = []
    nested = event.get("init")
    for metadata in (nested, event):
        if not isinstance(metadata, dict):
            continue
        model = metadata.get("model")
        if isinstance(model, str) and model.strip():
            reported.append(model if model in _agy_model_ids() else UNRECOGNIZED)
    return tuple(reported)


def model_observer(stdout_path):
    """Attest the running task's model from complete init events, under ``parse``'s exactly-one rule."""
    return _observe(stdout_path, _init_models)


def identity_failure(requested: str, attested: str | None) -> str | None:
    """A typed failure naming both models, or None when the attested family is the requested one.

    No attested model, an unknown family, or a different family is never success under the
    requested name. The same known family, Claude or Gemini, is success and the record keeps
    both ids.
    """
    from lu_machinery.dispatcher.checks import _model_families

    families = _model_families()
    requested_family = families.get(requested)
    attested_family = families.get(attested) if isinstance(attested, str) else None
    if isinstance(attested, str) and requested_family and attested_family == requested_family:
        return None
    shown = attested if isinstance(attested, str) else "none"
    return (
        "agy_model_identity_unverified: "
        f"requested {requested} ({requested_family or 'unknown'}), "
        f"attested {shown} ({attested_family or 'unknown'})"
    )


def terminal_result_observer(stdout_path):
    """Observe complete terminal envelopes incrementally, without granting success."""
    offset, pending = 0, b""

    def observed():
        nonlocal offset, pending
        with stdout_path.open("rb") as stream:
            stream.seek(offset)
            chunk = stream.read()
            offset = stream.tell()
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()
        for line in lines:
            try:
                event = json_depth.loads(line, max_depth=512)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
                return True
        return False

    return observed


def invocation_log_path(argv: list[str]) -> Path | None:
    """Return the diagnostic log named by the AGY launch."""
    if "--log-file" not in argv:
        return None
    return Path(argv[argv.index("--log-file") + 1])


def model_request_observer(argv: list[str], *, structured: bool = False) -> Callable[[], bool] | None:
    """Observe complete model-request lines appended to this AGY invocation's log."""
    path = invocation_log_path(argv)
    if path is None:
        return None
    try:
        offset = path.stat().st_size
    except OSError:
        offset = 0
    last_size = offset
    pattern = _MODEL_REQUEST_LOG_RE if structured else _MODEL_REQUEST_RE

    def observed() -> bool:
        nonlocal offset, last_size
        try:
            size = path.stat().st_size
            if size == last_size:
                return False
            if size < last_size:
                offset = 0
            chunk = safe_read_attempt_file(path, offset=offset)
        except (OSError, AttemptReadError):
            return False
        last_size = size
        complete, newline, _ = chunk.rpartition(b"\n")
        offset += len(complete) + len(newline)
        return pattern.search(complete) is not None

    return observed


# AGY moves any command still running after its ``WaitMsBeforeAsync`` (at most 10 s) to a background task, and
# a headless run waits for background tasks only until its ``--print-timeout`` deadline, counted from launch.
# There agy 1.4.11 exits 0 with the interim reply as a SUCCESS result, no ``finished_reason`` and nothing on
# stderr, so a worker waiting on a task it dispatched ended mid-chain (#12156). The deadline is therefore the
# task's own hard timeout plus this margin: the supervisor's deadline, which settles a cut run as ``timeout``,
# always comes first, and a task with no hard timeout leaves AGY unbounded too.
PRINT_TIMEOUT_MARGIN_S = 60
# A model that answers "I will wait" ends the print-mode turn. Resume that same
# conversation a bounded number of times; the adapter's ``--conversation`` flag
# is how AGY continues a session. Past this, the run is abandoned.
CONTINUATION_LIMIT = 3
_COMMAND_OPEN = frozenset({"ACTIVE", "RUNNING"})
_COMMAND_CLOSED = frozenset({"DONE", "ERROR", "FAILED", "CANCELLED", "CANCELED"})
_CONTINUE_TEXT = (
    "Continue the same task from where the previous turn closed. "
    "A command or child task you started was still running, or has since finished. "
    "Read its result and finish the task. "
    "Do not end the turn while a command or child task you started is still running."
)


def _print_timeout(spec: TaskSpec) -> str:
    hard_timeout = deadlines(spec.options)[0]
    return f"{math.ceil(hard_timeout) + PRINT_TIMEOUT_MARGIN_S}s" if hard_timeout > 0 else "0s"


def schema_argument(options: dict) -> str | None:
    """Check the digest-bound schema before putting its JSON in one argv entry."""
    from lu_machinery.dispatcher.output_schema import load

    schema = load(options)
    if schema is None:
        return None
    try:
        argument = json.dumps(schema, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise ValueError("agy_output_schema_unsupported: schema must contain finite JSON values") from exc
    # Linux permits at most 128 KiB including the NUL in one argument. Refuse before spawn.
    if len(argument.encode("utf-8")) >= 128 * 1024:
        raise ValueError("agy_output_schema_unsupported: schema exceeds the inline argument limit")
    return argument


def _workspace_sources_settings(*, require_server: bool) -> str | None:
    """Session-only ``--settings`` JSON denying persisting Sources MCP tools without touching user settings."""
    from lu_machinery.common.repo_root import ProductRootError

    try:
        _, writers = sources_tool_sets()
    except (FileNotFoundError, ProductRootError):
        if require_server:
            raise
        return None
    return json.dumps(
        {"permissions": {"deny": [f"mcp({SOURCES_SERVER}/{name})" for name in writers]}},
        separators=(",", ":"),
    )


def build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    argv = ["agy", "--mode", "auto", "--input-format", "stream-json", "--output-format", "stream-json"]
    argv += ["--model", transport_model(spec.model)]
    if spec.mode == "read-only" and spec.effort is not None:
        argv += ["--effort", spec.effort]
    argv += ["--dangerously-skip-permissions", "--print-timeout", _print_timeout(spec)]
    if (argument := schema_argument(spec.options)) is not None:
        argv += ["--json-schema", argument]
    if spec.mode == "workspace-write":
        if refusal := workspace_sources_refusal(spec, env):
            raise ValueError(refusal)
        ambient = has_ambient_sources_config("agy", worktree=spec.worktree, env=env)
        if not ambient:
            _LOG.warning(
                "agy_sources_mcp_unavailable: agy CLI has no per-invocation MCP server flag or env var and "
                "~/.gemini/config/mcp_config.json defines no active %r server",
                SOURCES_SERVER,
            )
        if (settings := _workspace_sources_settings(require_server=ambient)) is not None:
            argv += ["--settings", settings]
        # AGY runs its commands in its first workspace folder, so the worktree comes before any read root (#423);
        # without it the commands ran in the first read root (the shared skills directory of the code checkout).
        argv += ["--add-dir", str(spec.worktree), "--log-file", str(spec.final_file.with_suffix(".log"))]
        if getattr(spec, "agy_account", None) not in (None, "a"):
            # A bound account's AGY state is projected over the user's own in a mount namespace around agy, so
            # no caller can launch a write on that account with the user's own login (agy_accounts.py).
            argv = agy_sandbox.account_write_launcher(spec, argv)
            # child_env omits host slot settings. Only the launcher selects the pool. Never
            # forward a parent's holder/session or let the sandbox choose a different budget.
            slot_keys = (test_slots.SCRATCH_ROOT_ENV, test_slots.DIR_ENV, test_slots.COUNT_ENV, test_slots.WAIT_ENV)
            env = {**env, **{key: os.environ[key] for key in slot_keys if key in os.environ}}
    elif spec.mode == "read-only":
        # AGY has no write lock of its own: read-only runs only inside the dispatcher's bubblewrap
        # boundary, which is the argv returned here, so no caller can launch it unwrapped (C-3027).
        if refusal := read_only_refusal("agy"):
            raise ValueError(refusal)
        argv += ["--add-dir", str(spec.worktree), "--log-file", str(agy_sandbox.log_file(spec.task_id))]
        if spec.options.get("inputs"):
            argv += ["--add-dir", agy_sandbox.INPUT_MOUNT]
        argv = agy_sandbox.launcher(spec, argv)
    else:
        raise ValueError(f"agy: unsupported mode {spec.mode!r}")
    message = {"role": "user", "content": [{"type": "text", "text": spec.prompt_file.read_bytes().decode("utf-8")}]}
    stdin = (json.dumps({"event": "user", "message": message}) + "\n").encode("utf-8")
    return Invocation(argv, stdin, env, None)


def _open_commands(event: dict, open_steps: set[int]) -> None:
    """Track ``run_command`` steps the way the stream reports them.

    AGY moves a command still running after ``WaitMsBeforeAsync`` to a background
    task and can then emit SUCCESS while that step is still ACTIVE. A later
    terminal state for the same ``step_index`` closes it.
    """
    step = event.get("step_update")
    if event.get("event") != "step_update" or not isinstance(step, dict):
        return
    index = step.get("step_index")
    if isinstance(index, bool) or not isinstance(index, int):
        return
    state = step.get("state")
    if step.get("tool_name") == "run_command" and state in _COMMAND_OPEN:
        open_steps.add(index)
    elif state in _COMMAND_CLOSED:
        open_steps.discard(index)


def _completed_sources_call(event: dict) -> tuple[object, int] | None:
    """The (conversation, step) of a finished Sources MCP call, else None.

    AGY reports an MCP call as ``step_update`` events for one ``step_index``: ACTIVE, then
    DONE or ERROR. Only DONE with no ``error`` object counts, the same rule as the Claude and
    Codex providers (``SOURCES_SERVER``). Retained streams show DONE with no ``output`` key for
    a call that returned nothing, which still completed.
    """
    step = event.get("step_update")
    if event.get("event") != "step_update" or not isinstance(step, dict):
        return None
    info, index = step.get("tool_info"), step.get("step_index")
    if (
        step.get("tool_name") != "call_mcp_tool"
        or step.get("state") != "DONE"
        or not isinstance(info, dict)
        or info.get("error") is not None
        or step.get("error") is not None
        or isinstance(index, bool)
        or not isinstance(index, int)
    ):
        return None
    parameters = info.get("parameters")
    if not isinstance(parameters, dict) or parameters.get("ServerName") != SOURCES_SERVER:
        return None
    return step.get("conversation_id"), index


def conversation_id(log_file: Path) -> str | None:
    """The conversation the AGY log bound, using the adapter's own reader."""
    from lu_machinery.agent_runtime.adapters.agy import _conversation_id_from_log

    try:
        return _conversation_id_from_log(log_file)
    except AttemptReadError:
        return None


def stream_conversation_id(stdout: str) -> str | None:
    """Extract the conversation UUID from an AGY stream-json transcript, if present."""
    for line in jsonl_lines(stdout):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("event")
        candidates = []
        if kind == "init":
            candidates.append(event.get("conversation_id"))
            if isinstance(event.get("init"), dict):
                candidates.append(event["init"].get("conversation_id"))
        elif kind == "result" and isinstance(event.get("result"), dict):
            candidates.append(event["result"].get("conversation_id"))
        for value in candidates:
            if isinstance(value, str) and _AGY_UUID_RE.fullmatch(value):
                return value
    return None


def continuation(invocation: Invocation, conversation: str) -> Invocation:
    """The same launch, continued on the conversation the adapter already resumes."""
    argv = list(invocation.argv)
    if not any(argument.startswith("--conversation=") for argument in argv):
        argv.append(f"--conversation={conversation}")
    message = json_depth.loads(invocation.stdin or b"{}", max_depth=512)
    message["message"]["content"][0]["text"] = _CONTINUE_TEXT
    stdin = (json.dumps(message) + "\n").encode("utf-8")
    return replace(invocation, argv=argv, stdin=stdin)


def _schema_refused(stderr: str) -> bool:
    """True when the native CLI rejected the schema before it initialized a model turn."""
    return any(line.startswith("Error: invalid --json-schema:") for line in stderr.split("\n"))


def _print_timeout_seconds(match: re.Match[str] | None) -> int | None:
    """Parse AGY's Go duration token into bounded integer seconds, or None if malformed."""
    if match is None:
        return None
    token = match.group("duration")
    if len(token) > 64 or _GO_DURATION_RE.fullmatch(token) is None:
        return None
    total = sum(
        float(amount) * _GO_DURATION_UNITS_S[unit]
        for amount, unit in _GO_DURATION_PART_RE.findall(token)
    )
    if not math.isfinite(total) or total <= 0 or total > _USAGE_MAX:
        return None
    seconds = round(total)
    return seconds if seconds > 0 else None


def _unsuccessful(result: dict) -> str:
    """The failure with AGY's terminal status and error class, so a transport fault is told from a model one.

    Only fixed vocabulary reaches the record: a status outside ``_TERMINAL_STATUSES`` becomes
    ``unrecognized``, and an error with no known prefix becomes ``unclassified``.
    """
    status, detail = result.get("status"), result.get("error")
    message = _BARE_UNSUCCESSFUL
    if isinstance(status, str) and status:
        message += f" ({status if status in _TERMINAL_STATUSES else UNRECOGNIZED})"
    if isinstance(detail, str) and detail.strip():
        kind = next((name for prefix, name in _ERROR_CLASSES if detail.startswith(prefix)), "unclassified")
        message += f": {kind} error; its text is in the task's retained stream"
    return message


def parse(
    stdout: str, stderr: str, returncode: int, final_text: str | None, *, output_schema: dict | None = None,
    observe_model_request: Callable[[], bool] | None = None,
) -> ParsedResult:
    if returncode and not stdout.strip() and _schema_refused(stderr):
        return ParsedResult(None, None, _SCHEMA_REFUSAL, start_refusal=StartRefusal.SETUP)
    result, error, models = {}, None, set()
    started = False  # any event besides the terminal result: AGY began the run, whatever it attested
    terminal_failed = False  # error is the terminal result's own failure
    terminal_seen, stream_clean = False, True
    open_steps: set[int] = set()
    open_at_result: set[int] | None = None
    sources_calls: set[tuple[object, int]] = set()
    last_step_type: object = None
    for line in jsonl_lines(stdout):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
        except ValueError:
            error = error or "agy: invalid JSON stream"
            stream_clean = False
            continue
        if not isinstance(event, dict):
            error = error or "agy: invalid event"
            stream_clean = False
            continue
        if terminal_seen:
            # Anything after the terminal result makes the diagnostic classification untrustworthy.
            stream_clean = False
        models.update(_init_models(event))
        if event.get("event") != "result":
            started = True
        if not terminal_seen:
            _open_commands(event, open_steps)
            if event.get("event") == "step_update":
                step = event.get("step_update")
                last_step_type = step.get("step_type") if isinstance(step, dict) else None
        if (call := _completed_sources_call(event)) is not None:
            sources_calls.add(call)
        if event.get("event") == "result":
            if open_at_result is None:
                open_at_result = set(open_steps)
            if terminal_seen:
                error = error or "agy: duplicate terminal result"
                continue
            terminal_seen = True
            terminal = event.get("result")
            if not isinstance(terminal, dict):
                error = error or "agy: invalid terminal result"
                stream_clean = False
                continue
            result = terminal
            if (result.get("status") != "SUCCESS" or result.get("error")) and error is None:
                error, terminal_failed = _unsuccessful(result), True
        elif event.get("event") == "error":
            error = error or "agy: terminal error"
            stream_clean = False
    text = result.get("response")
    text = text if isinstance(text, str) and text.strip() else None
    usage = _usage(result.get("usage"))
    print_timeout_match = _PRINT_TIMEOUT_PARTIAL_RE.search(stderr)
    incomplete = bool(
        (open_at_result if open_at_result is not None else open_steps)
        or print_timeout_match
        or any(int(match["count"]) > 0 for match in _BACKGROUND_TERMINATED_RE.finditer(stderr))
    )
    if incomplete and error is None:
        seconds = _print_timeout_seconds(print_timeout_match)
        error = (
            f"agy: ended by its time limit after {seconds} seconds"
            if seconds is not None
            else "agy: incomplete run"
        )
    terminal_error = result.get("error")
    terminal_error = terminal_error if isinstance(terminal_error, str) and terminal_error.strip() else None
    if (
        stream_clean
        and terminal_seen
        and not incomplete
        and result.get("status") != "SUCCESS"
        and terminal_failed
        and terminal_error is not None
        and (diagnostic := _stderr_diagnostic(stderr)) is not None
    ):
        code = diagnostic.get("error_code")
        if (
            result.get("status") == "ERROR"
            and diagnostic.get("status") == "NOT_FOUND"
            and diagnostic.get("code_kind") == "http"
            and type(code) is int and code == 404
            and last_step_type == "error_message"
            and terminal_error.startswith("NOT_FOUND (code 404):")
        ):
            operation = (
                "model generation (streamGenerateContent)"
                if observe_model_request is not None and observe_model_request()
                else "operation unknown"
            )
            error = f"agy: NOT_FOUND (HTTP 404), last step error_message, {operation}"
        elif capacity := _stderr_capacity(diagnostic):
            # The provider's message and reset hint stay in the retained stream.
            return ParsedResult(
                None,
                usage,
                f"agy: quota or capacity limit ({capacity}); its text and reset hint are in the task's retained stream",
                one_model(models),
                rate_limited=True,
            )
    if (
        stream_clean
        and terminal_seen
        and not started
        and not incomplete
        and terminal_failed
        and not any((usage or {}).values())
        and text is None
        and type(result.get("num_turns")) is int and result["num_turns"] == 0
        and terminal_error is not None
        and terminal_error.startswith(_MODEL_SELECTION_REFUSAL)
    ):
        # AGY refused the --model before any init or turn: the model is not offered to this
        # account (an unlisted id, or one withheld in its region). A typed refusal, not a run failure.
        return ParsedResult(None, None, _MODEL_UNAVAILABLE, start_refusal=StartRefusal.MODEL_UNAVAILABLE)
    if (
        stream_clean
        and terminal_seen
        and not incomplete
        and result.get("status") == "ERROR"
        and terminal_failed
        and terminal_error is not None
        and terminal_error.startswith(_OUTPUT_COPYRIGHT_FILTER_PREFIX)
    ):
        attested = one_model(models)
        refusal = SafetyFilterRefusal(
            cause=OUTPUT_CONTENT_FILTER_CAUSE,
            provider="google",  # not-a-parameter: closed provider family label
        )
        if output_schema is not None:
            return AgyParsedResult(
                None,
                usage,
                _OUTPUT_COPYRIGHT_FILTER_ERROR,
                attested,
                sources_mcp_call_count=len(sources_calls),
                safety_refusal=refusal,
            )
        return ParsedResult(
            None,
            usage,
            _OUTPUT_COPYRIGHT_FILTER_ERROR,
            attested,
            sources_mcp_call_count=len(sources_calls),
            safety_refusal=refusal,
        )
    # The process exit is the run's only failure: the stream and its terminal result succeeded.
    exit_only = bool(returncode) and error is None
    if returncode:
        # The exit status leads; AGY's own terminal status and error class stay readable after it.
        detail = terminal_failed and error != _BARE_UNSUCCESSFUL
        error = f"agy: exited with status {returncode}" + (f"; {error.removeprefix('agy: ')}" if detail else "")
    if output_schema is not None:
        from lu_machinery.agent_runtime.adapters._output_schema import has_submitted_payload, structured_result

        # When only the exit failed, the exit error stays and the schema payload stays the reply, because a
        # workspace-write run's merged-delivery rescue checks this reply's content alone (#374).
        value = result.get("structured_output")
        terminal_ok = (exit_only or not error) and stream_clean and result.get("status") == "SUCCESS"
        if terminal_ok and not has_submitted_payload(value):
            return ParsedResult("", usage, error or "agy: missing structured output", one_model(models),
                                sources_mcp_call_count=len(sources_calls))
        structured = structured_result(
            value, output_schema, returncode=0 if exit_only else returncode, terminal_ok=terminal_ok,
        )
        return AgyParsedResult(
            structured.response, usage,
            error or (f"{structured.failure_code}: {structured.stderr_excerpt}" if not structured.ok else None),
            one_model(models),
            sources_mcp_call_count=len(sources_calls),
            incomplete=incomplete,
            schema_rejection=structured.stderr_excerpt if terminal_ok and not returncode and not structured.ok else None,
        )
    if (
        returncode == 0 and stream_clean and terminal_failed and not incomplete
        and result.get("status") == "ERROR" and terminal_error is not None
        and not terminal_error.startswith(_MODEL_SELECTION_REFUSAL)
    ):
        return AgyParsedResult(
            text, usage, error, one_model(models),
            sources_mcp_call_count=len(sources_calls), terminal_warning=error,
        )
    return ParsedResult(
        text, usage, error or (None if text else "agy: missing final text"), one_model(models),
        sources_mcp_call_count=len(sources_calls), incomplete=incomplete,
    )
