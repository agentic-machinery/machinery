"""Unified Grok Build 2.x CLI (``grok``) run headless: one single-turn prompt, streaming JSON out (#2133).

The flags, model and effort vocabulary, and the stream parser are the unified adapter's
(``agent_runtime.adapters.grok_build``); this module maps a dispatcher task onto them. The prompt is a file
(``--prompt-file``) that ``runtime_context`` writes beside the task record, so it never reaches argv. Every run
approves its own tools (``bypassPermissions`` with ``--always-approve``), so a headless run never waits on a prompt.

A read-only run is contained by the write boundary, which projects a task-local copy of the ``~/.grok`` login (a
login the run refreshed is saved back only once ``verify_login`` accepts it, one saver at a time, after the host's
previous login is kept as ``auth.json.known-good``) and records the build it starts (``cli_build``): the entry
point, its SHA-256 and version banner, and the model and effort the run requested. The CLI reports the model it ran
(``modelUsage``) but not its effort, so the effort is the requested one (``effort_source: requested``), never a
runtime report; a review of record therefore requires the native review seat's effort.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from lu_machinery.agent_runtime.adapters.grok_build import (
    _GROK_MESSAGE_STREAM_TYPES,
    _READ_ONLY_DENY_RULES,
    GROK_APP_NAME,
    UNIFIED_GROK_BANNER_RE,
    UNIFIED_GROK_ENTRY_RE,
    GrokBuildAdapter,
    _complete_json_objects,
    _grok_stream_envelope,
    _messages_stream_envelope,
    _updates_stream_envelope,
    refuse_paid_third_party_model,
    validate_grok_effort,
)
from lu_machinery.common import json_depth
from lu_machinery.dispatcher.providers import cursor
from lu_machinery.dispatcher.providers.stream_json import model_observer as _observe
from lu_machinery.dispatcher.types import Invocation, ParsedResult, TaskSpec

# The verdict recorder admits a native Grok reviewer only from this runtime-report source (record_cf_verdict).
MODEL_SOURCE = "grok-model-usage"
CLI = "grok"
EFFORT_SOURCE = "requested"
# Read-only runs deny file writes and Claude's Git and GitHub write commands (``providers.claude._READ_DENIES``),
# whose ``Bash(cmd sub *)`` form Grok accepts unchanged; deny beats ``--always-approve``. Grok's editor tool id is
# not a permission prefix, so it is removed as a tool instead.
_NO_EDIT_TOOL = "search_replace"
# Tools no headless run keeps: a question to a user who is not there, and work scheduled to outlive the single
# turn (the counterpart of Claude's background denies, ``providers.claude._BACKGROUND_DENIES``).
_HEADLESS_REMOVED = ("ask_user_question", "scheduler_create", "monitor", "workflow")
AUTH_CHECK_TIMEOUT_S = 20.0


class CliBuildError(ValueError):
    """A ``grok`` build that may not run this task; ``code`` is the typed refusal."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _requested(argv: Sequence[str], flag: str) -> str | None:
    """The value of the last ``flag`` in ``argv``, or None."""
    values = [argv[index + 1] for index, part in enumerate(argv[:-1]) if part == flag]
    return values[-1] if values else None


def cli_build(executable: str, env: Mapping[str, str], argv: Sequence[str] = ()) -> dict[str, str]:
    """Which unified Grok Build 2.x binary ``executable`` is, or a typed refusal; ``argv`` adds requested model/effort.

    The entry point is the file the executable resolves to, read once before and once after its version: a build
    that changed between the two, an entry point that is not ``agent-host``, or a banner that is not the unified
    Grok Build 2.x CLI's is refused.
    """
    try:
        entry, digest = cursor.entry_point_digest(executable)
        banner = cursor._version_banner(executable, env)
        again = cursor.entry_point_digest(executable)
    except cursor.CliBuildError as exc:
        raise CliBuildError("grok_cli_build_unknown", str(exc).partition(": ")[2]) from None
    if again != (entry, digest):
        raise CliBuildError("grok_cli_build_ambiguous", "the entry point changed while its version was read")
    match = UNIFIED_GROK_BANNER_RE.fullmatch(banner)
    if match is None:
        raise CliBuildError("grok_cli_build_unknown", "the version banner is not the unified Grok Build 2.x CLI's")
    version = match.group(1)
    entry_name = Path(entry).name
    named = UNIFIED_GROK_ENTRY_RE.fullmatch(entry_name)
    if named is None or named.group(1) not in (None, version):
        raise CliBuildError(
            "grok_cli_build_ambiguous",
            f"unified version {version} from an entry point named {entry_name!r}",
        )
    build = {
        "channel": "unified",
        "app": GROK_APP_NAME,
        "version": version,
        "banner": banner,
        "entry_point": entry,
        "sha256": digest,
    }
    if argv:
        build["requested_model"] = _requested(argv, "-m") or ""
        build["effort"] = _requested(argv, "--effort") or ""
        build["effort_source"] = EFFORT_SOURCE
    return build


def verify_login(data: bytes) -> str | None:
    """None when the login ``data`` (an ``auth.json`` the write boundary read) is accepted by Grok Build 2.x now,
    else a fixed reason, never content.

    Validates JSON structure, stages ``data`` inside a private 0700 temporary ``GROK_HOME`` (mode 0600), and runs
    ``grok status --format json`` with bounded output and timeout. Never logs or prints ``data``.
    """
    from lu_machinery.cli_health.check import _run_bounded_command

    try:
        login = json_depth.loads(data, max_depth=64)  # not-a-parameter: JSON parse safety bound
    except (ValueError, RecursionError):
        return "not_json"
    if not isinstance(login, dict) or not login:
        return "not_json"
    if shutil.which(CLI) is None:
        return "grok_cli_not_found"
    with tempfile.TemporaryDirectory(prefix="lu-grok-auth-") as tmp:
        os.chmod(tmp, 0o700)
        auth_file = Path(tmp) / "auth.json"
        fd = os.open(auth_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if os.environ.get(key)}
        env["GROK_HOME"] = tmp
        result, reason = _run_bounded_command(
            (CLI, "status", "--format", "json"),
            env=env,
            extra_env_keys=("GROK_HOME",),
            timeout=AUTH_CHECK_TIMEOUT_S,
            combine_stderr=False,
        )
    if result is None:
        return f"status_{reason}"
    if result.returncode != 0:
        return f"status_exit_{result.returncode}"
    try:
        payload = json_depth.loads(result.text, max_depth=64)  # not-a-parameter: JSON parse safety bound
    except (ValueError, RecursionError):
        return "status_not_json"
    if isinstance(payload, dict) and payload.get("isAuthenticated") is True:
        return None
    return "unauthenticated"


def _read_only_denies() -> list[str]:
    from lu_machinery.dispatcher.providers.claude import _READ_DENIES

    files = [rule for rule in _READ_ONLY_DENY_RULES if rule != "Bash"]  # Write, Edit: the shell itself stays
    return [*files, *(rule for rule in _READ_DENIES.split(",") if rule.startswith("Bash("))]


def _review_effort() -> str:
    from lu_machinery.review.model_catalog import load_model_catalog

    return str(load_model_catalog()["seats"]["xai_reviewer"]["routes"]["native"]["effort"])


def __getattr__(name: str) -> str:
    # The receipt canary imports this name when verifying a native review.
    if name == "REVIEW_EFFORT":
        return _review_effort()
    raise AttributeError(name)


def formal_review_admitted() -> bool:
    """Whether the catalog admits this route to formal review: its one switch is
    ``review_scheduler.endpoints.grok.formal_review_eligible``, which the review candidates carry."""
    from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES

    return any(candidate.route == CLI and candidate.formal_review_eligible for candidate in REVIEW_CANDIDATES.values())


def build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    from lu_machinery.config_layer.agent_defaults import grok_allowed_models
    from lu_machinery.review.model_catalog import canonical_model_id, fast_variant_refusal, grok_wire_model

    if refusal := refuse_paid_third_party_model(spec.model):
        raise ValueError(refusal)
    if refusal := fast_variant_refusal(CLI, spec.model):
        raise ValueError(refusal)
    allowed = grok_allowed_models()
    # The task names the fleet's id or the CLI's own; the CLI gets its own, which the catalog alone knows.
    wire = grok_wire_model(spec.model)
    if wire is None or canonical_model_id(wire) not in allowed:
        raise ValueError(f"grok_model_unsupported: {spec.model!r}; allowed: {', '.join(sorted(allowed))}")
    effort = validate_grok_effort(spec.effort if spec.effort is not None else GrokBuildAdapter.default_effort)
    if effort is None:
        raise ValueError("agent_defaults.yaml: missing agents.grok.default_effort")
    if cursor.formal_review(spec):
        # Refused before any model call: the verdict recorder would refuse the reply anyway.
        if not formal_review_admitted():
            raise ValueError("grok_formal_review_off: the catalog does not admit native Grok to formal review "
                             "(review_scheduler.endpoints.grok.formal_review_eligible)")
        required = _review_effort()
        if effort != required:
            # The receipt can only bind the requested effort, so a review of record runs at the one the seat names.
            raise ValueError(f"grok_review_effort_refused: a review of record runs at --effort {required}")
    # runtime_context replaces the prompt path with the launch file it writes beside the task record.
    argv = [CLI, "--prompt-file", str(spec.prompt_file), "--output-format", "streaming-messages-json",
            "--no-alt-screen", "--cwd", str(spec.worktree), "-m", wire, "--effort", effort,
            "--permission-mode", "bypassPermissions", "--always-approve", "--no-plan",
            # The CLI runs its built-in ``explore`` helper on "a faster model that the daemon picks" (its user guide,
            # 16-subagents.md). No helper, so no model but the requested one works on the task (#3980).
            "--no-subagents"]
    if spec.mode == "read-only":
        # The OS boundary is the containment; Grok's own profile stays at its built-in ``off``, whatever a
        # configuration file or GROK_SANDBOX would choose.
        argv += ["--sandbox", "off", "--no-memory"]
        argv += [argument for rule in _read_only_denies() for argument in ("--deny", rule)]
        argv += ["--disallowed-tools", ",".join((*_HEADLESS_REMOVED, _NO_EDIT_TOOL))]
    elif spec.mode == "workspace-write":
        argv += ["--disallowed-tools", ",".join(_HEADLESS_REMOVED)]
    else:
        raise ValueError(f"grok_mode_unsupported: {spec.mode!r}")
    child_env = {**env, "GROK_DISABLE_AUTOUPDATER": "1"}
    if spec.options.get("dry_run") != "True":
        # Before the provider starts: a build this provider does not know never runs. The write boundary
        # identifies the executable it starts again and records that build in its receipt.
        found = shutil.which(CLI, path=child_env.get("PATH", os.defpath))
        if found is None:
            raise CliBuildError("grok_cli_build_unknown", f"{CLI} is not on PATH")
        cli_build(found, child_env)
    return Invocation(argv, None, child_env, None)


def _reported(event: object) -> tuple[str, ...]:
    """The models a terminal ``result`` or ``end`` event names in its ``modelUsage``."""
    if isinstance(event, dict) and event.get("type") in {"result", "end"}:
        usage = event.get("modelUsage")
        if isinstance(usage, dict):
            return tuple(model for model in usage if isinstance(model, str) and model.strip())
    return ()


def model_observer(stdout_path):
    """Attest the model once the terminal event reports it, under ``parse``'s exactly-one rule."""
    return _observe(stdout_path, _reported)


# Frames that carry a tool's result back to the model: a ``user`` frame in streaming-messages-json, a tool update in
# streaming-json. Text before the last of them narrates the work; the reply is the final turn after it.
_TOOL_RESULT_FRAMES = frozenset({"user", "tool_call", "tool_call_update"})


def _final_turn(stdout: str) -> str | None:
    """The text of the turn after the stream's last tool result, or None when no tool ran.

    The adapter keeps every assistant message (``agent_runtime`` consumers read a verdict line anywhere), but a
    dispatcher reply is the final turn, as Claude's ``result`` and Cursor's final-turn messages are: a review's
    receipt must be the one findings object, and narration such as "I'll read the file first." before it is not.
    """
    objects = _complete_json_objects(stdout)
    cut = max((index for index, event in enumerate(objects) if event.get("type") in _TOOL_RESULT_FRAMES), default=-1)
    if cut < 0:
        return None
    messages = any(event.get("type") in _GROK_MESSAGE_STREAM_TYPES for event in objects)
    tail = objects[cut + 1:]
    return str((_messages_stream_envelope(tail) if messages else _updates_stream_envelope(tail)).get("text") or "")


def parse(stdout: str, stderr: str, returncode: int, final_text: str | None) -> ParsedResult:
    """The adapter's verdict on the stream: success needs the CLI's ``end_turn`` and a final-turn reply."""
    result = GrokBuildAdapter().parse_response(stdout=stdout, stderr=stderr, returncode=returncode, output_file=None)
    envelope = _grok_stream_envelope(stdout) or {}
    usage = envelope.get("modelUsage")
    model = (result.substitution or {}).get("actual_model")
    text = result.response or None
    if text is not None and (final := _final_turn(stdout)) is not None:
        text = final.strip() or None
    error = None
    fast = isinstance(usage, dict) and any("fast" in str(name).casefold() for name in usage)
    if fast:
        # Any share of the run on a fast variant fails it, whatever it replied or merged (#3980).
        error = "grok: fast_model_reported: the run used a fast variant, which the fleet never accepts"
    elif not result.ok:
        error = (f"grok: {result.failure_code}" if result.failure_code
                 else f"grok: exited with status {returncode}" if returncode else "grok: missing final text")
    elif text is None:
        error = "grok: missing final text"  # the last tool result was never answered
    return ParsedResult(
        text,
        usage if isinstance(usage, dict) else None,
        error,
        model if isinstance(model, str) and model else None,
        rate_limited=result.rate_limited,
        incomplete=fast,
    )
