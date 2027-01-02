"""GrokBuildAdapter — wraps the unified Grok Build 2.x CLI (``grok``) headless.

Registry seat id is canonical ``grok`` (historical alias ``grok-build``).
This adapter drives the unified Grok Build 2.x CLI binary (``~/.local/bin/grok``
-> ``~/.grok/bin/agent-host``) in single-turn headless mode:

    grok -p "<prompt>" --output-format streaming-messages-json [-m MODEL] [--effort LEVEL] \
         --permission-mode <mode> --cwd <dir> --no-alt-screen

A prompt that starts with ``-``, an isolated review, or a prompt whose UTF-8
size is above ``_INLINE_PROMPT_LIMIT_BYTES`` uses ``--prompt-file`` instead of
``-p`` (#10522). The file is mode 0600. ``cleanup_invocation`` removes it
after a successful build. If construction raises after the prompt file is
created, that file is removed and the original exception propagates.

Headless text is one assistant message per model response. Messages are joined
with a newline so a later ``VERDICT:`` line stays a line (#10005). Chunks
inside one message are concatenated. Token counts are parsed from the terminal
``usage`` or ``modelUsage`` report. Grok Build 2.x runs on the background
``agent-host`` service, which rejects ``--agent`` and stores sessions under
``~/.grok/agent-host/sessions/<session-id>/`` (``meta.json``, ``usage.json``,
``grok-session-model``, ``grok-session-effort``, ``session.sqlite``).

The CLI uses its Cursor sign-in stored in ``~/.grok/auth.json``; no API key is
injected. Third-party models on this app bill from the first request, so only
Grok and Composer models are permitted to start.

Mode → ``--permission-mode``:
- ``read-only``       → ``auto`` + unconditional ``Bash``, ``Write`` and ``Edit``
  denies plus ``--disallowed-tools search_replace``.
- ``workspace-write`` → ``bypassPermissions`` + ``--always-approve``
- ``danger``          → the same argv as ``workspace-write`` (#9008)

``resume_policy`` is ``never`` in the registry: the CLI's ``--resume`` +
cross-session memory risk worktree contamination.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.config_layer import agent_defaults
from lu_machinery.config_layer.agent_defaults import (
    LiveDefault as _LiveDefault,
)
from lu_machinery.config_layer.agent_defaults import (
    grok_allowed_models as _grok_allowed_models,
)
from lu_machinery.config_layer.agent_defaults import (
    grok_default_effort as _grok_default_effort,
)
from lu_machinery.config_layer.agent_defaults import (
    grok_default_model as _grok_default_model,
)
from lu_machinery.secret_redactor import redact_text

from ..failure_codes import provider_failure_code, provider_stderr_error
from ..grok_reviewer_permissions import GROK_REVIEWER_TOOLS
from ..jsonl import jsonl_lines
from ..result import ParseResult
from ._output_schema import json_value, load_output_schema, plan_output_schema, schema_metadata, structured_result
from .base import InvocationPlan, refuse_retired_isolation

_logger = logging.getLogger(__name__)

# Diagnostics may include provider prose or partial assistant text. Mask path
# shapes after secret redaction and before bounding, including relative paths.
_DIAGNOSTIC_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|~[\w.-]*[\\/]|\.{1,2}[\\/]|/|[\w.-]+[\\/])"
    r"[^\s'\"`,;<>|)\]}]*"
)


def _stop_diagnostic(envelope: dict | None, stderr: str) -> str:
    """Keep the terminal reason/detail ahead of partial text in a safe excerpt."""

    def safe(value: str) -> str:
        cleaned = _DIAGNOSTIC_PATH.sub("<path>", redact_text(value) or "")
        return " ".join("".join(ch if ch.isprintable() else " " for ch in cleaned).split())

    if envelope is None or "stopReason" not in envelope:
        reason = "missing stopReason"
    else:
        reason = "stopReason=" + safe(json.dumps(envelope["stopReason"], ensure_ascii=False))[:160]
    parts = [f"grok final answer incomplete: {reason}"]
    if envelope is not None:
        # Only terminal envelope fields, never nested tool output. Different
        # CLI releases may expose cancellation/stop detail in these fields.
        detail = {
            key: envelope[key]
            for key in (
                "stopReasonDetail",
                "stopDetail",
                "stopDetails",
                "cancellation_category",
                "cancellationCategory",
                "message",
                "error",
                "structuredOutputError",
            )
            if key in envelope
        }
        if detail:
            parts.append("stop detail: " + safe(json.dumps(detail, ensure_ascii=False))[:220])
    if stderr.strip():
        parts.append(safe(stderr.strip()))
    if envelope is not None and envelope.get("text"):
        parts.append(safe(str(envelope["text"]).strip()))
    # delegate persists the first diagnostic line in .diag. Keep the stop
    # detail on that line too, ahead of stderr and partial answer text.
    return " ".join(parts)[:500]


# Runtime mode → grok CLI --permission-mode value.
# Issue #7583: on grok 1.0.x, acceptEdits does not cover shell headlessly (turn
# cancels), while plan blocks all tool calls. Read-only stays on auto with
# Bash/write denies by default.
# Issue #8965: explicit --permission-mode auto defeats --always-approve
# (yolo_mode stays false) and the auto classifier blocks git push. Write modes
# use bypassPermissions so always-approve stays on.
_MODE_PERMISSION: dict[str, str] = {
    "read-only": "auto",
    "workspace-write": "bypassPermissions",
    "danger": "bypassPermissions",
}

# Non-isolated write-capable dispatches grant --always-approve so tool executions
# run without a human approval prompt.
_UNATTENDED_WRITE_MODES: frozenset[str] = frozenset({"workspace-write", "danger"})

# #9987: native dontAsk cancels allowed Git calls; bypass fails open if a hook
# fails. Retain auto plus the unconditional Bash deny until the driver resolves
# that incompatibility. The hook is defense in depth, never the shell backstop.
_REVIEWER_PERMISSION_MODE = "auto"
_REVIEWER_ALLOW_RULES = ("Read", "Grep")

# Default deny rules for ordinary read-only (issue #7583 / PR #7594 CF): grok
# --permission-mode auto may approve unnamed commands, and prefix Bash denies
# are not fail-closed (gh api, git -C … push, tee, sed -i, …). Deny Bash and
# write tools wholesale, including for callers opting into reviewer hooks.
# Native Grok's documented permission-rule prefixes are Bash, Edit, Write, Read,
# Grep, WebFetch, and MCPTool. These are permission prefixes, not built-in tool
# IDs: ``search_replace`` belongs to ``--disallowed-tools``, not ``--deny``.
_GROK_PERMISSION_RULE_PREFIXES: frozenset[str] = frozenset(
    {"Bash", "Edit", "Grep", "MCPTool", "Read", "WebFetch", "Write"}
)
_READ_ONLY_DENY_RULES: tuple[str, ...] = (
    "Write",
    "Edit",
    "Bash",
)

# MCP servers that are safe to run under an execution-capable permission mode
# (read-only data lookups, no mutations). ONLY these may trigger the plan→exec
# override below; any other / future write-capable server falls back to the
# normal (safer) mode mapping rather than silently gaining execution rights.
_READ_ONLY_MCP_SERVERS: frozenset[str] = frozenset({"sources"})

# Defense-in-depth for MCP reviews: even though `bypassPermissions` auto-approves
# tool calls so the MCP read tools execute, explicit `--deny` rules still win
# (per grok's permission model: deny > bypass). Denying file-write + shell tools
# means a prompt-injected review article cannot make grok mutate the filesystem
# or run shell — it can only call the read-only MCP tools the review needs.
_MCP_REVIEW_DENY_RULES: tuple[str, ...] = (
    "Write",
    "Edit",
    "Bash",
)
# Current CLI default only. grok-4.7-build-fast is about 2x the price and is
# not admitted. grok-4.6 is the previous id and is not admitted.
GROK_BUILD_DEFAULT_MODEL = _grok_default_model()
GROK_BUILD_DEFAULT_EFFORT = _grok_default_effort()

GROK_APP_NAME = "Grok Build"
UNIFIED_GROK_BANNER_RE = re.compile(
    r"grok (2\.[0-9]{1,4}\.[0-9]{1,4}) \([0-9a-f]{7,40}(?:, public [0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})?\) \[unified\]"
)
UNIFIED_GROK_ENTRY_RE = re.compile(r"agent-host(?:-(2\.[0-9]{1,4}\.[0-9]{1,4})(?:-[a-z0-9_-]+)?)?")
_GROK_APP_OWN_MODEL_PREFIXES = ("grok-", "xai-grok", "composer-")
_GROK_APP_PROVIDER_PREFIXES = ("cursor:", "grok:", "xai/")


def parse_grok_build_version(banner: str) -> str | None:
    """Return the Grok Build 2.x version from a unified ``--version`` banner, else ``None``."""
    match = UNIFIED_GROK_BANNER_RE.fullmatch(banner.strip())
    return match.group(1) if match is not None else None


def _normalize_grok_app_model(model: str) -> str:
    normalized = model.strip().casefold()
    for prefix in _GROK_APP_PROVIDER_PREFIXES:
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix) :].strip()
            break
    return normalized


def _grok_app_third_party_grant() -> tuple[frozenset[str], date | None]:
    """Read optional ``policy.grok_app_third_party_grant`` from ``model_catalog.yaml``.

    Fails closed (empty allowlist, no end date) when the catalog cannot be read
    or the setting is absent or malformed.
    """
    try:
        from lu_machinery.review.model_catalog import load_model_catalog

        catalog = load_model_catalog()
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        return (frozenset(), None)
    policy = catalog.get("policy")
    if not isinstance(policy, Mapping):
        return (frozenset(), None)
    grant = policy.get("grok_app_third_party_grant")
    if not isinstance(grant, Mapping):
        return (frozenset(), None)
    raw_until = grant.get("until")
    end_date: date | None = None
    if isinstance(raw_until, datetime):
        end_date = raw_until.date()
    elif isinstance(raw_until, date) and not isinstance(raw_until, bool):
        end_date = raw_until
    elif isinstance(raw_until, str) and raw_until.strip():
        try:
            end_date = date.fromisoformat(raw_until.strip())
        except ValueError:
            end_date = None
    raw_models = grant.get("models")
    if not isinstance(raw_models, list):
        return (frozenset(), end_date)
    allowed: set[str] = set()
    for entry in raw_models:
        if not isinstance(entry, str) or not entry.strip():
            continue
        normalized = _normalize_grok_app_model(entry)
        if normalized and normalized not in {"auto", "default"}:
            allowed.add(normalized)
    return (frozenset(allowed), end_date)


def grok_app_third_party_grant_state(model: str | None, *, today: date | None = None) -> str:
    """Return ``'active'``, ``'expired'``, or ``'none'`` for a model under ``policy.grok_app_third_party_grant``."""
    if not isinstance(model, str) or not model.strip():
        return "none"
    normalized = _normalize_grok_app_model(model)
    if normalized in {"auto", "default"}:
        return "none"
    if any(normalized.startswith(allowed) for allowed in _GROK_APP_OWN_MODEL_PREFIXES):
        return "none"
    granted_models, until = _grok_app_third_party_grant()
    if normalized not in granted_models or until is None:
        return "none"
    current_day = today if today is not None else datetime.now(UTC).date()
    return "active" if current_day <= until else "expired"


def refuse_paid_third_party_model(model: str | None, *, today: date | None = None) -> str | None:
    """Refuse third-party models on Grok Build 2.x unless covered by an active credit grant.

    Grok and Composer models are always permitted by this guard. Any other model
    (including ``auto``/``default``) is refused by default, and is allowed only when
    explicitly listed in ``policy.grok_app_third_party_grant.models`` on or before
    its inclusive UTC ``until`` date. Missing, empty, malformed, or expired settings
    refuse with one clear sentence.
    """
    if not isinstance(model, str) or not model.strip():
        return (
            "PAID_THIRD_PARTY_MODEL_REFUSED: explicit Grok or Composer model required on "
            "Grok Build 2.x; third-party models are refused by default unless listed in "
            "policy.grok_app_third_party_grant before its end date."
        )
    normalized = _normalize_grok_app_model(model)
    if any(normalized.startswith(allowed) for allowed in _GROK_APP_OWN_MODEL_PREFIXES):
        return None
    if normalized not in {"auto", "default"}:
        granted_models, until = _grok_app_third_party_grant()
        current_day = today if today is not None else datetime.now(UTC).date()
        if normalized in granted_models and until is not None:
            if current_day <= until:
                return None
            return (
                f"PAID_THIRD_PARTY_MODEL_REFUSED: third-party model {model!r} is refused on "
                f"Grok Build 2.x because policy.grok_app_third_party_grant ended on {until.isoformat()}."
            )
    return (
        f"PAID_THIRD_PARTY_MODEL_REFUSED: third-party model {model!r} is refused by default on "
        "Grok Build 2.x unless listed in policy.grok_app_third_party_grant before its end date."
    )


def _nonneg_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def extract_usage_tokens(usage: object, model_usage: object = None) -> int | None:
    """Extract total token count from Grok Build 2.x ``usage`` or ``modelUsage`` dicts."""
    if isinstance(usage, Mapping):
        for total_key in ("total_tokens", "totalTokens"):
            total = _nonneg_int(usage.get(total_key))
            if total is not None and total > 0:
                return total
        inp = _nonneg_int(usage.get("input_tokens"))
        if inp is None:
            inp = _nonneg_int(usage.get("inputTokens"))
        out = _nonneg_int(usage.get("output_tokens"))
        if out is None:
            out = _nonneg_int(usage.get("outputTokens"))
        cache_read = _nonneg_int(usage.get("cache_read_input_tokens"))
        if cache_read is None:
            cache_read = _nonneg_int(usage.get("cacheReadInputTokens"))
        if cache_read is None:
            cache_read = _nonneg_int(usage.get("cacheReadTokens"))
        cache_create = _nonneg_int(usage.get("cache_creation_input_tokens"))
        if cache_create is None:
            cache_create = _nonneg_int(usage.get("cacheCreationInputTokens"))
        if cache_create is None:
            cache_create = _nonneg_int(usage.get("cacheWriteTokens"))
        if inp is not None or out is not None:
            return (inp or 0) + (cache_read or 0) + (cache_create or 0) + (out or 0)
    if isinstance(model_usage, Mapping) and model_usage:
        total_sum = 0
        found = False
        for entry in model_usage.values():
            entry_total = extract_usage_tokens(entry, None)
            if entry_total is not None:
                total_sum += entry_total
                found = True
        if found:
            return total_sum
    return None


# plan.metadata keys for liveness bind (#6935). Snapshot is the set of
# session *directory names* under ``~/.grok/agent-host/sessions/`` that already
# existed at build_invocation; once a post-snapshot child matching this cwd is
# discovered, its id is pinned so later peers cannot steal the bind and a
# plan-only poller can reproduce it without adapter instance state.
_META_RESUME_SESSION_ID = "resume_session_id"
_META_LIVENESS_SESSION_ID = "liveness_session_id"
_META_LIVENESS_SNAPSHOT = "liveness_session_dir_snapshot"
_META_PROMPT_FILE = "grok_prompt_file"
# Private prompt-file suffix. The only copy of this label carries a leading
# dot: NamedTemporaryFile needs it, and the bare basename is read as a model
# literal (#10522). Isolated review uses the same basename without the dot.
_PROMPT_FILE_SUFFIX = ".grok-prompt.txt"
_ISOLATED_PROMPT_FILENAME = _PROMPT_FILE_SUFFIX.removeprefix(".")
# Linux MAX_ARG_STRLEN is 131072 bytes per argv element, counting the
# terminating NUL (kernel fs/exec.c), so a string of that length cannot be
# exec'd. 100_000 leaves a safety margin for the other grok argv elements
# (binary path, flags, cwd, schema). Measure UTF-8 bytes, not characters:
# Cyrillic text crosses the kernel limit while still under 100_000 characters
# (#10522). A prompt of exactly this many bytes stays inline.
_INLINE_PROMPT_LIMIT_BYTES = 100_000


def validate_grok_effort(effort: str | None) -> str | None:
    """Return a native Grok effort after enforcing its CLI vocabulary.

    This check protects direct runtime callers and prevents a malformed
    environment default from reaching the native CLI.
    """
    if effort is None:
        return None
    supported = agent_defaults.agent_settings("grok")["supported_efforts"]
    if effort not in supported:
        raise ValueError(f"native Grok CLI supports --effort values {sorted(supported)}; got {effort!r}")
    return effort


def _review_isolation_deny_rules(tool_config: dict) -> tuple[str, ...]:
    """Validate isolated-review ``review_deny_tools`` and return the deny rules."""
    configured = tool_config.get("review_deny_tools")
    if configured is None:
        return _MCP_REVIEW_DENY_RULES
    if not isinstance(configured, (list, tuple)):
        raise ValueError("GrokBuildAdapter: review_deny_tools must be a list or tuple")
    deny_rules = tuple(configured)
    invalid_rules = [
        rule for rule in deny_rules if not isinstance(rule, str) or rule not in _GROK_PERMISSION_RULE_PREFIXES
    ]
    if invalid_rules:
        raise ValueError(
            f"GrokBuildAdapter: review_deny_tools contains unsupported Grok permission prefixes: {invalid_rules!r}"
        )
    missing_rules = set(_MCP_REVIEW_DENY_RULES) - set(deny_rules)
    if missing_rules:
        raise ValueError(
            f"GrokBuildAdapter: review_deny_tools must retain fail-closed rules: {sorted(missing_rules)!r}"
        )
    return deny_rules


@contextlib.contextmanager
def _unlink_owned_files_on_error():
    """Yield paths to unlink if the caller raises.

    One list covers the guard-agent file and the prompt file. Success keeps
    them for ``cleanup_invocation``. An unlink error does not replace the
    original exception.
    """
    owned: list[str] = []
    try:
        yield owned
    except BaseException:
        for path in owned:
            with contextlib.suppress(OSError):
                Path(path).unlink(missing_ok=True)
        raise


def resolve_grok_home(*, env: dict[str, str] | None = None) -> Path:
    """Return the active Grok home (``GROK_HOME`` or ``~/.grok``)."""
    if env is not None and env.get("GROK_HOME"):
        return Path(env["GROK_HOME"])
    configured = os.environ.get("GROK_HOME")
    if configured:
        return Path(configured)
    return Path.home() / ".grok"


def grok_sessions_root(grok_home: Path) -> Path:
    """Return the Grok Build 2.x sessions directory under ``grok_home``.

    Unified Grok Build 2.x stores one directory per session directly beneath
    ``agent-host/sessions/<session-id>/`` (with ``meta.json``, ``usage.json``,
    ``grok-session-model``, ``grok-session-effort``, and ``session.sqlite``).
    """
    return grok_home / "agent-host" / "sessions"


def grok_session_dir(grok_home: Path, cwd: Path | None, session_id: str) -> Path:
    """Return Grok Build 2.x's session directory for ``session_id``.

    ``cwd`` is retained in the signature for callers that pass the workspace
    context; Grok Build 2.x keys sessions flat by session UUID under
    ``agent-host/sessions/<session-id>/`` and records ``workspacePaths`` inside
    ``meta.json``.
    """
    _ = cwd
    return grok_sessions_root(grok_home) / session_id


def _session_matches_cwd(session_dir: Path, cwd: Path) -> bool:
    """True when ``session_dir/meta.json`` records ``cwd`` in ``workspacePaths``."""
    meta_path = session_dir / "meta.json"
    try:
        fd = os.open(meta_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return False
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            raw = handle.read(256 * 1024 + 1)
    except OSError:
        return False
    if len(raw) > 256 * 1024:
        return False
    try:
        meta = json_depth.loads(raw.decode("utf-8"), max_depth=32)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    if not isinstance(meta, dict):
        return False
    paths = meta.get("workspacePaths")
    if not isinstance(paths, list):
        return False
    resolved_cwd = str(cwd.resolve())
    for item in paths:
        if not isinstance(item, str) or not item:
            continue
        try:
            if item == resolved_cwd or str(Path(item).resolve()) == resolved_cwd:
                return True
        except OSError:
            continue
    return False


def _session_liveness_files(session_dir: Path) -> tuple[Path, ...]:
    """The 2.x session directory and files bumped during an active run."""
    return (
        session_dir,
        session_dir / "usage.json",
        session_dir / "grok-last-active-at",
        session_dir / "session.sqlite",
    )


def _permission_cancellation(envelope: dict | None, plan: InvocationPlan | None, call_start_time: float | None) -> bool:
    """Classify only typed cancellation evidence on the terminal envelope."""
    _ = plan, call_start_time
    if envelope is None or envelope.get("stopReason") != "cancelled":
        return False
    for key in ("cancellation_category", "cancellationCategory"):
        if envelope.get(key) in ("permission_cancelled", "PermissionCancelled"):
            return True
    return False


class GrokBuildAdapter:
    """Adapter for the native ``grok`` CLI in single-turn headless mode."""

    name: str = "grok"
    default_model: str = _LiveDefault(_grok_default_model)  # type: ignore[assignment]
    default_effort: str = _LiveDefault(_grok_default_effort)  # type: ignore[assignment]
    supported_modes: frozenset[str] = frozenset({"read-only", "workspace-write", "danger"})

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
            raise ValueError(f"GrokBuildAdapter: unsupported mode {mode!r} (supported: {sorted(self.supported_modes)})")
        refuse_retired_isolation(tool_config)
        tc = tool_config or {}
        review_isolation = bool(tc.get("review_isolation"))
        reviewer_tools = (
            mode == "read-only"
            and tc.get("reviewer_tools") is True
            and not review_isolation
            and not tc.get("strict_mcp_config")
            and not tc.get("mcp_server_names")
            and "allowed_tools" not in tc
        )
        review_write_root: Path | None = None
        if review_isolation:
            from lu_machinery.review.isolation import validated_review_write_root

            review_write_root = validated_review_write_root(tc)
            trusted = tc.get("review_engine_binary")
            if not isinstance(trusted, str) or not Path(trusted).is_absolute():
                raise ValueError("GrokBuildAdapter: trusted review_engine_binary required")
            grok_bin = trusted
        else:
            grok_bin = shutil.which("grok")
        if not grok_bin:
            raise RuntimeError(
                "grok CLI not found on PATH. Install the xAI grok CLI "
                "(provides `grok`) to dispatch the native `grok` seat "
                "(historical alias: `grok-build`)."
            )
        requested_model = model or self.default_model
        if refusal := refuse_paid_third_party_model(requested_model):
            raise ValueError(f"GrokBuildAdapter: {refusal}")
        from lu_machinery.review.model_catalog import fast_variant_refusal, grok_wire_model

        if refusal := fast_variant_refusal("grok", requested_model):
            raise ValueError(f"GrokBuildAdapter: {refusal}")
        allowed_models = _grok_allowed_models()
        if requested_model not in allowed_models:
            raise ValueError(
                f"GrokBuildAdapter: unsupported Grok model {requested_model!r}; allowed: {sorted(allowed_models)}"
            )
        if "sources" in (tc.get("mcp_server_names") or []):
            prompt = _adapt_prompt_for_grok_build_mcp(prompt)

        cmd: list[str] = [grok_bin]
        mcp_servers_requested = set(tc.get("mcp_server_names") or [])
        mcp_read_only = bool(mcp_servers_requested) and mcp_servers_requested <= _READ_ONLY_MCP_SERVERS
        # #10522: schema, deny rules, and effort are checked before any temp
        # file exists. Anything raised after a file is recorded still deletes
        # the prompt file, then re-raises.
        # Grok Build 2.x runs through its background agent-host service, which
        # rejects ``--agent`` ("Grok's background service does not support --agent yet").
        output_schema = load_output_schema(tc)
        review_deny_rules = _review_isolation_deny_rules(tc) if review_isolation else ()
        effective_effort = validate_grok_effort(effort or self.default_effort)
        with _unlink_owned_files_on_error() as owned_temp_files:
            execution_cwd = cwd
            # Prompt: inline via -p when it fits in one argv element. A hyphen-leading
            # prompt is a clap flag, and a prompt above _INLINE_PROMPT_LIMIT_BYTES
            # cannot be exec'd (MAX_ARG_STRLEN, #10522). Both use a private
            # --prompt-file, as isolated review already does.
            prompt_path: str | None = None
            prompt_bytes = len(prompt.encode("utf-8"))
            if review_isolation and review_write_root is not None:
                write_root = review_write_root
                out_dir = write_root / "tmp"
                execution_cwd = write_root / "exec"
                prompt_file = out_dir / _ISOLATED_PROMPT_FILENAME
                fd = os.open(
                    prompt_file,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                owned_temp_files.append(str(prompt_file))
                with os.fdopen(fd, "wb") as handle:
                    handle.write(prompt.encode("utf-8"))
                prompt_path = str(prompt_file)
                cmd.extend(["--prompt-file", prompt_path])
            elif prompt.startswith("-") or prompt_bytes > _INLINE_PROMPT_LIMIT_BYTES:
                if review_isolation:
                    raise ValueError("GrokBuildAdapter: isolated review prompt file requires review_write_root")
                else:
                    with tempfile.NamedTemporaryFile(
                        "w", suffix=_PROMPT_FILE_SUFFIX, delete=False, encoding="utf-8"
                    ) as handle:
                        owned_temp_files.append(handle.name)
                        handle.write(prompt)
                        prompt_path = handle.name
                cmd.extend(["--prompt-file", prompt_path])
            else:
                cmd.extend(["-p", prompt])

            # #10005: --output-format json concatenates assistant messages with no
            # separator, so a later VERDICT line is glued onto the previous sentence.
            # streaming-messages-json emits one assistant frame per model response.
            # --json-schema implies json and the verdict is structuredOutput.
            output_format = "json" if output_schema is not None else "streaming-messages-json"
            cmd.extend(["--output-format", output_format, "--no-alt-screen"])
            if output_schema is not None:
                cmd.extend(["--json-schema", json.dumps(output_schema, separators=(",", ":"))])
            # Issue #7583 / #7594: ordinary read-only maps to grok `auto` so non-shell
            # read tools can run. Reviewers deny Bash unconditionally and expose only
            # tracked-file read tools through a closed tool set and all-tool guard.
            # Prefix-only Bash denies are not a closed allowlist under `auto`.
            # MCP-grounded reviews execute tool calls (e.g. sources__verify_words)
            # under bypassPermissions with MCP deny rules.
            # Review isolation (#5285): expose only built-in read tools. The
            # parent-owned OS sandbox limits them to the sealed view; explicit deny
            # rules remove shell/write/nested execution even though headless tool
            # calls require an execution-capable permission mode.
            if review_isolation:
                permission_mode = str(tc.get("permission_mode") or "bypassPermissions")
            elif reviewer_tools:
                permission_mode = _REVIEWER_PERMISSION_MODE
            else:
                permission_mode = "bypassPermissions" if mcp_read_only else _MODE_PERMISSION[mode]
            cmd.extend(["--permission-mode", permission_mode])
            cmd.extend(["--cwd", str(execution_cwd)])
            if reviewer_tools:
                cmd.extend(["--no-subagents", "--disable-web-search"])
                for rule in _REVIEWER_ALLOW_RULES:
                    cmd.extend(["--allow", rule])
                for rule in ("MCPTool", "WebFetch", "WebSearch"):
                    cmd.extend(["--deny", rule])
            if (mcp_read_only or mode in _UNATTENDED_WRITE_MODES) and not review_isolation:
                cmd.append("--always-approve")
            if mcp_read_only and not review_isolation:
                cmd.append("--no-plan")
                cmd.append("--disable-web-search")
                for rule in _MCP_REVIEW_DENY_RULES:
                    cmd.extend(["--deny", rule])
            elif mode == "read-only" and not review_isolation:
                for rule in _READ_ONLY_DENY_RULES:
                    cmd.extend(["--deny", rule])
            if review_isolation:
                cmd.extend(
                    [
                        "--always-approve",
                        "--no-plan",
                        "--no-memory",
                        "--no-subagents",
                        "--disable-web-search",
                        "--verbatim",
                    ]
                )
                for rule in review_deny_rules:
                    cmd.extend(["--deny", rule])

            # The catalog alone knows the CLI's own id for the model (#3980).
            cmd.extend(["-m", grok_wire_model(requested_model) or requested_model])
            if effective_effort:
                # The native Grok CLI accepts only low|medium|high.
                cmd.extend(["--effort", effective_effort])

            disallowed = tc.get("disallowed_tools")
            if mode == "read-only":
                # search_replace is Grok's native editor tool ID, not a valid
                # --deny prefix. Remove it explicitly in every read-only path.
                if disallowed:
                    disallowed_values = [value.strip() for value in str(disallowed).split(",") if value.strip()]
                    if "search_replace" not in disallowed_values:
                        disallowed_values.append("search_replace")
                    disallowed = ",".join(disallowed_values)
                else:
                    disallowed = "search_replace"
            if disallowed:
                cmd.extend(["--disallowed-tools", str(disallowed)])
            allowed = tc.get("allowed_tools")
            if reviewer_tools:
                allowed = ",".join(GROK_REVIEWER_TOOLS)
            if allowed:
                cmd.extend(["--tools", str(allowed)])

            # Resume only if the caller explicitly opts in (delegate dispatch never
            # should — resume_policy=never — to avoid cross-worktree contamination).
            resume_session_id = session_id if session_id and tc.get("resume") else None
            if resume_session_id:
                cmd.extend(["--resume", resume_session_id])

            _logger.debug("grok invocation")

            snapshot = self._reset_per_invocation_state(
                cwd=execution_cwd,
                env_overrides={},
            )
            metadata: dict[str, object] = {
                **schema_metadata(output_schema),
                "entire_fleet": {
                    "requested_model": requested_model,
                    "actual_model": requested_model,
                },
                _META_RESUME_SESSION_ID: resume_session_id,
                # Plan-owned snapshot so a plan-only / split-instance poller can
                # exclude pre-existing same-cwd peers without adapter instance
                # state (#6935).
                _META_LIVENESS_SNAPSHOT: sorted(path.name for path in snapshot),
            }
            if prompt_path is not None:
                metadata[_META_PROMPT_FILE] = prompt_path
            liveness_paths, _discovered = self._liveness_paths_for_cwd(
                execution_cwd,
                bound_session_id=resume_session_id,
                snapshot=snapshot,
                env_overrides={},
            )

            return InvocationPlan(
                cmd=cmd,
                cwd=execution_cwd,
                stdin_payload="",
                output_file=None,
                env_overrides={"LU_CLAUDE_READ_ONLY_GIT_PUSH_BLOCK": "1"} if reviewer_tools else {},
                liveness_paths=liveness_paths,
                metadata=metadata,
                host_harness="grok",
            )

    def cleanup_invocation(self, plan: InvocationPlan) -> None:
        """Remove the prompt file created for this plan."""
        prompt_file = plan.metadata.get(_META_PROMPT_FILE)
        if isinstance(prompt_file, str):
            owned = Path(prompt_file)
            if owned.name == _ISOLATED_PROMPT_FILENAME or owned.name.endswith(_PROMPT_FILE_SUFFIX):
                owned.unlink(missing_ok=True)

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
        _ = output_file  # grok -p flushes to stdout

        # Assemble NDJSON before the single-object parser. That parser spans
        # the first brace to the last and would corrupt a multi-event stream.
        obj = _grok_stream_envelope(stdout)
        if obj is None:
            obj = _parse_json_object(stdout)
        terminal_ok = obj is not None and obj.get("stopReason") == "end_turn"
        permission_cancelled = _permission_cancellation(obj, plan, call_start_time)
        if permission_cancelled:
            obj = {**obj, "cancellation_category": "permission_cancelled"}
        usage = obj.get("modelUsage") if obj else None
        tokens = extract_usage_tokens(obj.get("usage") if obj else None, usage)
        runtime_model = next(iter(usage)) if isinstance(usage, dict) and len(usage) == 1 else None
        if not isinstance(runtime_model, str) or not runtime_model.strip():
            runtime_model = None
        requested_model = self.default_model
        if plan is not None and "-m" in plan.cmd:
            requested_model = plan.cmd[plan.cmd.index("-m") + 1]
        from lu_machinery.review.model_catalog import fast_variant_refusal, runtime_model_matches_requested

        attribution = {
            "requested_provider": "grok",
            "requested_model": requested_model,
            "actual_provider": "grok",
            "actual_model": runtime_model,
            "actual_model_known": runtime_model is not None,
            "substituted": bool(runtime_model and not runtime_model_matches_requested(requested_model, runtime_model)),
            "source": "grok-model-usage" if runtime_model else "unattested-harness",
            "marker": None,
        }
        sid = (obj.get("sessionId") or obj.get("session_id")) if obj else None
        fast_reported = (
            next((str(name) for name in usage if fast_variant_refusal("grok", str(name))), None)
            if isinstance(usage, dict)
            else None
        )
        if fast_reported is not None:
            return ParseResult(
                ok=False,
                response="",
                stderr_excerpt=f"grok: fast_model_reported: the run used {fast_reported!r}, which the fleet never accepts (#3980)",
                rate_limited=False,
                failure_code="provider_error",
                provider_error_text="",
                session_id=sid if isinstance(sid, str) and sid else None,
                tokens=tokens,
                substitution=attribution,
            )
        provider_error = provider_stderr_error(stderr or "")
        provider_failed = obj is not None and obj.get("type") == "error"
        if provider_failed:
            error = obj.get("error")
            # Native Grok documents type=error with a top-level message;
            # retain the older error field without reading reply/text fields.
            if not isinstance(error, str):
                error = obj.get("message")
            provider_error = error if isinstance(error, str) else ""
        if provider_failed or (returncode != 0 and provider_error):
            failure_code = provider_failure_code(provider_error)
            return ParseResult(
                ok=False,
                response="",
                stderr_excerpt=(
                    _stop_diagnostic(obj, stderr) if not terminal_ok else provider_error[:500] or "grok provider error"
                ),
                rate_limited=failure_code == "rate_limited",
                failure_code=failure_code,
                provider_error_text=provider_error,
                session_id=sid if isinstance(sid, str) and sid else None,
                substitution=attribution,
            )

        output_schema = plan_output_schema(plan)
        if output_schema is not None:
            envelope = json_value(stdout)
            envelope = envelope if isinstance(envelope, dict) else {}
            if permission_cancelled:
                envelope = {**envelope, "cancellation_category": "permission_cancelled"}
            parsed = structured_result(
                envelope.get("structuredOutput"),
                output_schema,
                returncode=returncode,
                terminal_ok=(
                    "structuredOutput" in envelope
                    and envelope.get("stopReason") == "end_turn"
                    and "structuredOutputError" not in envelope
                    and envelope.get("type") != "error"
                ),
                session_id=envelope.get("sessionId"),
            )
            return replace(
                parsed,
                failure_code="permission_cancelled" if permission_cancelled else parsed.failure_code,
                provider_error_text=provider_error,
                tokens=tokens,
                substitution=attribution,
                stderr_excerpt=(
                    _stop_diagnostic(envelope, stderr)
                    if envelope.get("stopReason") != "end_turn"
                    else parsed.stderr_excerpt
                ),
            )

        if obj is not None:
            text = str(obj.get("text") or "").strip()
            sid = obj.get("sessionId") or obj.get("session_id")
            session_id = sid if isinstance(sid, str) and sid else None
        else:
            # Keep unframed text for diagnostics; it cannot prove completion.
            text = (stdout or "").strip()
            session_id = None

        # Native Grok can exit 0 after a cancelled permission request and
        # leave only opening narration (#9771). Text alone is not a final
        # answer: require the CLI's exact terminal marker, as the structured
        # path already does. Do not infer completion from the reply body.
        usable = bool(text)
        failed = returncode != 0 or not usable or not terminal_ok
        failure_code = (
            "permission_cancelled"
            if permission_cancelled
            else "provider_stream_incomplete"
            if not terminal_ok
            else provider_failure_code(provider_error)
            if failed
            else None
        )
        rate_limited = failed and failure_code == "rate_limited"
        ok = returncode == 0 and usable and not failed

        stderr_excerpt: str | None = None
        if not ok:
            source = (stderr or "").strip() or (stdout or "").strip() or ""
            stderr_excerpt = source[:500] or None
            if not terminal_ok and (obj is not None or returncode == 0 or text):
                # Preserve partial text only in bounded diagnostics, never in
                # response (which becomes the driver's result file).
                stderr_excerpt = _stop_diagnostic(obj, stderr or (stdout if obj is None else ""))

        return ParseResult(
            ok=ok,
            response=text if ok else "",
            stderr_excerpt=stderr_excerpt,
            rate_limited=rate_limited,
            failure_code=failure_code,
            provider_error_text=provider_error,
            session_id=session_id,
            tokens=tokens,
            tool_calls=[],
            substitution=attribution,
        )

    def liveness_signal_paths(self, plan: InvocationPlan) -> tuple[Path, ...]:
        """Return session-scoped paths for the watchdog mtime poller.

        Issue #6933: the shared ``GROK_HOME`` / ``~/.grok`` directory mtime is
        cross-session contaminated — any concurrent Grok process can bump it
        and keep a wedged supervised session looking alive. Watch only the
        cwd-keyed sessions parent plus this invocation's own session dir /
        ``events.jsonl`` (resume id, or a session dir created after the
        build-time snapshot).

        Issue #6935: once a post-snapshot session is discovered, pin its id
        onto ``plan.metadata`` so later same-cwd peers cannot steal the bind
        and a plan-only poller (fresh adapter instance) can reproduce it.
        The build-time child-name snapshot is also stored on the plan for the
        same reason.

        Startup window (accepted tradeoff vs #6933): if ``sessions_root``
        already exists, its mtime is stale until **this** child is created.
        Until then the only path is that parent — a hang before mkdir (auth,
        first download) looks dead to the stall timer, which is the intended
        direction. The mtime poller already baselines missing paths at ``0.0``,
        so a not-yet-created ``sessions_root`` is tolerated; Grok usually
        creates the session dir in seconds while stall timeouts are minutes.
        """
        metadata = plan.metadata if isinstance(plan.metadata, dict) else {}
        bound = self._bound_liveness_session_id(metadata)
        snapshot = self._snapshot_paths_for_plan(plan)
        paths, discovered_id = self._liveness_paths_for_cwd(
            plan.cwd,
            bound_session_id=bound,
            snapshot=snapshot,
            env_overrides=plan.env_overrides or {},
        )
        if discovered_id and not bound:
            # Mutate the plan-owned dict (InvocationPlan is frozen, metadata
            # contents are not) so subsequent polls keep this bind. Never pin
            # onto adapter instance state — a shared adapter serving two plans
            # would otherwise hand plan B the session id pinned for plan A.
            metadata[_META_LIVENESS_SESSION_ID] = discovered_id
        return paths

    def _bound_liveness_session_id(self, metadata: dict[str, object]) -> str | None:
        """Return resume or pinned liveness session id from plan metadata only.

        Instance-level bind is intentionally absent: a shared adapter can
        poll multiple plans, and an instance pin contaminates unpinned peers
        (#6935 FAIL delta).
        """
        for key in (_META_RESUME_SESSION_ID, _META_LIVENESS_SESSION_ID):
            raw = metadata.get(key)
            if isinstance(raw, str) and raw:
                return raw
        return None

    def _snapshot_paths_for_plan(self, plan: InvocationPlan) -> set[Path]:
        """Resolve the build-time session-dir snapshot for this plan.

        Prefer ``plan.metadata`` so a fresh adapter instance can still exclude
        pre-existing peers; fall back to instance state for callers that have
        not yet stamped the plan.
        """
        metadata = plan.metadata if isinstance(plan.metadata, dict) else {}
        raw = metadata.get(_META_LIVENESS_SNAPSHOT)
        if isinstance(raw, (list, tuple)):
            grok_home = resolve_grok_home(env=plan.env_overrides or {})
            sessions_root = grok_sessions_root(grok_home)
            names = [name for name in raw if isinstance(name, str) and name]
            return {sessions_root / name for name in names}
        return set(getattr(self, "_session_dir_snapshot", set()) or set())

    def _reset_per_invocation_state(
        self,
        *,
        cwd: Path,
        env_overrides: dict[str, str],
    ) -> set[Path]:
        """Snapshot pre-existing session dirs before launch."""
        self._session_dir_snapshot = self._snapshot_preexisting_session_dirs(cwd, env_overrides=env_overrides)
        return self._session_dir_snapshot

    def _snapshot_preexisting_session_dirs(
        self,
        cwd: Path,
        *,
        env_overrides: dict[str, str],
    ) -> set[Path]:
        _ = cwd
        sessions_root = grok_sessions_root(resolve_grok_home(env=env_overrides))
        try:
            if not sessions_root.is_dir():
                return set()
            return {path for path in sessions_root.iterdir() if path.is_dir()}
        except OSError:
            return set()

    def _liveness_paths_for_cwd(
        self,
        cwd: Path,
        *,
        bound_session_id: str | None = None,
        snapshot: set[Path] | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> tuple[tuple[Path, ...], str | None]:
        """Return ``(liveness_paths, newly_discovered_session_id_or_None)``.

        When ``bound_session_id`` is set (resume or a prior #6935 pin), watch
        only that session dir and its 2.x usage/heartbeat files. Otherwise
        watch ``agent-host/sessions`` as a startup signal and, once a
        post-snapshot child whose ``meta.json`` ``workspacePaths`` matches
        ``cwd`` appears, bind the newest one — the caller must pin that id onto
        ``plan.metadata`` so a later sibling cannot steal it.
        """
        overrides = env_overrides or {}
        grok_home = resolve_grok_home(env=overrides)
        sessions_root = grok_sessions_root(grok_home)

        if bound_session_id:
            session_dir = grok_session_dir(grok_home, cwd, bound_session_id)
            return _session_liveness_files(session_dir), None

        paths: list[Path] = [sessions_root]

        known: set[Path] = (
            set(snapshot) if snapshot is not None else (set(getattr(self, "_session_dir_snapshot", set()) or set()))
        )
        try:
            children = [path for path in sessions_root.iterdir() if path.is_dir()] if sessions_root.is_dir() else []
        except OSError:
            children = []

        new_sessions = [path for path in children if path not in known and _session_matches_cwd(path, cwd)]
        discovered_id: str | None = None
        if new_sessions:

            def _mtime(path: Path) -> float:
                try:
                    return path.stat().st_mtime
                except OSError:
                    return 0.0

            newest = max(new_sessions, key=_mtime)
            paths.extend(_session_liveness_files(newest))
            discovered_id = newest.name

        # Preserve order while dropping duplicates.
        return tuple(dict.fromkeys(paths)), discovered_id


def _translate_mcp_prefix_for_grok_build(prompt: str) -> str:
    """Rewrite canonical MCP names to native grok-build tool names."""
    return prompt.replace("mcp__sources__", "sources__")


def _adapt_prompt_for_grok_build_mcp(prompt: str) -> str:
    """Adapt canonical MCP review prompts for native grok-build headless."""
    translated = _translate_mcp_prefix_for_grok_build(prompt)
    return (
        translated + "\n\n## Native grok-build headless compatibility\n\n"
        "You are running in native grok-build single-turn headless mode. "
        "Do not call abstract `search_tool` or `use_tool` protocols, do not "
        "call `read_file`, and do not describe a plan. The article text and "
        "instructions above are sufficient for this review. Return the final "
        "JSON object now, starting with `{` and ending with `}`.\n"
    )


# streaming-messages-json (Anthropic Messages) and its partial-message framing.
# `type:error` is excluded: a lone error object stays on the legacy JSON path.
_GROK_MESSAGE_STREAM_TYPES = frozenset(
    {
        "system",
        "assistant",
        "user",
        "result",
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    }
)
# streaming-json: one ACP-derived session update per line. `usage` is the
# per-response boundary. `end` carries the turn's stop reason.
_GROK_UPDATE_STREAM_TYPES = frozenset(
    {
        "thought",
        "tool_call",
        "tool_call_update",
        "text",
        "usage",
        "plan",
        "available_commands",
        "end",
    }
)


def _grok_stream_marker(obj: dict) -> bool:
    kind = obj.get("type")
    if not isinstance(kind, str) or kind == "error":
        return False
    if kind in _GROK_MESSAGE_STREAM_TYPES or kind in _GROK_UPDATE_STREAM_TYPES:
        return True
    return kind == "max_turns_reached" or kind.startswith("auto_compact")


def _complete_json_objects(stdout: str) -> list[dict]:
    """Return JSON objects that occupy one physical line.

    Records split at LF only, so U+0085, U+2028 and U+2029 inside a JSON
    string stay in that record. Pretty-printed single objects and log noise
    are not stream events. A line that does not parse as one object is left
    for the legacy parser.
    """
    objects: list[dict] = []
    for line in jsonl_lines(stdout):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            value = json_depth.loads(stripped, max_depth=512)
        except ValueError:
            continue
        if isinstance(value, dict):
            objects.append(value)
    return objects


def _remember_session(obj: dict, session_id: str | None) -> str | None:
    for key in ("sessionId", "session_id"):
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    return session_id


def _frame_stop_reason(obj: dict) -> str | None:
    """Return this frame's stop reason when the field is a string.

    JSON null and a missing field are both absent. An empty string is present.
    """
    stop = obj.get("stopReason")
    if not isinstance(stop, str):
        stop = obj.get("stop_reason")
    return stop if isinstance(stop, str) else None


def _remember_terminal(
    obj: dict,
    *,
    stop_reason: str | None,
    session_id: str | None,
    model_usage: dict | None,
    usage: dict | None = None,
) -> tuple[str | None, str | None, dict | None, dict | None]:
    stop = _frame_stop_reason(obj)
    if stop is not None:
        stop_reason = stop
    session_id = _remember_session(obj, session_id)
    mu = obj.get("modelUsage")
    if isinstance(mu, dict):
        model_usage = mu
    raw_usage = obj.get("usage")
    if isinstance(raw_usage, dict):
        usage = raw_usage
    return stop_reason, session_id, model_usage, usage


def _stream_error_message(obj: dict) -> str:
    for key in ("message", "error"):
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    return "grok stream error"


def _result_is_error(obj: dict) -> bool:
    if obj.get("is_error") is True:
        return True
    subtype = obj.get("subtype")
    return isinstance(subtype, str) and subtype.startswith("error")


def _result_error_detail(obj: dict) -> str | None:
    """Return ``errors[0]`` when it is a non-empty string.

    With a stop reason the caller stores this as diagnostic detail. With a
    null or missing stop reason it is the provider error message.
    """
    errors = obj.get("errors")
    if not isinstance(errors, list) or not errors:
        return None
    first = errors[0]
    if isinstance(first, str) and first.strip():
        return first
    return None


def _message_text_blocks(message: dict) -> str:
    """Concatenate text blocks of one assistant message. Tool blocks are not text."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "".join(parts)


def _join_messages(parts: list[str]) -> str:
    """Join separate messages with a newline. Empty messages add no blank line."""
    return "\n".join(part for part in parts if part)


def _stream_envelope(
    *,
    text: str,
    stop_reason: str | None,
    session_id: str | None,
    model_usage: dict | None,
    error_message: str | None,
    detail_message: str | None = None,
    usage: dict | None = None,
) -> dict:
    if error_message is not None:
        envelope: dict = {"type": "error", "message": error_message, "text": text}
    else:
        envelope = {"text": text}
        # Detail from a result frame's errors[0]. Presence of message does not
        # make the envelope a provider failure; only type=error does.
        if detail_message:
            envelope["message"] = detail_message
    if stop_reason is not None:
        envelope["stopReason"] = stop_reason
    if session_id is not None:
        envelope["sessionId"] = session_id
    if model_usage is not None:
        envelope["modelUsage"] = model_usage
    if usage is not None:
        envelope["usage"] = usage
    return envelope


def _messages_stream_envelope(objects: list[dict]) -> dict:
    """Assemble streaming-messages-json from assistant frames and text deltas.

    Text blocks and ``text_delta`` chunks of one message concatenate. Separate
    assistant messages join with a newline. A flushed assistant frame for an
    id replaces that id's deltas so partial framing is not counted twice.
    ``result.result`` is only the last message and is used when no assistant
    text was assembled. An error-subtype ``result`` that carries a
    ``stop_reason`` stays this ordinary envelope: ``stopReason`` is the turn's
    reason and ``errors[0]`` is diagnostic ``message``. An error-subtype
    ``result`` whose ``stop_reason`` is null or missing is the new-format
    equivalent of ``type:error``: ``errors[0]`` is the provider message, so
    typed codes classify from it (#10005).
    """
    slots: dict[str, dict] = {}
    order: list[str] = []
    anon = 0
    current_partial: str | None = None
    result_text: str | None = None
    stop_reason: str | None = None
    session_id: str | None = None
    model_usage: dict | None = None
    usage: dict | None = None
    error_message: str | None = None
    detail_message: str | None = None

    def fresh_id() -> str:
        nonlocal anon
        anon += 1
        return f"anon:{anon}"

    def slot(message_id: str) -> dict:
        found = slots.get(message_id)
        if found is None:
            found = {"frame": "", "deltas": [], "saw_frame": False}
            slots[message_id] = found
            order.append(message_id)
        return found

    for obj in objects:
        kind = obj.get("type")
        session_id = _remember_session(obj, session_id)
        if kind == "message_start":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            message_id = message.get("id")
            if not isinstance(message_id, str) or not message_id:
                message_id = fresh_id()
            current_partial = message_id
            slot(message_id)
        elif kind == "content_block_delta":
            delta = obj.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                if current_partial is None:
                    current_partial = fresh_id()
                slot(current_partial)["deltas"].append(delta["text"])
        elif kind == "message_stop":
            current_partial = None
        elif kind == "assistant":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            message_id = message.get("id")
            if not isinstance(message_id, str) or not message_id:
                message_id = fresh_id()
            rec = slot(message_id)
            rec["saw_frame"] = True
            rec["frame"] = _message_text_blocks(message)
        elif kind == "result":
            stop_reason, session_id, model_usage, usage = _remember_terminal(
                obj, stop_reason=stop_reason, session_id=session_id, model_usage=model_usage, usage=usage
            )
            # A named stop_reason keeps cancelled and max-turns turns on the
            # ordinary final path (#9987). Null or missing stop_reason is the
            # streaming-messages-json form of type=error (#10005).
            if _result_is_error(obj) and _frame_stop_reason(obj) is None:
                if error_message is None:
                    error_message = _result_error_detail(obj) or "grok stream error"
            elif _result_is_error(obj):
                if detail_message is None:
                    detail_message = _result_error_detail(obj)
            elif isinstance(obj.get("result"), str):
                result_text = obj["result"]
        elif kind == "error" and error_message is None:
            error_message = _stream_error_message(obj)
            stop_reason, session_id, model_usage, usage = _remember_terminal(
                obj, stop_reason=stop_reason, session_id=session_id, model_usage=model_usage, usage=usage
            )

    parts = [rec["frame"] if rec["saw_frame"] else "".join(rec["deltas"]) for rec in (slots[mid] for mid in order)]
    text = _join_messages(parts)
    if not text and isinstance(result_text, str):
        text = result_text
    return _stream_envelope(
        text=text,
        stop_reason=stop_reason,
        session_id=session_id,
        model_usage=model_usage,
        error_message=error_message,
        detail_message=None if error_message is not None else detail_message,
        usage=usage,
    )


def _updates_stream_envelope(objects: list[dict]) -> dict:
    """Assemble streaming-json. ``text`` events are chunks of the current message.

    A ``usage`` event, or a changed ``messageId``, ends that message. The next
    message is joined with a newline. Tool calls do not split a message.
    ``end`` supplies the turn stop reason, session id, and model usage.
    """
    chunks: list[str] = []
    parts: list[str] = []
    open_id: str | None = None
    stop_reason: str | None = None
    session_id: str | None = None
    model_usage: dict | None = None
    usage: dict | None = None
    error_message: str | None = None

    def flush() -> None:
        nonlocal open_id
        text = "".join(chunks)
        chunks.clear()
        open_id = None
        if text:
            parts.append(text)

    for obj in objects:
        kind = obj.get("type")
        if kind == "text":
            message_id = obj.get("messageId")
            message_id = message_id if isinstance(message_id, str) and message_id else None
            if chunks and message_id is not None and open_id is not None and message_id != open_id:
                flush()
            if message_id is not None:
                open_id = message_id
            data = obj.get("data")
            if isinstance(data, str):
                chunks.append(data)
        elif kind == "usage":
            flush()
        elif kind == "end":
            stop_reason, session_id, model_usage, usage = _remember_terminal(
                obj, stop_reason=stop_reason, session_id=session_id, model_usage=model_usage, usage=usage
            )
        elif kind == "error" and error_message is None:
            error_message = _stream_error_message(obj)
            stop_reason, session_id, model_usage, usage = _remember_terminal(
                obj, stop_reason=stop_reason, session_id=session_id, model_usage=model_usage, usage=usage
            )
    flush()
    return _stream_envelope(
        text=_join_messages(parts),
        stop_reason=stop_reason,
        session_id=session_id,
        model_usage=model_usage,
        error_message=error_message,
        usage=usage,
    )


def _grok_stream_envelope(stdout: str) -> dict | None:
    """Return a legacy ``{text, stopReason, sessionId, modelUsage}`` envelope.

    Returns None when stdout is not a message stream, including a lone
    ``{"type":"error",...}`` object. The caller then uses the single-object
    parser. Separate assistant messages are joined with a newline; chunks of
    one message are concatenated.
    """
    objects = _complete_json_objects(stdout)
    if not any(_grok_stream_marker(obj) for obj in objects):
        return None
    if any(obj.get("type") in _GROK_MESSAGE_STREAM_TYPES for obj in objects):
        return _messages_stream_envelope(objects)
    return _updates_stream_envelope(objects)


def _parse_json_object(stdout: str) -> dict | None:
    """Parse the single JSON object grok emits in --output-format json.

    Tolerant of leading/trailing log noise: tries a strict parse first, then
    extracts the outermost ``{...}`` span.
    """
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        value = json_depth.loads(text, max_depth=512)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            value = json_depth.loads(text[start : end + 1], max_depth=512)
            return value if isinstance(value, dict) else None
        except ValueError:
            return None
    return None
