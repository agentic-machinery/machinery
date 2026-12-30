"""Best-effort local JSONL telemetry emitters.

File-only: no network calls, no API posts. ``emit_event`` writes the legacy v1
stream (``batch_state/telemetry/events/YYYY-MM-DD.jsonl``); ``emit_settlement``
writes the bounded, visibility-partitioned ``telemetry-event.v2`` log under
``batch_state/telemetry/events/{public,private}/`` (plan of record TRACETEL-1128).
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import math
import os
import re
import stat
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lu_machinery import host_context, state_paths
from lu_machinery.agent_runtime.failure_codes import PROVIDER_RETRY_DEADLINE_TIMEOUT
from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import state_root
from lu_machinery.secret_redactor import redact_text, redact_value

if TYPE_CHECKING:
    from lu_machinery.dispatcher.store import RefusalReason

SCHEMA_VERSION = 1
UNKNOWN_HOST_ID = "unknown"
_DISABLED_ENV = "LU_TELEMETRY_DISABLED"
_EVENTS_DIR_ENV = "LU_TELEMETRY_EVENTS_DIR"
_RUN_ID_ENV = "LU_RUN_ID"
_SESSION_ID_ENV = "LU_SESSION_ID"
_SOURCE_ENV = "LU_TELEMETRY_SOURCE"
_RECURSION_GUARD_ENV = "LU_TELEMETRY_EMITTING"
_logger = logging.getLogger(__name__)
_emitting = False


def current_run_id() -> str:
    """Return the current run id, minting and exporting one if absent."""
    return _current_or_new_env_id(_RUN_ID_ENV, "run")


def current_session_id() -> str:
    """Return the current telemetry session id, minting and exporting one if absent."""
    return _current_or_new_env_id(_SESSION_ID_ENV, "session")


def emit_event(
    event_type: str,
    payload: dict[str, Any],
    *,
    run_id: str | None = None,
) -> None:
    """Append one central telemetry event.

    Telemetry is best-effort observability. This function must never fail the
    caller, even on serialization errors, missing directories, permission
    errors, or accidental recursive emission.
    """
    global _emitting
    try:
        if os.environ.get(_DISABLED_ENV) == "1":
            return None
        if _emitting or os.environ.get(_RECURSION_GUARD_ENV) == "1":
            return None

        _emitting = True
        previous_guard = os.environ.get(_RECURSION_GUARD_ENV)
        os.environ[_RECURSION_GUARD_ENV] = "1"
        try:
            event = {
                "schema_version": SCHEMA_VERSION,
                "ts": datetime.now(UTC).isoformat(),
                "event_type": str(event_type),
                "run_id": str(run_id or current_run_id()),
                "session_id": current_session_id(),
                "source": os.environ.get(_SOURCE_ENV) or "local",
            }
            event.update(payload)
            event = redact_value(event)
            event["host_id"] = _emitter_host_id()

            path = _event_file()
            line = (
                json.dumps(event, ensure_ascii=False, default=str) + "\n"
            ).encode("utf-8")
            _write_line(path, line)
        finally:
            if previous_guard is None:
                os.environ.pop(_RECURSION_GUARD_ENV, None)
            else:
                os.environ[_RECURSION_GUARD_ENV] = previous_guard
            _emitting = False
    except Exception as exc:  # pragma: no cover - degraded mode only
        safe_exc = redact_text(str(exc)) or ""
        _logger.debug(
            "failed to emit telemetry event: %s: %s",
            type(exc).__name__,
            safe_exc,
        )
    return None


def valid_event_host_id(value: object) -> bool:
    return isinstance(value, str) and value != "local" and opaque_host_id(value)


def _emitter_host_id() -> str:
    """Use the protected host binding, else the Fleet launcher identity (``resolve_launcher_host_id``).

    A host binding without an ID falls back to the identity driver launchers and the Monitor already use, so a
    dispatcher, worker or service emits the same server ID as the session that started it. A placed run on the
    placement server exports its own server name (``hands_serve``) before anything there can emit.
    """
    try:
        if host_id := host_context.load_host_id():
            return host_id
    except host_context.HostContextError as exc:
        _logger.debug("telemetry host binding refused: %s", exc.code)
        return UNKNOWN_HOST_ID
    try:
        from lu_machinery.api.occupancy_local import resolve_launcher_host_id  # lazy-ok: occupancy imports emitters

        host_id = resolve_launcher_host_id()
    except Exception as exc:
        _logger.debug("telemetry host id unavailable: %s", type(exc).__name__)
        return UNKNOWN_HOST_ID
    return host_id if valid_event_host_id(host_id) else UNKNOWN_HOST_ID


def record_server(record: Mapping[str, Any]) -> str | None:
    """The server a dispatched task record ran on: its placement decision, else its ``server`` field."""
    placement = record.get("placement")
    server = placement.get("server") if isinstance(placement, Mapping) else None
    if server is None:
        server = record.get("server")
    return server if isinstance(server, str) else None


def run_host_id(record: Mapping[str, Any]) -> str | None:
    """The host ID of a task placed on a placement server, or None for a main run (its emitter is that server).

    A placed run's settlement and review events are written on main; they name the placement server they ran on.
    A server name that is no valid opaque ID reads as unknown, never as main.
    """
    from lu_machinery.dispatcher.placement import MAIN  # lazy-ok: placement imports dispatcher modules

    server = record_server(record)
    if server is None or server == MAIN:
        return None
    return server if valid_event_host_id(server) else UNKNOWN_HOST_ID


def _current_or_new_env_id(env_name: str, prefix: str) -> str:
    value = os.environ.get(env_name)
    if value:
        return value
    value = f"{prefix}_{uuid.uuid4().hex}"
    os.environ[env_name] = value
    return value


def _event_dir() -> Path:
    override = os.environ.get(_EVENTS_DIR_ENV)
    path = Path(override) if override else state_paths.telemetry_events_dir(state_root())
    path.mkdir(parents=True, exist_ok=True)
    return path


def _event_file(day: datetime | None = None) -> Path:
    if day is None:
        day = datetime.now(UTC)
    return _event_dir() / f"{day:%Y-%m-%d}.jsonl"


def _write_line(path: Path, line: bytes) -> None:
    fd = os.open(str(path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


# --- telemetry-event.v2: bounded, visibility-partitioned settlement events -------------------------------------
#
# A local JSONL format (not OTLP). Events live beside the task store that settled them, in
# ``<batch_state>/telemetry/events/{public,private}/YYYY-MM-DD.jsonl``; the v1 files directly under
# ``events/`` stay unread by v2 readers (they carry free fields such as ``cwd``).
#
# Isolation: each scope has its own segments, sub-cap, eviction and drop counters, so private writes never
# evict public segments or move public counters. Both scopes share the host free-space reserve; a private
# append additionally keeps back the space the public scope may still grow into, so a private append never
# turns a public append that would have fitted into a ``reserve`` drop.

EVENT_SCHEMA_V2 = "telemetry-event.v2"
COUNTERS_SCHEMA = "telemetry-counters.v1"
SETTLEMENT_EVENT = "task.settled"
REVIEW_EVENT = "review.round"
CI_EVENT = "ci.result"
MERGE_GROUP_EVENT = "merge_group.result"
# One pr.landed per merged PR, written once at merged closeout: its queue stays and PR CI attempts (#1752).
LANDING_EVENT = "pr.landed"
LANDING_KEY = ("repo", "pr")
# One ci.result per observed PR CI attempt: ``ci_result_event``'s join identity (plan of record row 3).
CI_RESULT_KEY = ("repo", "pr", "pr_head_sha", "run_id", "run_attempt")
EVENT_TYPES = frozenset({SETTLEMENT_EVENT, REVIEW_EVENT, CI_EVENT, MERGE_GROUP_EVENT, LANDING_EVENT})
PUBLIC = "public"
PRIVATE = "private"
SCOPES = (PUBLIC, PRIVATE)
DROP_REASONS = ("oversize", "invalid", "segment_full", "cap", "reserve", "write_error")
COUNTERS_FILE = "counters.json"
SEGMENT_NAME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl\Z")

_KIB = 1024
_MIB = 1024 * _KIB
_GIB = 1024 * _MIB
MAX_COUNTERS_BYTES = 4 * _KIB
_COUNTERS_MAX_DEPTH = 3

_LABEL_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}\Z")
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_TICKET_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/(?!\.{1,2}#)[A-Za-z0-9_.-]+#[1-9][0-9]{0,18}")
_SETTLE_CAUSE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The dispatcher's own codes in a record's error. A closed list: other text there can come from a provider.
_ERROR_CODES = frozenset({
    "changes_report_missing_or_invalid", "commit_missing", "exec_failed", "not_descendant", "orphaned_child_tasks",
    "outside_owned_paths", "paths_unverifiable", "placed_site_deps_invalid", "placement_commits_missing",
    "placement_landing_refused", "placement_sources_binding_invalid", "placement_sources_protocol_unproven",
    "placement_sources_read_transport", "placement_sources_read_unproven", "placement_start_unknown",
    "publication_unverifiable", "review_test_environment_stale", "review_test_environment_unavailable",
    "worker_memory_cap_oom",
})
ORCHESTRATOR_ORPHANED_CHILDREN = "orchestrator_orphaned_children"
_WATCHDOG_TIMEOUT_CODES = frozenset({"initial_response_timeout", "stdout_silence_timeout", "scope_runtime_max_timeout"})
_TIMEOUT_CODES = _WATCHDOG_TIMEOUT_CODES | {
    "process_deadline_timeout", "placed_provider_deadline_timeout", "admission_lock_timeout", "worktree_lock_timeout",
    PROVIDER_RETRY_DEADLINE_TIMEOUT, "startup_gate_timeout",
}
_WORKTREE_LOCK_WAIT = re.compile(r"worktree lock for .+ still held by another process after [0-9.e+-]+s")
_MAX_TRACE_RECORD_BYTES = 4 * 1024 * 1024
_RUN_NONCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_UTC_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\+00:00\Z")


@dataclass(frozen=True)
class EventLogLimits:
    """Bounds of the v2 event log (plan of record §3). Callers and tests pass their own; production uses defaults."""

    record_bytes: int = 4 * _KIB
    segment_bytes: int = 16 * _MIB
    scope_bytes: int = 192 * _MIB  # headroom above a month at the measured 4.7 MB daily peak (#3538)
    age_days: int = 30  # UTC dates including today
    reserve_fraction: float = 0.10
    reserve_floor_bytes: int = 5 * _GIB
    block_bytes: int = 4 * _KIB  # allocation granularity assumed when estimating what a write consumes
    slack_bytes: int = 64 * _KIB  # public growth not counted in segment bytes (counters, directory blocks)


DEFAULT_LIMITS = EventLogLimits()
_os_write = os.write  # the one append call; a test seam for short writes


@dataclass(frozen=True)
class DiskSpace:
    available: int
    total: int


DiskProbe = Callable[[Path], DiskSpace]


def disk_space(path: Path) -> DiskSpace:
    """Free space an unprivileged writer can use, and the filesystem size."""
    vfs = os.statvfs(path)
    return DiskSpace(available=vfs.f_bavail * vfs.f_frsize, total=vfs.f_blocks * vfs.f_frsize)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def events_root(batch_state: Path) -> Path:
    """``<batch_state>/telemetry/events``: the v2 scopes are its ``public`` and ``private`` children."""
    return state_paths.telemetry_events_in(batch_state)


def _int_in(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _hex_id(value: object, pattern: re.Pattern[str]) -> bool:
    """A W3C trace or span id: lowercase hex of the exact width, never all zeros (an invalid id per the spec)."""
    return isinstance(value, str) and bool(pattern.fullmatch(value)) and value.strip("0") != ""


def _link_ok(value: object, keys: frozenset[str]) -> bool:
    return (isinstance(value, dict) and set(value) == keys
            and all(_field_ok(name, value[name]) and value[name] is not None for name in keys))


def _field_ok(name: str, value: object) -> bool:
    if name == "schema":
        return value == EVENT_SCHEMA_V2
    if name == "event_type":
        return value in EVENT_TYPES
    if name in {"ts", "merged_at"} or (name in _SETTLEMENT_TIMES and value is not None):
        return _utc_ts(value)
    if name == "visibility":
        return value in SCOPES
    if name == "host_id":
        return valid_event_host_id(value)
    if name in {"task_id", "parent_task_id"} and value is not None:
        return isinstance(value, str) and bool(_TASK_ID.match(value))
    if name in {"run_nonce", "parent_run_nonce"} and value is not None:
        return isinstance(value, str) and bool(_RUN_NONCE.match(value))
    if name == "status":
        return isinstance(value, str) and value in _terminal_statuses()
    if value is None:
        return False  # a null optional member is the event schema's decision (validate_event), never a valid value
    if name == "ticket":
        return ticket_reference(value) is not None
    if name == "page":
        return page_reference(value) is not None
    if name == "never_started_reason":
        return isinstance(value, str) and value in _start_refusals()
    if name == "admission_class":
        return isinstance(value, str) and value in ADMISSION_CLASSES
    if name in {"agent", "model", "effort", "mode", "repo"}:
        return isinstance(value, str) and bool(_LABEL_VALUE.match(value))
    if name == "canonical_model":
        return isinstance(value, str) and value.startswith("claude-") and bool(_LABEL_VALUE.fullmatch(value))
    if name == "vendor_cost_usd":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 2**53
    if name == "context_window_tokens":
        return _int_in(value, 1, 2**31 - 1)
    if name == "claude_model_usage":
        return _claude_usage_ok(value)
    if name == "duration_s":
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value >= 0)
    if name in {"pr", "blamed_pr"}:
        return _int_in(value, 1, 2**31 - 1)
    if name in {"pinned_head", "reviewed_sha", "pr_head_sha", "tested_sha", "head_sha"}:
        return isinstance(value, str) and bool(_SHA.match(value))
    if name == "trace_id":
        return _hex_id(value, TRACE_ID)
    if name in {"span_id", "parent_span_id", "review_author_span_id"}:
        return _hex_id(value, SPAN_ID)
    if name == "review_round":
        return _int_in(value, 1, MAX_REVIEW_ROUND)
    if name == "verdict":
        return isinstance(value, str) and value in REVIEW_VERDICTS
    if name == "run_id":
        return _int_in(value, 1, 2**63 - 1)
    if name == "run_attempt":
        return _int_in(value, 1, MAX_RUN_ATTEMPT)
    if name == "failed_jobs":
        return _int_in(value, 0, MAX_JOBS)
    if name == "conclusion":
        return isinstance(value, str) and value in CI_CONCLUSIONS
    if name == "ci_binding":
        return isinstance(value, str) and value in CI_BINDINGS
    if name == "ownership":
        return isinstance(value, str) and value in OWNERSHIP_STATES
    if name == "attribution":
        return isinstance(value, str) and value in ATTRIBUTIONS
    if name == "receipt_state":
        return isinstance(value, str) and value in RECEIPT_STATES
    if name == "receipts":
        return (isinstance(value, list) and len(value) <= MAX_GROUP_LINKS
                and all(_link_ok(item, _RECEIPT_KEYS) for item in value))
    if name == "span_links":
        return (isinstance(value, list) and len(value) <= MAX_GROUP_LINKS
                and all(_link_ok(item, _SPAN_LINK_KEYS) for item in value))
    if name == "pr_source":
        return isinstance(value, str) and value in PR_SOURCES
    if name in {"delivery_prs", "opened_prs"}:  # a task that opened no PR records an empty ``opened_prs``
        return (isinstance(value, list) and (name == "opened_prs" or bool(value)) and len(value) <= MAX_GROUP_LINKS
                and len(set(value)) == len(value) and all(_int_in(item, 1, 2**31 - 1) for item in value))
    if name == "delivery_merges":
        return (isinstance(value, list) and 1 <= len(value) <= MAX_GROUP_LINKS
                and all(_link_ok(item, _DELIVERY_MERGE_KEYS) for item in value)
                and len({item["pr"] for item in value}) == len(value))
    if name in {"timeline_state", "ci_state"}:
        return isinstance(value, str) and value in LANDING_STATES
    if name == "queue_stays":
        return _bounded_list(value, _QUEUE_STAY_KEYS, _queue_stay_ok)
    if name == "ci_attempts":
        return _bounded_list(value, _CI_ATTEMPT_KEYS, _ci_attempt_ok)
    if name == "requested_task_id":
        return isinstance(value, str) and bool(_TASK_ID.match(value))
    if name == "settle_cause":
        return isinstance(value, str) and bool(_SETTLE_CAUSE.fullmatch(value))
    if name == "timeout_code":
        return isinstance(value, str) and value in _TIMEOUT_CODES
    if name == "codex_exec_rejection_reasons":
        from lu_machinery.dispatcher.providers.codex import EXEC_REJECTION_REASONS

        return (isinstance(value, list) and 1 <= len(value) <= len(EXEC_REJECTION_REASONS)
                and all(isinstance(item, str) and item in EXEC_REJECTION_REASONS for item in value)
                and len(set(value)) == len(value))
    if name == "delegated_children":
        return (isinstance(value, list) and 1 <= len(value) <= MAX_GROUP_LINKS and len(set(value)) == len(value)
                and all(isinstance(item, str) and _TASK_ID.match(item) for item in value))
    if name == "binding":
        return isinstance(value, str) and value in BINDINGS
    if name == "binding_reason":
        return isinstance(value, str) and value in BINDING_REASONS
    if name == "invalid_fields":
        return (isinstance(value, list) and len(value) <= len(_SETTLEMENT_OPTIONAL)
                and all(item in _SETTLEMENT_OPTIONAL for item in value))
    return False


def _pr_list_ok(value: object) -> bool:
    """A merge-group candidate's PR numbers: one or more distinct PR numbers, bounded like its other lists."""
    return (isinstance(value, list) and 1 <= len(value) <= MAX_GROUP_LINKS and len(set(value)) == len(value)
            and all(_int_in(item, 1, 2**31 - 1) for item in value))


def _utc_ts(value: object) -> bool:
    return isinstance(value, str) and bool(_UTC_TS.match(value)) and _parses(value)


def _bounded_list(value: object, keys: frozenset[str], item_ok: Callable[[Mapping[str, Any]], bool]) -> bool:
    return (isinstance(value, list) and len(value) <= MAX_GROUP_LINKS
            and all(isinstance(item, dict) and set(item) == keys and item_ok(item) for item in value))


def _queue_stay_ok(item: Mapping[str, Any]) -> bool:
    """A stay enters at a time and leaves at a later (or equal) one, or has not been seen leaving (null)."""
    left = item["left_at"]
    return _utc_ts(item["entered_at"]) and (left is None or _ordered(item["entered_at"], left))


def _ci_attempt_ok(item: Mapping[str, Any]) -> bool:
    done = item["completed_at"]
    return (_field_ok("head_sha", item["head_sha"]) and _int_in(item["run_id"], 1, 2**63 - 1)
            and _int_in(item["run_attempt"], 1, MAX_RUN_ATTEMPT) and _utc_ts(item["started_at"])
            and (done is None or _ordered(item["started_at"], done)))


def _ordered(start: str, end: object) -> bool:
    return _utc_ts(end) and datetime.fromisoformat(str(end)) >= datetime.fromisoformat(start)


def _parses(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


# W3C Trace Context: version-00 ``traceparent`` is ``00-<32 hex trace id>-<16 hex parent id>-<2 hex flags>``.
TRACEPARENT_ENV = "TRACEPARENT"
TRACE_ID = re.compile(r"[0-9a-f]{32}")
SPAN_ID = re.compile(r"[0-9a-f]{16}")
_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
MAX_REVIEW_ROUND = 99
MAX_RUN_ATTEMPT = 1000
MAX_JOBS = 1000
MAX_GROUP_LINKS = 12  # with both lists full, one merge-group event still fits the 4 KiB record bound
REVIEW_VERDICTS = frozenset({"APPROVED", "CHANGES_REQUESTED", "BLOCKED"})  # record_cf_verdict.NORMALIZED
CI_CONCLUSIONS = frozenset({"success", "failure", "cancelled", "timed_out", "skipped", "neutral", "action_required",
                            "stale", "startup_failure", "pending", "missing", "unknown"})
# exact: the run tested the PR head and its jobs are that attempt's; stale_head: it tested another head (a rebase or
# push since); ambiguous: its jobs are not provably that attempt's, or several runs match; missing: no run found.
CI_BINDINGS = frozenset({"exact", "stale_head", "ambiguous", "missing"})
# How a CI or merge-group event is bound to its PR and PR head (#1780), separate from ``ci_binding`` (run to tested
# commit). exact: the run itself names this PR (a merge-group run: its queue ref names it) and ran its head;
# by_head_sha: the run ran this PR head but does not name this PR alone (several PRs, or an unreadable list);
# unbound: no run is provably this PR head's (none, several, a CI Gate check with no Actions run id, another head),
# or no PR is known for a merge-group candidate, and ``binding_reason`` says why.
BINDINGS = frozenset({"exact", "by_head_sha", "unbound"})
BINDING_REASONS = frozenset({"no_run", "several_runs", "run_id_invalid", "run_head_invalid", "run_head_differs",
                             "candidate_pr_unknown"})
OWNERSHIP_STATES = frozenset({"single", "transferred", "unknown"})
ATTRIBUTIONS = frozenset({"pr", "candidate_only"})
# Where a settlement's ``pr`` came from: the dispatch request, the verified merged delivery, or the task's opened PR.
PR_SOURCES = frozenset({"dispatched", "merged_delivery", "opened"})
RECEIPT_STATES = frozenset({"recorded", "missing", "mismatch", "oversize"})
_RECEIPT_KEYS = frozenset({"pr", "head_sha"})
_DELIVERY_MERGE_KEYS = frozenset({"pr", "merged_at"})
_SPAN_LINK_KEYS = frozenset({"trace_id", "span_id", "pr", "head_sha"})
# recorded: read in full; missing: not read (a failed or refused read); oversize: more than MAX_GROUP_LINKS items.
LANDING_STATES = frozenset({"recorded", "missing", "oversize"})
_QUEUE_STAY_KEYS = frozenset({"entered_at", "left_at"})
_CI_ATTEMPT_KEYS = frozenset({"head_sha", "run_id", "run_attempt", "started_at", "completed_at"})

_COMMON_REQUIRED = ("schema", "event_type", "ts", "visibility")
# The run's stage times, in order: dispatch requested, slot admitted, provider running, provider exited, settled.
STAGE_TIMES = ("requested_at", "admitted_at", "running_at", "provider_exited_at", "finished_at")
DISPATCH_START_TIMES = ("requested_at", "worktree_reserved_at", "provider_started_at", "first_output_at")
_SETTLEMENT_TIMES = tuple(dict.fromkeys((*STAGE_TIMES, *DISPATCH_START_TIMES)))
CLAUDE_REQUEST_FIELDS = ("vendor_cost_usd", "claude_model_usage")
REFUSAL_FIELDS = ("refusal_reason", "refusal_stage", "refusal_retryable")
ADMISSION_CLASSES = frozenset({"deferred"})
_CLAUDE_MODEL_FIELDS = {
    "canonical_model": "canonicalModel",
    "vendor_cost_usd": "costUSD",
    "context_window_tokens": "contextWindow",
}
_CLAUDE_USAGE_MODEL_LIMIT = 8  # Leave room for the rest of the bounded settlement event.


def _claude_usage_ok(value: object) -> bool:
    return isinstance(value, list) and len(value) <= _CLAUDE_USAGE_MODEL_LIMIT and all(
        isinstance(row, dict)
        and row.keys() == {"main_thread", *_CLAUDE_MODEL_FIELDS}
        and isinstance(row["main_thread"], bool)
        and all(row[name] is None or _field_ok(name, row[name]) for name in _CLAUDE_MODEL_FIELDS)
        for row in value
    )


def _claude_request_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    usage = record.get("usage")
    if not isinstance(usage, dict):
        return {}
    cost = usage.get("total_cost_usd")
    models = usage.get("modelUsage")
    if cost == 0 and not models and usage.get("claude_usage_unknown_reason") == "unsuccessful_terminal_result":
        cost = None  # The crash result can contain a zeroed usage ledger.
    reported: list[dict[str, Any]] | None = None
    if isinstance(models, dict) and len(models) <= _CLAUDE_USAGE_MODEL_LIMIT:
        primary = record.get("resolved_model") if record.get("resolved_model_known") is True else None
        reported = []
        for raw_model, stats in models.items():
            if not isinstance(stats, dict) or not isinstance(raw_model, str):
                continue
            model = stats.get("canonicalModel", raw_model)
            row: dict[str, Any] = {"main_thread": isinstance(model, str) and model.split("[", 1)[0] == primary}
            for name, key in _CLAUDE_MODEL_FIELDS.items():
                value = stats.get(key)
                row[name] = value if _field_ok(name, value) else None
            reported.append(row)
    return {
        "vendor_cost_usd": cost if _field_ok("vendor_cost_usd", cost) else None,
        "claude_model_usage": reported,
    }
# ``parent_*``: the dispatching task's run (private scope only); ``delivery_prs``: the merged PRs the dispatcher
# verified as this run's delivery (#1752); ``opened_prs``: the PRs (any state) the task opened from its own branch
# (#1786). ``pr`` is the PR the task was dispatched for (``--pr``), else its verified delivery (``merged_delivery``
# when ``delivery_merge_sha`` is recorded, else ``opened`` for an open ``--pr-scope`` delivery), else the one PR
# it opened, and ``pr_source`` (``dispatched``, ``merged_delivery`` or ``opened``) says which; ``requested_task_id`` the id an admission refusal's caller asked for; ``delegated_children`` the
# live children an orchestrator turn handed on, and ``settle_cause`` the typed cause of the settlement (#1780).
# ``invalid_fields`` stays last.
_SETTLEMENT_OPTIONAL = ("never_started_reason", "admission_class", "agent", "model", "effort", "mode", "repo", "duration_s", "pr", "ticket",
                        "page", "pinned_head", "trace_id", "span_id", *_SETTLEMENT_TIMES, "parent_task_id", "parent_run_nonce",
                        "delivery_prs", "delivery_merges", "opened_prs", "pr_source", "requested_task_id", "delegated_children",
                        "settle_cause", "timeout_code", "codex_exec_rejection_reasons", "review_author_span_id",
                        *CLAUDE_REQUEST_FIELDS, *REFUSAL_FIELDS, "invalid_fields")
# Required and optional members of each event type. A required member is present and never null; an optional
# one may be absent or null.
_SCHEMAS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    SETTLEMENT_EVENT: (("task_id", "run_nonce", "status"), _SETTLEMENT_OPTIONAL),
    REVIEW_EVENT: (("task_id", "run_nonce", "repo", "pr", "reviewed_sha", "review_round", "verdict"),
                   ("parent_task_id", "parent_run_nonce", "trace_id", "span_id", "parent_span_id", "ticket", "page",
                    "review_author_span_id")),
    CI_EVENT: (("repo", "pr", "pr_head_sha", "ci_binding", "conclusion", "ownership"),
               ("tested_sha", "run_id", "run_attempt", "failed_jobs", "trace_id", "span_id", "span_links",
                "head_sha", "ticket", "page", "binding", "binding_reason")),
    MERGE_GROUP_EVENT: (("repo", "ci_binding", "conclusion", "attribution", "receipt_state"),
                        ("tested_sha", "run_id", "run_attempt", "blamed_pr", "failed_jobs", "receipts", "span_links",
                         "head_sha", "pr", "ticket", "page", "binding", "binding_reason")),
    LANDING_EVENT: (("repo", "pr", "head_sha", "merged_at", "timeline_state", "ci_state"),
                    ("queue_stays", "ci_attempts")),
}
# Settlement callers and tests read these names (Slice 2).
_REQUIRED_FIELDS = (*_COMMON_REQUIRED, *_SCHEMAS[SETTLEMENT_EVENT][0])
_COMMON_OPTIONAL = ("host_id",)
_OPTIONAL_FIELDS = _SETTLEMENT_OPTIONAL
ALLOWED_FIELDS = frozenset(name for required, optional in _SCHEMAS.values() for name in (*_COMMON_REQUIRED, *required,
                                                                                          *optional, *_COMMON_OPTIONAL))


def _terminal_statuses() -> frozenset[str]:
    from lu_machinery.dispatcher.store import TERMINAL  # lazy-ok: the dispatcher store imports this module lazily

    return TERMINAL


def _start_refusals() -> frozenset[str]:
    from lu_machinery.dispatcher.types import StartRefusal  # lazy-ok: keeps emit import-light

    return frozenset(StartRefusal)


def refusal_diagnostic(source: Mapping[str, Any]) -> RefusalReason | None:
    from lu_machinery.dispatcher.store import REFUSAL_REASONS_BY_CODE  # lazy-ok: the store emits settlements

    code = source.get("refusal_reason")
    if not isinstance(code, str) or (diagnostic := REFUSAL_REASONS_BY_CODE.get(code)) is None:
        return None
    if source.get("never_started_reason") == diagnostic.bucket and source.get("status") in ("failed", "rate_limited"):
        return diagnostic
    return None


def validate_event(event: object) -> str | None:
    """None for a well-formed v2 event, else a typed refusal: only allowlisted keys with bounded values pass."""
    if not isinstance(event, dict):
        return "not_object"
    if any(not isinstance(key, str) for key in event):
        return "unallowlisted_key"
    schema = _SCHEMAS.get(event["event_type"]) if isinstance(event.get("event_type"), str) else None
    if schema is None:
        if any(key not in ALLOWED_FIELDS for key in event):
            return "unallowlisted_key"
        return "missing_field" if "event_type" not in event else "bad_event_type"
    required = (*_COMMON_REQUIRED, *schema[0])
    optional = (*schema[1], *_COMMON_OPTIONAL)
    if any(key not in required and key not in optional for key in event):
        return "unallowlisted_key"
    if any(name not in event for name in required):
        return "missing_field"
    if event["event_type"] == SETTLEMENT_EVENT and event.get("agent") != "claude" and any(
        name in event for name in CLAUDE_REQUEST_FIELDS
    ):
        return "claude_request_wrong_agent"
    if any(name in event for name in REFUSAL_FIELDS):
        diagnostic = refusal_diagnostic(event)
        if (diagnostic is None or event.get("refusal_stage") != diagnostic.stage
                or event.get("refusal_retryable") is not diagnostic.retryable):
            return "bad_refusal_diagnostic"
    if event.get("admission_class") is not None and (
        event.get("never_started_reason") is None or event.get("status") not in ("failed", "rate_limited")
    ):
        return "bad_admission_class"
    for name, value in event.items():
        if name in REFUSAL_FIELDS:
            continue  # validated as one consistent diagnostic above
        check = _EVENT_FIELD_CHECKS.get((event["event_type"], name), partial(_field_ok, name))
        if not (name in optional if value is None else check(value)):
            return f"bad_{name}"  # null only for this event type's optional members
    if (event.get("binding") == "unbound") != (event.get("binding_reason") is not None):
        return "bad_binding_reason"  # an unbound event says why; a bound one gives no reason
    if (merges := event.get("delivery_merges")) and not {item["pr"] for item in merges}.issubset(
        event.get("delivery_prs") or ()
    ):
        return "bad_delivery_merges"
    return None


# A member whose shape depends on the event type: a merge-group candidate names a list of PRs, every other event one.
_EVENT_FIELD_CHECKS: dict[tuple[str, str], Callable[[object], bool]] = {(MERGE_GROUP_EVENT, "pr"): _pr_list_ok}


_PAGE_REF = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}/[a-z0-9][a-z0-9_-]{0,127}$")


def page_reference(value: object) -> str | None:
    """A bounded content page label ``<kind>/<slug>`` (e.g. ``bio/oleksa-dovbush``)."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if _PAGE_REF.fullmatch(cleaned) else None


def ticket_reference(value: object, *, repository: str | None = None) -> str | None:
    """A bounded GitHub issue reference or the explicit ``none`` marker."""
    if value == "none":
        return "none"
    if not isinstance(value, str):
        return None
    if value.startswith("#") and repository is not None:
        value = f"{repository}{value}"
    return value if len(value) <= 220 and _TICKET_REF.fullmatch(value) else None


def record_visibility(record: Mapping[str, Any], repos: Mapping[str, Any] | None = None) -> str:
    """``public`` only for a record bound to one registered public repository with no declared data class.

    A named ticket must also belong to a registered public repository, and an inherited ticket must come from
    a public record. Unknown visibility is private. ``repos`` defaults to the fleet registry.
    """
    if repos is None:
        try:
            repos = load_fleet_repos()
        except Exception:
            return PRIVATE
    raw_options = record.get("options")
    options: Mapping[str, Any] = raw_options if isinstance(raw_options, Mapping) else {}
    sources: tuple[Mapping[str, Any], ...] = (record, options)
    if record.get("ticket_source_private") is True or any(source.get("data_class") is not None for source in sources):
        return PRIVATE
    by_slug = {slug.lower(): key for key, repo in repos.items() for slug in repo.slugs if slug.isascii()}
    if (ticket := ticket_reference(record.get("ticket"))) not in (None, "none"):
        ticket_repo = by_slug.get(ticket.partition("#")[0].lower())
        if ticket_repo is None or repos[ticket_repo].authorized_visibility != PUBLIC:
            return PRIVATE
    keys: set[str] = set()
    for source in sources:
        value = source.get("repo")
        if value is not None:
            if not isinstance(value, str) or value not in repos:
                return PRIVATE
            keys.add(value)
        for field_name in ("repository", "repository_id"):
            slug = source.get(field_name)
            if slug is None:
                continue
            if not isinstance(slug, str) or not slug.isascii() or slug.strip().lower() not in by_slug:
                return PRIVATE
            keys.add(by_slug[slug.strip().lower()])
    if len(keys) != 1:
        return PRIVATE
    (key,) = keys
    return PUBLIC if repos[key].authorized_visibility == PUBLIC else PRIVATE


def load_fleet_repos() -> Mapping[str, Any]:
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos as load  # lazy-ok

    return load()


def settlement_event(record: Mapping[str, Any], *, now: datetime | None = None,
                     repos: Mapping[str, Any] | None = None,
                     public_children: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The allowlisted settlement event of one terminal task record, keyed by ``(task_id, run_nonce)``.

    Optional fields that fail validation are written as null and named in ``invalid_fields``. ``pr`` is the record's
    own ``pr`` (the PR it was dispatched for), else the PR of its verified merged delivery (``delivery_pr``) when that
    is in the record's own repository. ``delegated_children`` are the live children an orchestrator turn left running
    (``orphaned_child_tasks``; any other task's live children are no delegation); in the public scope they are
    cross-task linkage, so they are written only when every one is in ``public_children`` (children whose own records
    the caller proved public), else null. ``settle_cause`` is ``_settle_cause``. ``timeout_code`` is a closed
    code derived from the terminal record when it identifies a specific timeout.
    """
    when = now or _utcnow()
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA_V2,
        "event_type": SETTLEMENT_EVENT,
        "ts": when.astimezone(UTC).isoformat(timespec="microseconds"),
        "visibility": record_visibility(record, repos),
        "task_id": record.get("task_id"),
        "run_nonce": record.get("run_nonce"),
        "status": record.get("status"),
    }
    invalid: list[str] = []
    # Scope rule: a public event never carries cross-task linkage it cannot prove public, nor whether such linkage
    # was malformed (``invalid_fields``), so these members are null and never validated in the public scope.
    redacted = ({"parent_task_id", "parent_run_nonce", *(("trace_id",) if inherited_linkage(record) else ())}
                if event["visibility"] == PUBLIC else set())
    for name in _OPTIONAL_FIELDS[:-1]:
        if name in CLAUDE_REQUEST_FIELDS or name in REFUSAL_FIELDS or name == "delivery_merges":
            continue
        if name in redacted:
            event[name] = None
            continue
        value = record.get(name)
        if name == "admission_class":
            from lu_machinery.orchestration.dispatch_admission import is_admission_deferred  # lazy-ok

            if is_admission_deferred(record):
                event[name] = "deferred"
            continue
        if name == "pr":
            value, event["pr_source"] = _settled_pr(record, repos)
        if name == "pr_source":
            continue  # set with ``pr``: it names the source of a valid ``pr`` only
        if name == "pr" and isinstance(value, str) and value.isascii() and value.isdigit():
            value = int(value)
        if name == "settle_cause":
            value = _settle_cause(record)
        if name == "timeout_code":
            value = _settlement_timeout_code(record)
            if value is None:
                continue
        if name == "codex_exec_rejection_reasons" and (record.get("agent") != "codex" or value is None):
            continue
        if name == "review_author_span_id":
            value = (_review_author_span_id(record, event["visibility"])
                     if event["pr_source"] == "dispatched" else None)
        if name == "delegated_children":
            value = (record.get("orphaned_child_tasks") or None) if "orchestrator" in record else None
            if value is not None and event["visibility"] == PUBLIC and not (
                    isinstance(value, list) and all(isinstance(item, str) and item in public_children
                                                    for item in value)):
                event[name] = None  # not proven public: withheld, and (scope rule) never named as invalid
                continue
        if name in {"delivery_prs", "opened_prs"} and value is not None:
            value = _delivery_numbers(value, record.get("repo"), repos)
        if value is not None and not _field_ok(name, value):
            invalid.append(name)
            value = None
        event[name] = value
        if name == "pr" and value is None:
            event["pr_source"] = None
    if event.get("delivery_prs") and (merges := _delivery_merges(record)):
        event["delivery_merges"] = merges
    if invalid:
        event["invalid_fields"] = invalid
    if (diagnostic := refusal_diagnostic(record)) is not None:
        event.update(refusal_reason=diagnostic.value, refusal_stage=diagnostic.stage.value,
                     refusal_retryable=diagnostic.retryable)
    if record.get("agent") == "claude":
        event.update(_claude_request_fields(record))
    if (host_id := run_host_id(record)) is not None:
        event["host_id"] = host_id
    return event


def _settled_pr(record: Mapping[str, Any], repos: Mapping[str, Any] | None) -> tuple[object, str | None]:
    """A settlement's ``pr`` and its ``pr_source``: the PR the task was dispatched for, else the PR of its verified
    delivery (``merged_delivery`` when ``delivery_merge_sha`` is recorded, else ``opened`` for an open scoped PR),
    else the one PR it opened (``opened_prs``, whatever that PR's state). A delivery or opened PR in another
    repository is returned raw, so it fails validation (named invalid)."""
    if record.get("pr") is not None:
        return record.get("pr"), "dispatched"
    if record.get("delivery_pr") is not None:
        source = "merged_delivery" if record.get("delivery_merge_sha") else "opened"
        raw = [record.get("delivery_pr")]
    elif isinstance(opened := record.get("opened_prs"), list) and len(opened) == 1:
        source, raw = "opened", opened
    else:
        return None, None
    value = _delivery_numbers(raw, record.get("repo"), repos)
    return (value[0] if isinstance(value, list) and len(value) == 1 and isinstance(value[0], int) else value), source


def _settle_cause(record: Mapping[str, Any]) -> object:
    """The typed cause of a settlement: ``orchestrator_orphaned_children`` for an orchestrator turn that settled with
    live children (whatever its status), else the code of the dispatcher's typed ``no_deliverable_reason`` (the text
    before its first ``:``), else for a run that started and did not deliver ``_error_code``, else None. A code that
    is not a lowercase identifier fails validation (named invalid)."""
    if "orchestrator" in record and record.get("orphaned_child_tasks"):
        return ORCHESTRATOR_ORPHANED_CHILDREN
    reason = record.get("no_deliverable_reason")
    if reason is None:
        started = record.get("never_started_reason") is None
        return _error_code(record) if started and record.get("status") in _UNDELIVERED else None
    return reason.partition(":")[0] if isinstance(reason, str) else reason


_UNDELIVERED = ("failed", "crashed", "no_deliverable", "rate_limited")


def _error_code(record: Mapping[str, Any]) -> str | None:
    """The listed code at the start of the record's error, or None. The error of a run on a placement server is a
    chain of codes, whose last one says what went wrong."""
    error = record.get("error")
    if not isinstance(error, str):
        return None
    parts = [part.strip() for part in error.split(":")]
    chain = run_host_id(record) is not None and (parts[0].startswith("placement_") or parts[2:3] == ["hands_serve"])
    return next((part for part in (reversed(parts) if chain else parts[:1]) if part in _ERROR_CODES), None)


def _settlement_timeout_code(record: Mapping[str, Any]) -> str | None:
    """Use the dispatcher's terminal markers before dropping private diagnostics."""
    status = record.get("status")
    error = record.get("error")
    diagnostic = error if isinstance(error, str) else ""
    if diagnostic.startswith("orphaned_child_tasks: "):
        diagnostic = diagnostic.partition("; ")[2]
    # #2343 owns the startup hook's typed signal. An assistant reply cannot supply it.
    if record.get("timeout_code") == "startup_gate_timeout" and status in ("failed", "no_deliverable"):
        return "startup_gate_timeout"
    if status == "timeout":
        kill_reason = record.get("kill_reason")
        if isinstance(kill_reason, str) and kill_reason in _WATCHDOG_TIMEOUT_CODES:
            return kill_reason
        if kill_reason == "hard_timeout" or diagnostic == "process deadline exceeded":
            return "process_deadline_timeout"
        if diagnostic == "placed provider deadline exceeded":
            return "placed_provider_deadline_timeout"
        code = diagnostic.partition(" fired after ")[0]
        if code in {"initial_response_timeout", "stdout_silence_timeout"}:
            return code
        if diagnostic == "scope RuntimeMaxSec exceeded":
            return "scope_runtime_max_timeout"
    if status not in ("failed", "no_deliverable"):
        return None
    if record.get("agent") == "grok":
        provider_error = f"grok: {PROVIDER_RETRY_DEADLINE_TIMEOUT}"
        if (diagnostic in (PROVIDER_RETRY_DEADLINE_TIMEOUT, provider_error)
                or record.get("provider_terminal_error") == provider_error):
            return PROVIDER_RETRY_DEADLINE_TIMEOUT
    reason = record.get("never_started_reason")
    if reason == "admission_capacity":
        detail = diagnostic.removeprefix("admission_capacity: ").removeprefix("❌ ")
        if detail.startswith("dispatch admission lock unavailable: "):
            return "admission_lock_timeout"
    if reason == "setup_refusal":
        detail = diagnostic.removeprefix("setup_refusal: ")
        if detail == "dispatcher worktree attachment lock busy" or _WORKTREE_LOCK_WAIT.fullmatch(detail):
            return "worktree_lock_timeout"
    return None


def _delivery_numbers(value: object, repo: object, repos: Mapping[str, Any] | None) -> object:
    """The PR numbers of a record's ``delivery_prs`` (``owner/name#N``), sorted, when every entry names a PR of the
    record's own fleet repository; otherwise the raw value, which then fails validation (a foreign or malformed
    entry is never silently dropped from the denominator)."""
    if not isinstance(value, list) or not value:
        return value
    numbers = []
    for item in value:
        slug, _, number = item.rpartition("#") if isinstance(item, str) else ("", "", "")
        if not (number.isascii() and number.isdigit()) or fleet_repo_of(slug, repos)[0] != repo or repo is None:
            return value
        numbers.append(int(number))
    return sorted(set(numbers))


def _delivery_merges(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Keep verified timestamps for delivery refs already validated against this repository."""
    times = record.get("delivery_pr_merged_at")
    if not isinstance(times, Mapping):
        return []
    merges = {}
    for ref in record["delivery_prs"]:
        if not isinstance(ref, str) or not isinstance(raw := times.get(ref), str):
            continue
        at = raw.removesuffix("Z") + "+00:00" if raw.endswith("Z") else raw
        if _utc_ts(at):
            merges[int(ref.rpartition("#")[2])] = at
    return [{"pr": pr, "merged_at": merges[pr]} for pr in sorted(merges)]


def _blocks(size: int, limits: EventLogLimits) -> int:
    return -(-size // limits.block_bytes) * limits.block_bytes


def _reserve(space: DiskSpace, limits: EventLogLimits) -> int:
    return max(int(space.total * limits.reserve_fraction), limits.reserve_floor_bytes)


def _regular_size(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def segments(scope_dir: Path) -> list[tuple[str, Path, int]]:
    """``(day, path, size)`` of a scope's regular segment files, oldest first; anything else is ignored."""
    found = []
    try:
        entries = list(os.scandir(scope_dir))
    except FileNotFoundError:
        return []
    for entry in entries:
        match = SEGMENT_NAME.match(entry.name)
        if match and entry.is_file(follow_symlinks=False):
            found.append((match.group(1), Path(entry.path), entry.stat(follow_symlinks=False).st_size))
    return sorted(found)


def scope_bytes(scope_dir: Path) -> int:
    """Bytes of a scope's regular files (segments and counters): its footprint."""
    total = 0
    try:
        entries = list(os.scandir(scope_dir))
    except FileNotFoundError:
        return 0
    for entry in entries:
        if entry.is_file(follow_symlinks=False):
            total += entry.stat(follow_symlinks=False).st_size
    return total


def _admitted(root: Path, scope: str, cost: int, limits: EventLogLimits, disk: DiskProbe) -> bool:
    """Whether a write of ``cost`` bytes keeps the shared reserve; private writes also keep public headroom."""
    batch_state = root.parent.parent
    space: DiskSpace = disk(batch_state)
    need = _reserve(space, limits) + cost
    if scope == PRIVATE:
        public_used = scope_bytes(checked_scope_dir(batch_state, PUBLIC))
        need += max(0, limits.scope_bytes - public_used) + limits.slack_bytes
    return space.available >= need


def _open_dir(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _levels(scope_dir: Path) -> tuple[Path, Path, Path]:
    """``telemetry``, ``telemetry/events`` and the scope directory, top down below the batch state."""
    return scope_dir.parent.parent, scope_dir.parent, scope_dir


def checked_scope_dir(batch_state: Path, scope: str) -> Path:
    """The scope directory, refusing (``OSError``) a symlink or non-directory at any existing level below the batch
    state. Levels are checked top down, so no check resolves through an unchecked ancestor; a missing level ends
    the walk (nothing exists below it)."""
    scope_dir = state_paths.telemetry_scope_dir(batch_state, scope)
    for level in _levels(scope_dir):
        try:
            info = level.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"telemetry directory is not a plain directory: {level.name}")
    return scope_dir


def _ensure_dir(scope_dir: Path) -> None:
    """Create the telemetry levels one at a time, each only below a level already proven a plain directory."""
    for level in _levels(scope_dir):
        with contextlib.suppress(FileExistsError):
            level.mkdir(mode=0o700)
        if not stat.S_ISDIR(level.lstat().st_mode):
            raise OSError(f"telemetry directory is not a plain directory: {level.name}")


def _zero_counters() -> dict[str, Any]:
    return {"schema": COUNTERS_SCHEMA, "dropped": dict.fromkeys(DROP_REASONS, 0), "emit_errors": 0}


def _write_counters(path: Path, counters: dict[str, Any], fd: int | None = None) -> None:
    """Rewrite the counters in place (same file, same blocks): counting never allocates past its first write."""
    own = fd is None
    if fd is None:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("telemetry counters are not a regular file")
        data = json.dumps(counters, sort_keys=True, separators=(",", ":")).encode("ascii")
        os.pwrite(fd, data, 0)
        os.ftruncate(fd, len(data))
    finally:
        if own:
            os.close(fd)


def _read_counters(fd: int) -> dict[str, Any]:
    raw = os.pread(fd, MAX_COUNTERS_BYTES + 1, 0)
    if not raw:
        return _zero_counters()
    counters = parse_counters(raw)
    if counters is None:
        raise ValueError("telemetry counters damaged")
    return counters


def parse_counters(raw: bytes) -> dict[str, Any] | None:
    """The counters document, or None when it is damaged (never a silent zero)."""
    if len(raw) > MAX_COUNTERS_BYTES:
        return None
    try:
        data = json_depth.loads(raw.decode("ascii"), max_depth=_COUNTERS_MAX_DEPTH,
                                object_pairs_hook=unique_members)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema") != COUNTERS_SCHEMA or set(data) != {
            "schema", "dropped", "emit_errors"}:
        return None
    dropped, errors = data["dropped"], data["emit_errors"]
    if not isinstance(dropped, dict) or set(dropped) != set(DROP_REASONS):
        return None
    if any(not _count_ok(value) for value in (*dropped.values(), errors)):
        return None
    return data


def unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object hook refusing repeated member names: the decoder would silently keep only the last value."""
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("duplicate JSON object member")
    return members


def _count_ok(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _bump(scope_dir: Path, scope: str, *, reason: str | None, limits: EventLogLimits, disk: DiskProbe) -> None:
    """Count one drop (``reason``) or one emit error (``None``) in the scope's own counters, in place.

    A missing counters file is created only when the reserve admits it, so counting never spends reserve space;
    an uncountable drop is logged instead.
    """
    path = scope_dir / COUNTERS_FILE
    root = scope_dir.parent
    checked_scope_dir(root.parent.parent, scope)
    if _regular_size(path) is None:
        missing = sum(1 for level in (root.parent, root, scope_dir, path) if not level.exists())
        if not _admitted(root, scope, limits.block_bytes * missing, limits, disk):
            _logger.warning("telemetry %s drop not counted (reserve): %s", scope, reason or "emit_error")
            return
        _ensure_dir(scope_dir)
    with _ScopeLock(scope_dir):
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("telemetry counters are not a regular file")
            counters = _read_counters(fd)
            if reason is None:
                counters["emit_errors"] += 1
            else:
                counters["dropped"][reason] += 1
            _write_counters(path, counters, fd)
        finally:
            os.close(fd)


class _ScopeLock:
    """An exclusive ``flock`` on the scope directory itself (no lock file to allocate). Not reentrant."""

    def __init__(self, scope_dir: Path) -> None:
        self._dir = scope_dir
        self._fd: int | None = None

    def __enter__(self) -> None:
        import fcntl  # lazy-ok: POSIX only

        self._fd = _open_dir(self._dir)
        fcntl.flock(self._fd, fcntl.LOCK_EX)

    def __exit__(self, *_exc: object) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing releases the flock


def event_key(event: Mapping[str, Any], names: tuple[str, ...]) -> tuple[tuple[str, object], ...]:
    """The members ``names`` of ``event`` with their JSON types, so ``7``, ``7.0`` and ``true`` never compare equal;
    an absent member and a null one are the same (an optional member may be either)."""
    return tuple((type(event.get(name)).__name__, event.get(name)) for name in names)


def append_event(batch_state: Path, event: dict[str, Any], *, limits: EventLogLimits | None = None,
                 disk: DiskProbe | None = None, now: datetime | None = None,
                 unique_key: tuple[str, ...] | None = None) -> str:
    """Append one v2 event to its visibility scope; return ``written`` or the typed drop reason.

    With ``unique_key``, the event is written at most once: when the scope's retained log already holds an event
    of the same type whose ``event_key`` over those members is equal, nothing is written and the result is
    ``duplicate``. The check runs under the scope lock, so concurrent writers of one key write one line.

    Never raises: telemetry must not fail the settlement that emits it. An invalid event is dropped and counted
    in the private scope (it cannot be trusted to name its own scope).
    """
    limits = limits or DEFAULT_LIMITS
    disk = disk or disk_space
    root = events_root(batch_state)
    invalid = validate_event(event)
    scope = PRIVATE if invalid else event["visibility"]
    scope_dir = state_paths.telemetry_scope_dir(batch_state, scope)
    try:
        checked_scope_dir(batch_state, scope)
        if invalid:
            _bump(scope_dir, scope, reason="invalid", limits=limits, disk=disk)
            return "invalid"
        line = (json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        if len(line) > limits.record_bytes:
            _bump(scope_dir, scope, reason="oversize", limits=limits, disk=disk)
            return "oversize"
        day = (now or _utcnow()).astimezone(UTC)
        segment = scope_dir / f"{day:%Y-%m-%d}.jsonl"
        counters = scope_dir / COUNTERS_FILE
        new_files = sum(1 for path in (root.parent, root, scope_dir, segment, counters) if not path.exists())
        cost = _blocks(len(line) + 1, limits) + limits.block_bytes * new_files
        if not _admitted(root, scope, cost, limits, disk):
            _bump(scope_dir, scope, reason="reserve", limits=limits, disk=disk)
            return "reserve"
        _ensure_dir(scope_dir)
        with _ScopeLock(scope_dir):
            if unique_key is not None and _already_written(batch_state, event, unique_key, limits, day):
                return "duplicate"
            result = _append_locked(scope_dir, segment, day, line, limits)
            if result == "written" and _regular_size(counters) is None:
                _write_counters(counters, _zero_counters())  # admitted with this append: later drops count in place
        if result != "written":
            _bump(scope_dir, scope, reason=result, limits=limits, disk=disk)
        return result
    except Exception as exc:
        _logger.warning("telemetry %s event not written: %s", scope, type(exc).__name__)
        try:
            _bump(scope_dir, scope, reason=None, limits=limits, disk=disk)
        except Exception as count_exc:  # pragma: no cover - degraded mode only
            _logger.warning("telemetry %s emit error not counted: %s", scope, type(count_exc).__name__)
        return "error"


def _already_written(batch_state: Path, event: Mapping[str, Any], names: tuple[str, ...], limits: EventLogLimits,
                     day: datetime) -> bool:
    from lu_machinery.telemetry import reader  # lazy-ok: the reader imports this module

    keys = reader.event_keys(batch_state, event["visibility"], event["event_type"], names, limits=limits, today=day)
    return event_key(event, names) in keys


def _append_locked(scope_dir: Path, segment: Path, day: datetime, line: bytes, limits: EventLogLimits) -> str:
    oldest_kept = f"{day - timedelta(days=limits.age_days - 1):%Y-%m-%d}"
    present = []
    for name, path, size in segments(scope_dir):
        if name < oldest_kept:
            path.unlink(missing_ok=True)  # aged out
        else:
            present.append((name, path, size))
    today = segment.name[: -len(".jsonl")]
    current = next((size for name, _path, size in present if name == today), 0)
    if current + len(line) + 1 > limits.segment_bytes:
        return "segment_full"
    used = sum(size for _name, _path, size in present)
    for name, path, size in present:  # oldest first; never today's segment
        if used + len(line) + 1 <= limits.scope_bytes or name >= today:
            break
        path.unlink(missing_ok=True)
        used -= size
    if used + len(line) + 1 > limits.scope_bytes:
        return "cap"
    fd = os.open(segment, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("telemetry segment is not a regular file")
        size = info.st_size
        # A torn earlier append left a fragment: start this record on its own line so readers skip only that.
        data = line if size == 0 or os.pread(fd, 1, size - 1) == b"\n" else b"\n" + line
        try:
            written = _os_write(fd, data)
        except OSError:
            written = -1
        if written != len(data):
            os.ftruncate(fd, size)  # never leave this append's own fragment behind
            return "write_error"
    finally:
        os.close(fd)
    return "written"


def _public_children(record: Mapping[str, Any], batch_state: Path) -> frozenset[str]:
    """The ids among the record's live children (``orphaned_child_tasks``) whose own records, read from this task
    store, are public. An unreadable, missing or private child is left out (fail closed)."""
    children = record.get("orphaned_child_tasks")
    if "orchestrator" not in record or not isinstance(children, list) or record_visibility(record) != PUBLIC:
        return frozenset()
    from lu_machinery.dispatcher import store  # lazy-ok: the dispatcher store imports this module lazily

    public = set()
    for child in children:
        try:
            found = store.read(child, missing_ok=True, tasks_root=batch_state / "tasks") if isinstance(child, str) else None
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(found, dict) and found.get("task_id") == child and record_visibility(found) == PUBLIC:
            public.add(child)
    return frozenset(public)


# What building an export from a record can raise; ``otlp`` turns its own send failures into a result.
_EXPORT_ERRORS = (ImportError, OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError)
_suppress_otlp_export: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_suppress_otlp_export", default=False,
)


@contextlib.contextmanager
def without_otlp_export() -> Iterator[None]:
    """Suppress OTLP task-span export during a subsequent settlement event write."""
    token = _suppress_otlp_export.set(True)
    try:
        yield
    finally:
        _suppress_otlp_export.reset(token)


def emit_settlement(record: Mapping[str, Any], batch_state: Path) -> str:
    """Write the settlement event of a terminal task record into ``batch_state``'s event log. Never raises."""
    try:
        event = settlement_event(record, public_children=_public_children(record, batch_state))
    except Exception as exc:
        _logger.warning("telemetry settlement event not built: %s", type(exc).__name__)
        return "error"
    result = emit_v2(event, batch_state)
    if not _suppress_otlp_export.get():
        _export_task_spans(record)
    return result


def _export_task_spans(record: Mapping[str, Any]) -> None:
    """Export the settled task's OTLP trace spans, with its tool usage, when export is on; never raises."""
    try:
        from lu_machinery.telemetry import otlp  # lazy-ok: urllib and the log reader load only when export runs

        otlp.export_task(record, host_id=run_host_id(record) or _emitter_host_id())
    except _EXPORT_ERRORS as exc:
        _logger.debug("otlp task export failed: %s", type(exc).__name__)


# --- Trace identity (Slice 3) --------------------------------------------------------------------------------------
#
# A dispatch mints one W3C trace identity before anything of it exists; the hold, the record, both refusal paths and
# the supervisor carry it, and so does a provider launched straight from ``environment.child_env`` (a wrapper that
# rebuilds its own environment, such as the read-only AGY sandbox or a bound review's runtime, carries none:
# absent, never wrong; plan row 3 keeps provider spans local). A dispatch started inside a traced run joins that
# run's trace through the TRACEPARENT it inherited, which must be a valid version-00 traceparent: anything else
# refuses (fail closed).


def _new_hex(width: int) -> str:
    import secrets  # lazy-ok: only minting needs it

    while True:
        value = secrets.token_hex(width // 2)
        if value.strip("0"):
            return value


def mint_trace() -> dict[str, str]:
    """A fresh ``{trace_id, span_id}``: a new root trace with this dispatch as its span."""
    return {"trace_id": _new_hex(32), "span_id": _new_hex(16)}


def parse_traceparent(value: object) -> tuple[str, str]:
    """``(trace_id, parent span id)`` of a valid version-00 W3C traceparent; ``ValueError`` for anything else.

    Only version 00 with exactly its four lowercase-hex fields and non-zero ids passes: a future version, extra
    fields, uppercase hex, surrounding space and the all-zero ids the specification calls invalid all refuse.
    """
    match = _TRACEPARENT.fullmatch(value) if isinstance(value, str) else None
    if match is None or not _hex_id(match[1], TRACE_ID) or not _hex_id(match[2], SPAN_ID):
        raise ValueError("trace_context_invalid: TRACEPARENT is not a valid W3C version-00 traceparent")
    return match[1], match[2]


def join_inbound_trace(trace: dict[str, str], environ: Mapping[str, str]) -> None:
    """Join the trace an inherited ``TRACEPARENT`` names, in place; an invalid one raises ``ValueError``.

    The dispatch keeps its own new span id; the inherited span becomes its ``parent_span_id``. Without a
    ``TRACEPARENT`` the minted root trace stays. On refusal ``trace`` is unchanged, so the refusal carries it.
    """
    if TRACEPARENT_ENV not in environ:
        return
    trace_id, parent = parse_traceparent(environ[TRACEPARENT_ENV])
    trace.update(trace_id=trace_id, parent_span_id=parent)


def trace_of(record: Mapping[str, Any]) -> dict[str, str] | None:
    """The record's own valid ``{trace_id, span_id}``, or None when it has none or they are malformed."""
    trace_id, span_id = record.get("trace_id"), record.get("span_id")
    if _hex_id(trace_id, TRACE_ID) and _hex_id(span_id, SPAN_ID):
        return {"trace_id": str(trace_id), "span_id": str(span_id)}
    return None


def valid_span_id(value: object) -> bool:
    """True for a W3C span id: 16 lowercase hex digits, not all zero."""
    return _hex_id(value, SPAN_ID)


def traceparent(trace: Mapping[str, Any]) -> str:
    """The version-00 ``traceparent`` naming ``trace``'s span; ``ValueError`` when its ids are not valid."""
    valid = trace_of(trace)
    if valid is None:
        raise ValueError("trace_context_invalid: the task's trace identity is missing or malformed")
    return f"00-{valid['trace_id']}-{valid['span_id']}-01"


def check_traceparent(environ: Mapping[str, str], trace: Mapping[str, Any]) -> None:
    """Refuse (``ValueError``) unless ``environ``'s TRACEPARENT is valid and names exactly ``trace``'s span."""
    if parse_traceparent(environ.get(TRACEPARENT_ENV)) != (trace.get("trace_id"), trace.get("span_id")):
        raise ValueError("trace_context_invalid: TRACEPARENT does not name this task's trace span")


# --- Review-round, CI and merge-group events -----------------------------------------------------------------------
#
# Scope rule: an event in the public scope never carries cross-task linkage it cannot prove public. A record that
# names a parent (it joined an inherited trace) keeps its parent ids and trace id out of public events; they stay on
# the record and in private events. Join rule: every identity is matched exactly, never by PR number alone.


_PARENT_FIELDS = ("parent_task_id", "parent_run_nonce", "parent_span_id")


def inherited_linkage(source: Mapping[str, Any]) -> bool:
    """True unless ``source`` (a task record) proves its trace is its own root trace.

    Any parent field on the record or on its ``options`` copy (the dispatcher persists the trace in both) means the
    trace id may be another, possibly private, task's. A record whose trace fields are not one valid pair proves
    nothing either (fail closed).
    """
    raw = source.get("options")
    options: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return trace_of(source) is None or any(copy.get(name) is not None for copy in (source, options)
                                           for name in _PARENT_FIELDS)


def public_trace_of(source: Mapping[str, Any], repos: Mapping[str, Any] | None = None) -> dict[str, str] | None:
    """The record's own trace when it may appear in a public event: the record is itself public (registry
    classification, no data class) and its trace is its own root trace. None otherwise."""
    if inherited_linkage(source) or record_visibility(source, repos) != PUBLIC:
        return None
    return trace_of(source)


def _now_ts(now: datetime | None) -> str:
    return (now or _utcnow()).astimezone(UTC).isoformat(timespec="microseconds")


def _valid_or_none(name: str, value: object) -> object:
    return value if value is not None and _field_ok(name, value) else None


def _review_author_span_id(record: Mapping[str, Any], visibility: str) -> object:
    """Project the dispatcher's verified author span without publishing its task id, trace id or nonce."""
    link = record.get("review_author_span")
    if (record.get("mode") == "read-only" and isinstance(link, Mapping) and link.get("repo") is not None
            and link["repo"] == record.get("repo") and (visibility != PUBLIC or link.get("public") is True)):
        return _valid_or_none("review_author_span_id", link.get("span_id"))
    return None


def review_round_event(record: Mapping[str, Any], *, pr: int, reviewed_sha: str, review_round: int, verdict: str,
                       now: datetime | None = None, repos: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The ``review.round`` event of one recorded verdict, bound to its review run and that run's trace.

    It names ``(parent_task_id, parent_run_nonce, reviewed_sha, review_round)``: the task whose change was reviewed,
    when the review record names it, the exact head and the round. In the public scope the parent ids and an
    inherited trace id are null (scope rule above). Optional members that fail their contract are null; required
    ones that fail make the event invalid, which the log drops and counts.
    """
    visibility = record_visibility(record, repos)
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA_V2, "event_type": REVIEW_EVENT, "ts": _now_ts(now), "visibility": visibility,
        "task_id": record.get("task_id"), "run_nonce": record.get("run_nonce"), "repo": record.get("repo"), "pr": pr,
        "reviewed_sha": reviewed_sha, "review_round": review_round, "verdict": verdict,
        "ticket": ticket_reference(record.get("ticket")),
        "page": page_reference(record.get("page")),
    }
    private = visibility != PUBLIC
    for name in _PARENT_FIELDS:
        event[name] = _valid_or_none(name, record.get(name)) if private else None
    trace = trace_of(record)
    event["span_id"] = trace["span_id"] if trace else None
    event["trace_id"] = trace["trace_id"] if trace and (private or not inherited_linkage(record)) else None
    event["review_author_span_id"] = _review_author_span_id(record, visibility)
    if (host_id := run_host_id(record)) is not None:
        event["host_id"] = host_id
    return event


_RUN_STATUSES_PENDING = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
# Without bound evidence only these run-state facts are published; success and failure need an exact binding.
_UNBOUND_CONCLUSIONS = frozenset({"pending", "cancelled"})


def _run_conclusion(run: Mapping[str, Any], *, bound: bool) -> str:
    """The run's own conclusion for its current attempt: ``pending`` while a recognized status runs, the completed
    conclusion when the attempt's evidence is bound, and only a cancellation or ``pending`` when it is not;
    anything malformed or unproven is ``unknown``."""
    status = run.get("status")
    if isinstance(status, str) and status in _RUN_STATUSES_PENDING:
        value = "pending"
    elif status == "completed":
        raw = run.get("conclusion")
        value = raw if isinstance(raw, str) and raw in CI_CONCLUSIONS - {"pending", "missing", "unknown"} else "unknown"
    else:
        value = "unknown"
    return value if bound or value in _UNBOUND_CONCLUSIONS else "unknown"


_JOB_CONCLUSIONS = frozenset({"success", "failure", "neutral", "cancelled", "skipped", "timed_out", "action_required",
                              "startup_failure", "stale"})


def attempt_jobs_bound(run: Mapping[str, Any], jobs: object, read_attempt: int | None) -> bool:
    """True when every job is provably the run's own current attempt's.

    ``read_attempt`` is the attempt the caller read ``jobs`` for with GitHub's attempt-specific endpoint (its
    provenance), or None for jobs of unknown provenance. With provenance it must be the run's current attempt and a
    job may omit ``run_attempt`` (the endpoint names the attempt), but a job naming another attempt refuses;
    without it every job must name the attempt. Each job names the run's id and head commit. A rerun's earlier
    attempt, another run's jobs, a job of another head, or an empty, oversized or unreadable list never bind.
    """
    run_id, attempt, head = run.get("id"), run.get("run_attempt"), run.get("head_sha")
    if not (_int_in(run_id, 1, 2**63 - 1) and _int_in(attempt, 1, MAX_RUN_ATTEMPT) and _field_ok("head_sha", head)):
        return False
    if read_attempt is not None and (type(read_attempt) is not int or read_attempt != attempt):
        return False

    def own(job: object) -> bool:
        if not (isinstance(job, Mapping) and type(job.get("run_id")) is int and job["run_id"] == run_id
                and isinstance(job.get("head_sha"), str) and job["head_sha"] == head):
            return False
        if "run_attempt" not in job:
            return read_attempt is not None
        return type(job["run_attempt"]) is int and job["run_attempt"] == attempt

    return isinstance(jobs, list) and bool(jobs) and len(jobs) <= MAX_JOBS and all(own(job) for job in jobs)


def _failed_jobs(jobs: Sequence[Mapping[str, Any]]) -> int | None:
    """Failed jobs of a bound attempt; None (no count) when any job conclusion is malformed. A null conclusion is a
    job still running."""
    conclusions = [job.get("conclusion") for job in jobs]
    if any(value is not None and not (isinstance(value, str) and value in _JOB_CONCLUSIONS) for value in conclusions):
        return None
    return sum(1 for value in conclusions if value in {"failure", "timed_out", "startup_failure"})


def _eligible_owners(owners: Sequence[Mapping[str, Any]], pr: int, head_sha: str, visibility: str,
                     repos: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The owners recorded for exactly ``(pr, head_sha)`` that this scope may name, as their ``{trace_id, span_id}``.

    An owner is one task record carrying ``pr`` and ``head_sha`` (the head it owned). An owner of another PR or
    another head is never relabelled as this head's. In the public scope only owners that ``public_trace_of``
    proves public with their own root trace count, so a private owner is neither linked nor counted.
    """
    eligible = []
    for owner in owners:
        if not (isinstance(owner, Mapping) and _int_in(owner.get("pr"), 1, 2**31 - 1) and owner["pr"] == pr
                and isinstance(owner.get("head_sha"), str) and owner["head_sha"] == head_sha):
            continue  # a malformed identifier (7.0, true) is no owner, never an equal one
        trace = trace_of(owner) if visibility != PUBLIC else public_trace_of(owner, repos)
        eligible.append({"trace": trace, "ticket": ticket_reference(owner.get("ticket"))})
    return eligible if visibility != PUBLIC else [item for item in eligible if item["trace"] is not None]


def _owned_page(owners: Sequence[Mapping[str, Any]], pr: int, visibility: str,
                repos: Mapping[str, Any] | None) -> str | None:
    """The one content page named by the tasks that wrote a PR's head (the caller found them by the head itself).

    A page is a label, not linkage: it needs an owner this scope may name and whose record names no other PR, but
    neither its trace (a public event withholds the one a dispatched task inherits) nor a recorded PR and head,
    which a task that opens its own PR has only once it settles. Owners of different pages name none.
    """
    pages = set()
    for owner in owners:
        if not isinstance(owner, Mapping) or (visibility == PUBLIC and record_visibility(owner, repos) != PUBLIC):
            continue
        refs = [ref for name in ("delivery_prs", "opened_prs") if isinstance(raw := owner.get(name), list) for ref in raw]
        numbers = _delivery_numbers(refs, owner.get("repo"), repos)
        known = [owner.get("pr"), *(numbers if isinstance(numbers, list) else [])]
        if pr in known or known == [None]:
            pages.add(page_reference(owner.get("page")))
    pages.discard(None)
    return pages.pop() if len(pages) == 1 else None


def _owner_links(owners: Sequence[Mapping[str, Any]], pr: int, head_sha: str, visibility: str,
                 repos: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [{**item["trace"], "pr": pr, "head_sha": head_sha}
            for item in _eligible_owners(owners, pr, head_sha, visibility, repos) if item["trace"] is not None]


def ci_result_event(*, repo: str, visibility: str, pr: int, pr_head_sha: str, runs: Sequence[Mapping[str, Any]],
                    tested_sha: str | None, jobs: object, jobs_attempt: int | None,
                    owners: Sequence[Mapping[str, Any]], now: datetime | None = None,
                    repos: Mapping[str, Any] | None = None, run_names_pr: bool | None = None) -> dict[str, Any]:
    """The ``ci.result`` event joining a PR head to its CI run by ``(repo, pr_head_sha, tested_sha, run_id,
    run_attempt)``.

    ``runs`` are the PR workflow's runs found for the PR; a run's ``head_sha`` is the PR head it ran for.
    ``tested_sha`` is the commit that attempt checked out (a pull-request run tests GitHub's merge commit, not the
    head), from attempt-bound checkout evidence, or None when the caller has none. ``jobs`` are that attempt's own
    jobs, read for ``jobs_attempt`` (``attempt_jobs_bound``); ``owners`` the task records that owned PR heads.
    ``run_names_pr`` is whether the run's own ``pull_requests[]`` names this PR alone (None: it cannot tell).

    ``ci_binding`` (run to tested commit): no run is ``missing``; several runs, a malformed run id or a malformed
    head are ``ambiguous``; a run for another valid head (a rebase or push since) is ``stale_head``; unbound jobs or
    no tested commit are ``ambiguous``; only a run for this head with its attempt's jobs and a tested commit is
    ``exact``. ``binding`` (event to PR head, ``BINDINGS``): a run for this head is ``exact`` when it names this PR
    alone, else ``by_head_sha``; anything else is ``unbound`` with its ``binding_reason``. Success and failure are
    published only for ``ci_binding`` ``exact``; otherwise only a cancellation or ``pending`` stays visible, else
    ``unknown`` or ``missing``. One eligible owner of this exact head binds the event to its span; several (an ownership transfer)
    are span links instead; none is ``unknown``. ``ticket`` is the one ticket every eligible owner names, else null;
    ``page`` see ``_owned_page``.
    """
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA_V2, "event_type": CI_EVENT, "ts": _now_ts(now), "visibility": visibility,
        "repo": repo, "pr": pr, "pr_head_sha": pr_head_sha, "head_sha": _valid_or_none("head_sha", pr_head_sha),
    }
    run = runs[0] if len(runs) == 1 and isinstance(runs[0], Mapping) else None
    if not runs:
        event.update(ci_binding="missing", conclusion="missing", binding="unbound", binding_reason="no_run")
    elif run is None or not _int_in(run.get("id"), 1, 2**63 - 1):
        reason = "several_runs" if len(runs) > 1 else "run_id_invalid"
        event.update(ci_binding="ambiguous", conclusion="unknown", binding="unbound", binding_reason=reason)
    else:
        event.update(run_id=run["id"], run_attempt=_valid_or_none("run_attempt", run.get("run_attempt")),
                     tested_sha=_valid_or_none("tested_sha", tested_sha))
        head = run.get("head_sha")
        if not _field_ok("head_sha", head):
            event.update(ci_binding="ambiguous", conclusion="unknown", binding="unbound",
                         binding_reason="run_head_invalid")
        elif head != pr_head_sha:
            event.update(ci_binding="stale_head", conclusion="unknown", binding="unbound",
                         binding_reason="run_head_differs")
        else:
            bound = attempt_jobs_bound(run, jobs, jobs_attempt) and event["tested_sha"] is not None
            event.update(ci_binding="exact" if bound else "ambiguous", conclusion=_run_conclusion(run, bound=bound),
                         binding="exact" if run_names_pr is True else "by_head_sha", binding_reason=None)
            if bound and isinstance(jobs, list):
                event["failed_jobs"] = _failed_jobs(jobs)
    owned = _eligible_owners(owners, pr, pr_head_sha, visibility, repos)
    links = _owner_links(owners, pr, pr_head_sha, visibility, repos)
    if len(owned) == 1 and len(links) == 1:
        event.update(ownership="single", trace_id=links[0]["trace_id"], span_id=links[0]["span_id"])
    elif len(owned) > 1:
        event.update(ownership="transferred", span_links=links[:MAX_GROUP_LINKS])
    else:
        event["ownership"] = "unknown"
    event.update(ticket=_one_ticket(owned), page=_owned_page(owners, pr, visibility, repos))
    return event


def _one_ticket(owned: Sequence[Mapping[str, Any]]) -> str | None:
    """The ticket all eligible owners name, when they name exactly one (an unticketed owner adds nothing)."""
    tickets = {item["ticket"] for item in owned if item.get("ticket") is not None}
    return next(iter(tickets)) if len(tickets) == 1 else None


def merge_group_event(*, repo: str, visibility: str, run: Mapping[str, Any], jobs: object, jobs_attempt: int | None,
                      receipt: Mapping[str, Any] | None, owners: Sequence[Mapping[str, Any]] = (),
                      now: datetime | None = None, repos: Mapping[str, Any] | None = None,
                      pr: int | None = None, head_sha: str | None = None) -> dict[str, Any]:
    """The ``merge_group.result`` event of one merge-group run attempt.

    ``receipt`` is the explicit record ``{tested_sha, entries: [{pr, head_sha}, ...]}`` binding each constituent PR
    head to the candidate commit; it counts only when its ``tested_sha`` is the run's own head commit (else
    ``mismatch``). Span links come only from it, for owners of exactly a receipt entry's ``(pr, head_sha)``. A
    failure is pinned on a PR (``attribution: "pr"``) only when that receipt names exactly one constituent and the
    attempt's own jobs read it; any other failure stays ``candidate_only`` and blames no PR. The conclusion follows
    ``ci_result_event``'s rule: success and failure only with the attempt's bound jobs.

    ``pr`` and ``head_sha`` are the PR whose merge-queue ref the run tested and that PR's head, as the caller observed
    them; they bind the event (``binding: "exact"``, ``pr`` as a one-item list, ``ticket`` from that head's eligible
    owners, ``page`` from ``_owned_page``). Without a valid pair the event is ``unbound`` (``candidate_pr_unknown``). They bind the event to a PR,
    never membership: ``receipts`` alone prove which PRs a candidate held.
    """
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA_V2, "event_type": MERGE_GROUP_EVENT, "ts": _now_ts(now), "visibility": visibility,
        "repo": repo, "tested_sha": _valid_or_none("tested_sha", run.get("head_sha")),
        "run_id": _valid_or_none("run_id", run.get("id")), "run_attempt": _valid_or_none("run_attempt", run.get("run_attempt")),
    }
    bound = attempt_jobs_bound(run, jobs, jobs_attempt)  # False for a malformed run id, attempt or head
    event.update(ci_binding="exact" if bound else "ambiguous", conclusion=_run_conclusion(run, bound=bound))
    if bound and isinstance(jobs, list):
        event["failed_jobs"] = _failed_jobs(jobs)
    entries: list[dict[str, Any]] | None = None
    state = "missing"
    raw = receipt.get("entries") if isinstance(receipt, Mapping) else None
    if isinstance(receipt, Mapping) and (event["tested_sha"] is None or receipt.get("tested_sha") != event["tested_sha"]):
        state = "mismatch"
    elif isinstance(raw, list) and raw:
        entries = [{"pr": item.get("pr"), "head_sha": item.get("head_sha")} for item in raw
                   if isinstance(item, Mapping) and set(item) == _RECEIPT_KEYS]
        pairs = {(item["pr"], item["head_sha"]) for item in entries if _link_ok(item, _RECEIPT_KEYS)}
        if len(entries) != len(raw) or len(pairs) != len(entries) or len({pr for pr, _ in pairs}) != len(pairs):
            entries = None  # malformed, repeated or conflicting entries prove no membership
        elif len(entries) > MAX_GROUP_LINKS:
            entries, state = None, "oversize"
        else:
            state = "recorded"
    if entries is None:
        event.update(receipt_state=state, receipts=None, span_links=None)
    else:
        links = [link for item in entries
                 for link in _owner_links(owners, item["pr"], item["head_sha"], visibility, repos)]
        event.update(receipt_state=state, receipts=entries, span_links=links[:MAX_GROUP_LINKS])
    if bound and entries is not None and len(entries) == 1 and event["conclusion"] == "failure":
        event.update(attribution="pr", blamed_pr=entries[0]["pr"])
    else:
        event.update(attribution="candidate_only", blamed_pr=None)
    if isinstance(pr, int) and _int_in(pr, 1, 2**31 - 1) and isinstance(head_sha, str) and _field_ok("head_sha", head_sha):
        event.update(pr=[pr], head_sha=head_sha, binding="exact", binding_reason=None,
                     ticket=_one_ticket(_eligible_owners(owners, pr, head_sha, visibility, repos)),
                     page=_owned_page(owners, pr, visibility, repos))
    else:
        event.update(pr=None, head_sha=None, binding="unbound", binding_reason="candidate_pr_unknown", ticket=None,
                     page=None)
    return event


def github_ts(value: object) -> str | None:
    """A GitHub ``...Z`` (or offset) timestamp as this log's ``+00:00`` form, or None when it is not one."""
    if not isinstance(value, str) or not value.isascii():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


_QUEUE_ENTER = "added_to_merge_queue"
_QUEUE_EXITS = frozenset({"removed_from_merge_queue", "merged"})


def queue_stays(timeline: object) -> tuple[str, list[dict[str, Any]] | None]:
    """``(state, stays)`` from a PR's complete issue timeline (GitHub REST ``issues/{n}/timeline``).

    Each stay runs from an ``added_to_merge_queue`` edge to the first later ``removed_from_merge_queue`` or
    ``merged`` edge; a repeated entry while a stay is open and an exit with no open stay are duplicate edges and add
    nothing; edges in the same second keep the timeline's own order. A stay with no exit keeps ``left_at`` null (still queued, or the exit was not recorded). An unreadable
    timeline, an item that is not an event, or a queue edge without a valid time is ``missing`` (no stays: unknown,
    never zero queue time).
    """
    if not isinstance(timeline, list):
        return "missing", None
    edges = []
    for index, item in enumerate(timeline):
        kind = item.get("event") if isinstance(item, Mapping) else None
        if not isinstance(kind, str):
            return "missing", None  # an item that is not a timeline event could hide a queue edge: unknown
        if kind != _QUEUE_ENTER and kind not in _QUEUE_EXITS:
            continue
        when = github_ts(item.get("created_at"))
        if when is None:
            return "missing", None
        edges.append((datetime.fromisoformat(when), index, when, kind))
    stays: list[dict[str, Any]] = []
    open_at: str | None = None
    for _moment, _index, when, kind in sorted(edges):  # equal times keep GitHub's timeline order
        if kind == _QUEUE_ENTER:
            open_at = open_at or when
        elif open_at is not None:
            stays.append({"entered_at": open_at, "left_at": when})
            open_at = None
    if open_at is not None:
        stays.append({"entered_at": open_at, "left_at": None})
    if len(stays) > MAX_GROUP_LINKS:
        return "oversize", None
    return "recorded", stays


def ci_attempts(attempts: object) -> tuple[str, list[dict[str, Any]] | None]:
    """``(state, attempts)`` from the PR CI workflow's run attempts (GitHub Actions run or attempt payloads).

    Each attempt is keyed by ``(run_id, run_attempt)`` (an identical repeated read adds nothing; a conflicting one is
    ``missing``) and starts at its own
    ``run_started_at``, so a rerun never inherits its first attempt's times; it ends at ``updated_at`` once its
    status is ``completed``, else null. ``None`` (not read) or any malformed attempt is ``missing``. More attempts
    than one event may carry are first reduced to those that add CI time (``_without_covered``).
    """
    if not isinstance(attempts, list):
        return "missing", None
    found: dict[tuple[int, int], dict[str, Any]] = {}
    for run in attempts:
        if not isinstance(run, Mapping):
            return "missing", None
        item: dict[str, Any] = {"head_sha": run.get("head_sha"), "run_id": run.get("id"),
                                "run_attempt": run.get("run_attempt"),
                                "started_at": github_ts(run.get("run_started_at")),
                                "completed_at": github_ts(run.get("updated_at")) if run.get("status") == "completed"
                                else None}
        key = (item["run_id"], item["run_attempt"])
        if not _ci_attempt_ok(item) or found.get(key, item) != item:
            return "missing", None  # malformed, or one attempt read twice with different contents: unknown
        found[key] = item
    kept = list(found.values()) if len(found) <= MAX_GROUP_LINKS else _without_covered(found.values())
    if len(kept) > MAX_GROUP_LINKS:
        return "oversize", None
    return "recorded", sorted(kept, key=lambda item: (item["started_at"], item["run_id"], item["run_attempt"]))


def _without_covered(attempts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """``attempts`` without those that add no CI time: other attempts of the same head cover them end to end.

    A repository with several required workflows runs them side by side on every head. The covered time of each head
    stays exactly the same, and every head keeps an attempt. An attempt with no end is kept and covers nothing.
    """
    def length(item: Mapping[str, Any]) -> float:
        return (datetime.fromisoformat(item["completed_at"] or item["started_at"])
                - datetime.fromisoformat(item["started_at"])).total_seconds()

    kept = list(attempts)
    for item in sorted(kept, key=length):
        if item["completed_at"] is None:
            continue
        reach: str | None = None  # how far the others cover without a gap; same-form UTC texts compare as times
        for start, end in sorted((other["started_at"], other["completed_at"]) for other in kept
                                 if other is not item and other["head_sha"] == item["head_sha"]
                                 and other["completed_at"] is not None):
            if start <= (reach or item["started_at"]) <= end:
                reach = end
        if reach is not None and reach >= item["completed_at"]:
            kept = [other for other in kept if other is not item]
    return kept


def pr_landed_event(*, repo: str, visibility: str, pr: int, head_sha: str, merged_at: str, timeline: object,
                    attempts: object, now: datetime | None = None) -> dict[str, Any]:
    """The ``pr.landed`` event of one merged PR: its final verified head, merge time, queue stays and PR CI
    attempts (``queue_stays`` and ``ci_attempts``). Written once per ``(repo, pr)`` (``LANDING_KEY``)."""
    timeline_state, stays = queue_stays(timeline)
    ci_state, runs = ci_attempts(attempts)
    return {"schema": EVENT_SCHEMA_V2, "event_type": LANDING_EVENT, "ts": _now_ts(now), "visibility": visibility,
            "repo": repo, "pr": pr, "head_sha": head_sha, "merged_at": github_ts(merged_at),
            "timeline_state": timeline_state, "queue_stays": stays, "ci_state": ci_state, "ci_attempts": runs}


def task_trace_refusal(record: Mapping[str, Any], options: object, environ: Mapping[str, str]) -> str | None:
    """Why a supervisor must not launch this task's provider, or None (one check before every launch path).

    The record's trace and the options' copy (which ``child_env`` turns into the provider's TRACEPARENT) must agree:
    both absent (a task dispatched before traces existed) or both the same valid pair. Partial, malformed or
    conflicting identity refuses. A TRACEPARENT in ``environ`` must name exactly that span, and a task with no
    identity carries none; an absent one passes on no context (absent, never wrong).
    """
    copies = (record, options if isinstance(options, Mapping) else {})
    present = [any(name in copy for name in ("trace_id", "span_id")) for copy in copies]
    pairs = [trace_of(copy) for copy in copies]
    if any(present) and (not all(present) or None in pairs or pairs[0] != pairs[1]):
        return "trace_context_invalid: the task's trace identity is partial, malformed or inconsistent"
    if TRACEPARENT_ENV not in environ:
        return None
    if not any(present):
        return "trace_context_invalid: TRACEPARENT set for a task with no trace identity"
    try:
        check_traceparent(environ, record)
    except ValueError as exc:
        return str(exc)
    return None


def fleet_repo_of(slug: object, repos: Mapping[str, Any] | None = None) -> tuple[str | None, str]:
    """``(fleet key, visibility)`` of a GitHub ``owner/name`` slug; ``(None, "private")`` when it is unregistered."""
    if repos is None:
        try:
            repos = load_fleet_repos()
        except Exception:
            return None, PRIVATE
    if not isinstance(slug, str) or not slug.isascii():
        return None, PRIVATE
    keys = {key for key, repo in repos.items() for name in repo.slugs
            if isinstance(name, str) and name.isascii() and name.lower() == slug.strip().lower()}
    if len(keys) != 1:
        return None, PRIVATE
    (key,) = keys
    return key, record_visibility({"repo": key}, repos)


def default_batch_state() -> Path:
    """The batch state beside the configured task store: where producers write their v2 events."""
    from lu_machinery.common.task_store_paths import tasks_dir  # lazy-ok: keeps emit import-light

    return tasks_dir().parent


def emit_v2(event: Mapping[str, Any], batch_state: Path | None = None, *,
            unique_key: tuple[str, ...] | None = None) -> str:
    """Append one built v2 event beside the task store (default: the configured one); never raises.

    The event's own ``host_id`` (a placed run's server, ``run_host_id``) is kept; otherwise the emitter's is used.

    ``unique_key`` makes the write once-only (``append_event``)."""
    try:
        host_id = event.get("host_id")
        root = default_batch_state() if batch_state is None else batch_state
        stamped = {**event, "host_id": host_id if valid_event_host_id(host_id) else _emitter_host_id()}
        result = append_event(root, stamped, unique_key=unique_key)
    except Exception as exc:
        _logger.warning("telemetry %s event not written: %s", event.get("event_type"), type(exc).__name__)
        return "error"
    if event.get("event_type") != SETTLEMENT_EVENT and result not in {"duplicate", "invalid"}:
        _export_event_spans(stamped, root)  # the settlement's spans come from its record (``emit_settlement``)
    return result


def _export_event_spans(event: Mapping[str, Any], batch_state: Path) -> None:
    """Export an event's OTLP spans when export is on; never raises.

    A public ``review.round`` event withholds an inherited trace id (scope rule); the OTLP receiver is local, so its
    span takes the trace from the review run's own record, bound by ``(task_id, run_nonce)``.
    """
    try:
        from lu_machinery.telemetry import otlp  # lazy-ok: urllib and the log reader load only when export runs

        if otlp.endpoint() is None:
            return
        if event.get("event_type") == REVIEW_EVENT and event.get("trace_id") is None:
            trace = _task_trace(batch_state, event.get("task_id"), event.get("run_nonce"))
            if trace is not None:
                event = {**event, **trace}
        otlp.export_event(event)
    except _EXPORT_ERRORS as exc:
        _logger.debug("otlp event export failed: %s", type(exc).__name__)


def _task_trace(batch_state: Path, task_id: object, run_nonce: object) -> dict[str, str] | None:
    """The trace of the task record ``batch_state/tasks/<task_id>.json`` when it is the run ``run_nonce``."""
    if not (isinstance(task_id, str) and _TASK_ID.fullmatch(task_id) and isinstance(run_nonce, str)):
        return None
    path = batch_state / "tasks" / f"{task_id}.json"
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_TRACE_RECORD_BYTES + 1)
        record = json_depth.loads(raw, max_depth=512) if len(raw) <= _MAX_TRACE_RECORD_BYTES else None
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, Mapping) or record.get("run_nonce") != run_nonce:
        return None
    return trace_of(record)
