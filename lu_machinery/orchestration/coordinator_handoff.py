"""Decide when a dispatched coordinator turn hands off because its context is full (#2952).

The decision reads the turn's own task record and native session file. It writes one durable request per
run and nothing else: it starts no turn and touches no lease. The turn then ends through the existing
``dispatch handoff-receipt --outcome handoff``, settlement releases the claim through its fenced
envelope, and the successor claims the stream when the CTO dispatches it.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.agy_accounts import (
    DEFAULT_AGY_ACCOUNT,
    AgyAccountRefused,
    agy_account_home,
    default_agy_home,
    default_state_projected,
    resolve_agy_account_label,
)
from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, codex_account_home
from lu_machinery.api.telemetry.transcript_tokens import (
    _CLOCK_SLACK_S,
    CONTEXT_SAMPLE_MAX_AGE_S,
    ContextOccupancy,
    codex_rollout_paths,
    read_agy_transcript_occupancy,
    read_context_occupancy,
)
from lu_machinery.common import json_depth, task_log_io
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import store
from lu_machinery.lib.context_profiles import resolve_coordinator_profile
from lu_machinery.lib.session_record import validate_session_id
from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

REQUEST_SCHEMA = "lu.coordinator-context-handoff.v1"
DEFAULT_HANDOFF_GRACE_SECONDS = 600
WATCHDOG_CONTEXT_CHECK_INTERVAL_S = 15.0
NOTIFICATION_SENDER = "coordinator-handoff"
_LOG = logging.getLogger(__name__)
# When each supervised run's context became unknown, and whether that spell was alerted. One supervisor process
# watches one turn, so a restart only starts the five minutes again.
_unknown_since: dict[tuple[str, str], tuple[float, bool]] = {}
_MAX_CONTEXT_COUNT = 100_000_000
_SAFE_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
# What a settled child's record proves, so the successor need not re-derive it.
_EVIDENCE = ("result_sha256", "head_sha", "delivery_pr", "delivery_merge_sha", "finished_at")


def _codex_thread(stdout: Path) -> tuple[str | None, str | None]:
    """Return ``(thread_id, error_reason)`` for a ``codex exec --json`` stream."""
    threads: set[object] = set()
    try:
        with task_log_io.open_task_log(stdout) as handle:
            for line in handle:
                if b'"thread.started"' not in line or not line.endswith(b"\n"):
                    continue
                event = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
                if isinstance(event, dict) and event.get("type") == "thread.started":
                    threads.add(event.get("thread_id"))
    except OSError:
        return None, "transcript_unavailable"
    except (ValueError, RecursionError):
        return None, "unreadable_record"
    thread = next(iter(threads)) if len(threads) == 1 else None
    if isinstance(thread, str) and validate_session_id(thread):
        return thread, None
    return None, "ambiguous_session"


def _codex_rollout(record: Mapping[str, Any]) -> tuple[Path | None, str | None, str | None]:
    """Return ``(rollout_path, thread_id, error_reason)`` for one Codex turn's own rollout."""
    logs = record.get("log_paths")
    stdout = logs.get("stdout") if isinstance(logs, dict) else None
    if not isinstance(stdout, str):
        return None, None, "transcript_unavailable"
    thread, thread_error = _codex_thread(Path(stdout))
    if thread is None:
        return None, None, thread_error or "ambiguous_session"
    try:
        codex_home = codex_account_home(record.get("codex_account") or "sub")
        paths = codex_rollout_paths(thread, [codex_home])
    except (CodexAccountRefused, OSError):
        return None, None, "transcript_unavailable"
    if len(paths) != 1:
        return None, None, "ambiguous_session" if paths else "transcript_unavailable"
    raw_matches = list((codex_home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl"))
    if len(raw_matches) != 1:
        return None, None, "ambiguous_session" if raw_matches else "transcript_unavailable"
    candidate = raw_matches[0]
    if candidate.is_symlink() or any(
        parent.is_symlink() for parent in candidate.parents if parent != codex_home and parent.is_relative_to(codex_home)
    ):
        return None, None, "transcript_unavailable"
    return candidate, thread, None


def _agy_conversation_id(record: Mapping[str, Any], stdout: Path) -> tuple[str | None, str | None]:
    """Return ``(conversation_id, error_reason)`` for an AGY turn from its stdout init and provider log."""
    ids: set[str] = set()
    invalid = False
    try:
        with stdout.open("rb") as handle:
            for line in handle:
                if b'"init"' not in line or not line.endswith(b"\n"):
                    continue
                try:
                    event = json_depth.loads(line, max_depth=512)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict) and event.get("event") == "init":
                    cid = event.get("conversation_id")
                    if isinstance(cid, str) and validate_session_id(cid):
                        ids.add(cid)
                    elif cid is not None:
                        invalid = True
    except OSError:
        pass
    logs = record.get("log_paths")
    provider_log = logs.get("provider") if isinstance(logs, dict) else None
    if isinstance(provider_log, str) and provider_log:
        provider_path = Path(provider_log)
        if provider_path.is_file():
            from lu_machinery.dispatcher.providers.agy import conversation_id as log_conversation_id

            from_log = log_conversation_id(provider_path)
            if isinstance(from_log, str):
                if validate_session_id(from_log):
                    ids.add(from_log)
                else:
                    invalid = True
    if invalid or len(ids) > 1:
        return None, "ambiguous_session"
    if len(ids) == 1:
        return next(iter(ids)), None
    return None, None


def _agy_state_roots(agy_account: object) -> tuple[Path, Path] | None:
    """Resolve ``(agy_home, state_dir)`` for ``agy_account`` so every path component below home is checked."""
    try:
        label = resolve_agy_account_label(agy_account)
        if default_state_projected():
            # Inside a bound account's mount namespace, $HOME/.gemini/antigravity-cli is that bound
            # account's state and masks account a's state.
            if label == DEFAULT_AGY_ACCOUNT:
                return None
            home = default_agy_home()
            return home, home / ".gemini" / "antigravity-cli"
        home = agy_account_home(label)
        return home, home / ".gemini" / "antigravity-cli"
    except (AgyAccountRefused, OSError):
        return None


def turn_occupancy(record: Mapping[str, Any], *, now: float | None = None) -> ContextOccupancy:
    """The turn's current context size from its own native session, or a named unknown.

    Claude, Codex, and AGY's native ``transcript.jsonl`` write every request's usage at once, so while a turn
    waits on a long tool call, timer, or child task its last measurement is still its context, whatever its
    age. AGY's ``stdout.log`` can stop flushing mid-turn, so that fallback keeps its age bound.
    """
    logs = record.get("log_paths")
    stdout = logs.get("stdout") if isinstance(logs, dict) else None
    if not isinstance(stdout, str):
        return ContextOccupancy(None, "transcript_unavailable")
    agent = str(record.get("agent"))
    if agent == "agy":
        stdout_path = Path(stdout)
        cid, cid_error = _agy_conversation_id(record, stdout_path)
        if cid_error is not None:
            return ContextOccupancy(None, cid_error)
        if cid is not None and (roots := _agy_state_roots(record.get("agy_account"))) is not None:
            agy_home, state_dir = roots
            # Open native transcript.jsonl with O_NOFOLLOW from agy_home. If it carries token usage
            # (or fails closed on symlinks/corrupt/undated usage), honor that verdict; if it exists
            # without token fields (legacy AGY transcript shape) or is absent, fall back to stdout.log.
            tx_reading = read_agy_transcript_occupancy(
                cid, state_dir, trusted_root=agy_home, now=now, max_age_s=math.inf,
            )
            if tx_reading is not None and tx_reading.reason != "no_sample":
                return tx_reading
        return read_context_occupancy(stdout_path, "agy", now=now)
    if agent != "codex":
        return read_context_occupancy(Path(stdout), agent, now=now, max_age_s=math.inf)
    # ``codex exec --json`` reports usage only when the turn ends; the live reading is in the rollout.
    rollout, thread, error = _codex_rollout(record)
    if rollout is None or thread is None:
        return ContextOccupancy(None, error or "transcript_unavailable")
    return read_context_occupancy(rollout, "codex", session_id=thread, now=now, max_age_s=math.inf)


@dataclass(frozen=True, slots=True)
class CompactionCount:
    """One session's compaction count. ``count`` is None, never 0, when unknown; ``reason`` says why."""

    count: int | None
    reason: str | None = None


_CompactionCounter = Callable[[Mapping[str, Any]], CompactionCount]


def _claude_turn_compactions(record: Mapping[str, Any]) -> CompactionCount:
    """Count main-thread compactions from a Claude turn's native stream, or return a named unknown."""
    logs = record.get("log_paths")
    stdout = logs.get("stdout") if isinstance(logs, dict) else None
    if not isinstance(stdout, str):
        return CompactionCount(None, "transcript_unavailable")
    count = 0
    events = 0
    sessions: set[str] = set()
    try:
        with task_log_io.open_task_log(Path(stdout)) as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break  # still being written
                raw = line.strip()
                if not raw:
                    continue
                try:
                    event = json_depth.loads(raw, max_depth=json_depth.MAX_DEPTH_CEILING)
                except (ValueError, RecursionError):
                    return CompactionCount(None, "unreadable_record")
                if not isinstance(event, dict):
                    return CompactionCount(None, "unreadable_record")
                events += 1
                if event.get("isSidechain") or event.get("parent_tool_use_id") is not None:
                    continue
                raw_session = event.get("session_id")
                if raw_session is None:
                    raw_session = event.get("sessionId")
                if isinstance(raw_session, str) and raw_session:
                    sessions.add(raw_session)
                elif raw_session is not None:
                    return CompactionCount(None, "ambiguous_session")
                if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
                    count += 1
    except OSError:
        return CompactionCount(None, "transcript_unavailable")
    if events == 0:
        return CompactionCount(None, "no_sample")
    if len(sessions) != 1:
        return CompactionCount(None, "ambiguous_session")
    return CompactionCount(count, None)


def _codex_turn_compactions(record: Mapping[str, Any]) -> CompactionCount:
    """Count top-level compactions from a Codex turn's own rollout, or return a named unknown."""
    rollout, thread, error = _codex_rollout(record)
    if rollout is None or thread is None:
        return CompactionCount(None, error or "transcript_unavailable")
    count = 0
    events = 0
    sessions: set[str] = set()
    try:
        with task_log_io.open_task_log(rollout) as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break  # still being written
                raw = line.strip()
                if not raw:
                    continue
                try:
                    event = json_depth.loads(raw, max_depth=json_depth.MAX_DEPTH_CEILING)
                except (ValueError, RecursionError):
                    return CompactionCount(None, "unreadable_record")
                if not isinstance(event, dict):
                    return CompactionCount(None, "unreadable_record")
                events += 1
                event_type = event.get("type")
                if event_type == "session_meta":
                    payload = event.get("payload")
                    raw_session = payload.get("id") if isinstance(payload, dict) else None
                    if isinstance(raw_session, str) and raw_session:
                        sessions.add(raw_session)
                    else:
                        return CompactionCount(None, "ambiguous_session")
                elif event_type == "compacted":
                    count += 1
    except OSError:
        return CompactionCount(None, "transcript_unavailable")
    if events == 0:
        return CompactionCount(None, "no_sample")
    if sessions != {thread}:
        return CompactionCount(None, "ambiguous_session")
    return CompactionCount(count, None)


# Per-harness compaction counters. Add new harnesses (e.g. Grok) in one place here (#4272).
_COMPACTION_COUNTERS: dict[str, _CompactionCounter] = {
    "claude": _claude_turn_compactions,
    "codex": _codex_turn_compactions,
}


def turn_compactions(record: Mapping[str, Any]) -> CompactionCount:
    """Count main-thread compactions from a turn's native session, or return a named unknown.

    Never collapses a missing, unreadable, empty, corrupt, or multi-session stream to zero.
    """
    agent = record.get("agent")
    counter = _COMPACTION_COUNTERS.get(agent) if isinstance(agent, str) else None
    if counter is None:
        return CompactionCount(None, "unsupported_harness")
    return counter(record)


def _turn_model(record: Mapping[str, Any]) -> object:
    """The model the turn runs: the attested one, else the requested one.

    Until the provider's stream attests a model the record says ``resolved_model: "unknown"`` with
    ``resolved_model_known: false``; for Claude that can last the whole run. That text is not a model id.
    """
    attested = record.get("resolved_model") if record.get("resolved_model_known") is not False else None
    return attested or record.get("observed_model") or record.get("model")


def _profile(record: Mapping[str, Any]) -> dict[str, Any] | None:
    return resolve_coordinator_profile(record.get("agent"), _turn_model(record))


def handoff_limits(profile: Mapping[str, Any] | None) -> tuple[int, int | None]:
    """Return ``(grace_seconds, hard_tokens)`` from a bound coordinator profile.

    ``hard_tokens`` always comes from the profile config (never a hard-coded token ceiling) and is
    ``None`` when no valid ceiling exceeding the profile boundary is configured.
    """
    grace = profile.get("coordinator_handoff_grace_seconds") if isinstance(profile, Mapping) else None
    hard = profile.get("coordinator_handoff_hard_tokens") if isinstance(profile, Mapping) else None
    boundary = profile.get("coordinator_handoff_tokens") if isinstance(profile, Mapping) else None
    grace_s = grace if type(grace) is int and grace > 0 else DEFAULT_HANDOFF_GRACE_SECONDS
    hard_tokens = (
        hard
        if type(hard) is int and hard > 0 and (type(boundary) is not int or hard > boundary)
        else None
    )
    return grace_s, hard_tokens


def _handoff_compaction_limit(profile: Mapping[str, Any] | None) -> int | None:
    """Return the configured compaction-count handoff limit, or None when the profile has none."""
    limit = profile.get("coordinator_handoff_compactions") if isinstance(profile, Mapping) else None
    return limit if type(limit) is int and limit > 0 else None


def _post_compact_limits(profile: Mapping[str, Any] | None) -> tuple[int | None, int | None]:
    """Return ``(boundary_tokens, hard_tokens)`` for the stretch after ``coordinator_handoff_compactions``."""
    if not isinstance(profile, Mapping):
        return None, None
    boundary = profile.get("coordinator_post_compact_handoff_tokens")
    hard = profile.get("coordinator_post_compact_hard_tokens")
    if type(boundary) is not int or boundary <= 0:
        return None, None
    hard_tokens = hard if type(hard) is int and hard > boundary else None
    return boundary, hard_tokens


def turn_context_percent(record: Mapping[str, Any], *, now: float | None = None) -> float | None:
    """Context used, against the window the session reports or else its profile's; None when unknown."""
    occupancy, profile = turn_occupancy(record, now=now), _profile(record)
    window = occupancy.window_tokens or (profile["main_context_window_tokens"] if profile else None)
    if occupancy.tokens is None or window is None or occupancy.tokens > window:
        return None
    return round(100 * occupancy.tokens / window, 1)


def request_path(task_id: str, run_nonce: str) -> Path:
    return store.record_path(task_id).with_suffix(".artifacts") / f"context-handoff-{run_nonce}.json"


def _read_request(path: Path, task_id: str, run_nonce: str) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        request = json_depth.loads(raw, max_depth=32)
    except (ValueError, RecursionError):
        request = None
    if (not isinstance(request, dict) or request.get("schema") != REQUEST_SCHEMA
            or request.get("task_id") != task_id or request.get("run_nonce") != run_nonce):
        raise ValueError("coordinator_handoff_request_invalid")
    return request


def _publish_once(path: Path, request: dict[str, Any]) -> bool:
    """Publish the complete request without replacing one; False when another check already did."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(request, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _child_inventory(
    record: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify turn children into active wait handles, settled evidence, and unproven entries.

    Never returns None or suppresses a verified context-boundary handoff: spawning, unreadable,
    or unknown-liveness children are recorded explicitly in ``unproven`` with their raw status
    and reason so child-dispatch refusal, handoff publication, and grace/ceiling enforcement
    always proceed without terminating or dropping any child.
    """
    from lu_machinery.dispatcher import lineage, queue, worker

    scan = worker._scan_turn_children(record)
    adopted = {(row["task_id"], row["run_nonce"]) for row in record.get(lineage.ADOPTED_CHILDREN_KEY) or ()}
    active: list[dict[str, Any]] = []
    settled: list[dict[str, Any]] = []
    unproven: list[dict[str, Any]] = []
    own_nonce = record.get("run_nonce")
    for child in scan["children"]:
        child_id = child["task_id"]
        child_nonce = child.get("run_nonce")
        child_status = child.get("status")
        if child_status == "spawning":
            unproven.append({
                "task_id": child_id,
                "run_nonce": child_nonce,
                "status": child_status,
                "reason": "not_started",
            })
            continue
        if not isinstance(child_nonce, str) or not child_nonce:
            unproven.append({
                "task_id": child_id,
                "run_nonce": child_nonce,
                "status": child_status,
                "reason": "run_nonce_unproven",
            })
            continue
        # Judge each run by its own record: a relaunched task id also has a superseded run.
        try:
            proof = store.read_for_wait(child_id, child_nonce)
        except ValueError:  # replaced or damaged since the scan
            proof = None
        if proof is None:
            if child_status == "queued":
                ticket = queue._find(child_id, child_nonce)
                if (ticket is not None and not ticket.get("cancelling")
                        and "pid" in ticket and "process_start" in ticket and queue._alive(ticket)
                        and queue._own_record(ticket) is None
                        and (ticket.get("turn") == own_nonce or (child_id, child_nonce) in adopted)):
                    active.append({"task_id": child_id, "run_nonce": child_nonce, "status": "queued"})
                    continue
            unproven.append({
                "task_id": child_id,
                "run_nonce": child_nonce,
                "status": child_status,
                "reason": "record_unreadable_or_replaced",
            })
            continue
        row = {key: proof.get(key) for key in ("task_id", "run_nonce", "status")}
        status = row["status"]
        if status == "spawning":
            unproven.append({**row, "reason": "not_started"})
            continue
        parent_nonce = proof.get("parent_run_nonce")
        if parent_nonce is not None and parent_nonce != own_nonce and (child_id, child_nonce) not in adopted:
            unproven.append({**row, "reason": "parent_run_nonce_unproven"})
            continue
        if isinstance(status, str) and status in store.ACTIVE:
            active.append(row)
            continue
        if not isinstance(status, str) or status not in store.TERMINAL:
            unproven.append({**row, "reason": "status_unproven"})
            continue
        state = worker._terminal_child_unsettled_state(proof)
        if state == "live":
            active.append(row)
        elif state is None:
            settled.append({**row, **{key: proof[key] for key in _EVIDENCE if proof.get(key) is not None}})
        else:
            unproven.append({**row, "reason": "liveness_unproven"})
    for label in scan["unreadable"]:
        unproven.append({"record": label, "status": None, "reason": "record_unreadable"})
    return active, settled, unproven


def _handoff_slot(record: Mapping[str, Any]) -> str | None:
    """Resolve the bound Fleet Comms slot (``SESSION_HANDOFF_AGENT``) for a coordinator turn, or None."""
    orch = record.get("orchestrator")
    candidates: tuple[object, ...] = (
        record.get("session_handoff_agent"),
        record.get("handoff_agent"),
        orch.get("slot") if isinstance(orch, Mapping) else None,
        orch.get("handoff_agent") if isinstance(orch, Mapping) else None,
    )
    for raw in candidates:
        if isinstance(raw, str) and (cleaned := raw.strip()):
            return cleaned
    try:
        stream = orchestrator_stream(record)
    except ValueError:
        return None
    agent = record.get("agent")
    if not stream or not isinstance(agent, str) or not agent:
        return None
    model = _turn_model(record)
    model_str = model if isinstance(model, str) and model else None
    try:
        from lu_machinery.dispatcher.environment import orchestrator_identity

        return orchestrator_identity(stream, agent=agent, model=model_str, already_admitted=True).slot
    except (ValueError, OSError):
        return None


def _handoff_recipients(request: Mapping[str, Any]) -> tuple[str, ...]:
    """Ordered, deduplicated Fleet Comms recipients for a handoff notice: ``<task_id>`` plus bound slot."""
    task_id = str(request["task_id"])
    slot: str | None = None
    for key in ("handoff_recipient", "session_handoff_agent", "slot"):
        raw = request.get(key)
        if isinstance(raw, str) and (cleaned := raw.strip()):
            slot = cleaned
            break
    if slot is None:
        run_nonce = request.get("run_nonce")
        try:
            record = store.read(task_id, run_nonce if isinstance(run_nonce, str) else None)
        except (OSError, ValueError):
            record = None
        if isinstance(record, Mapping):
            slot = _handoff_slot(record)
    ordered = [task_id]
    if slot and slot != task_id:
        ordered.append(slot)
    return tuple(ordered)


def reported_occupancy(
    context_tokens: object,
    *,
    reason: object = None,
    observed_at: object = None,
    window_tokens: object = None,
    now: float | None = None,
    max_age_s: float = CONTEXT_SAMPLE_MAX_AGE_S,
) -> ContextOccupancy:
    """Validate a peer-reported context reading (measured tokens or explicit unknown) on main."""
    current = time.time() if now is None else now
    observed: float | None = None
    if observed_at is not None:
        if (isinstance(observed_at, bool) or not isinstance(observed_at, (int, float))
                or not math.isfinite(observed_at) or observed_at <= 0):
            raise ValueError("coordinator_context_observed_at_invalid")
        observed = float(observed_at)
    window: int | None = None
    if window_tokens is not None:
        if isinstance(window_tokens, bool) or not isinstance(window_tokens, int) or not 0 < window_tokens <= _MAX_CONTEXT_COUNT:
            raise ValueError("coordinator_context_window_invalid")
        window = window_tokens
    if context_tokens is None:
        if reason is None:
            safe_reason = "peer_context_unknown"
        elif isinstance(reason, str) and _SAFE_REASON.fullmatch(reason):
            safe_reason = reason
        else:
            raise ValueError("coordinator_context_reason_invalid")
        return ContextOccupancy(None, safe_reason, observed, window_tokens=window)
    if isinstance(context_tokens, bool) or not isinstance(context_tokens, int) or not 0 < context_tokens <= _MAX_CONTEXT_COUNT:
        raise ValueError("coordinator_context_tokens_invalid")
    if reason is not None:
        raise ValueError("coordinator_context_reason_unexpected")
    if window is not None and context_tokens > window:
        return ContextOccupancy(None, "ambiguous_sample", observed, window_tokens=window)
    sample_time = current if observed is None else observed
    if sample_time > current + _CLOCK_SLACK_S:
        return ContextOccupancy(None, "undated_sample", None, window_tokens=window)
    if current - sample_time > max_age_s:
        return ContextOccupancy(None, "stale_sample", sample_time, window_tokens=window)
    return ContextOccupancy(context_tokens, None, sample_time, window_tokens=window)


def check(
    task_id: str,
    run_nonce: str,
    *,
    now: float | None = None,
    occupancy: ContextOccupancy | None = None,
    compactions: CompactionCount | None = None,
    publish: bool = True,
) -> dict[str, Any]:
    """Evaluate one running coordinator turn. Only a verified crossing publishes a request, and only once."""
    record = store.read(task_id, run_nonce)
    if record is None:
        raise ValueError("task not found")
    stream = orchestrator_stream(record)
    if stream is None:
        raise ValueError("not_a_coordinator_turn")
    result: dict[str, Any] = {"task_id": task_id, "run_nonce": run_nonce, "stream": stream, "action": "continue"}
    if record.get("status") != "running" or record.get("settling_at"):
        return {**result, "action": "none", "reason": "turn_not_running"}
    if store.HANDOFF_RECEIPT_KEY in record:
        return {**result, "action": "none", "reason": "handoff_receipt_recorded"}
    path = request_path(task_id, run_nonce)
    if (existing := _read_request(path, task_id, run_nonce)) is not None:
        return {**result, "action": "handoff", "duplicate": True, "request": existing}

    if (profile := _profile(record)) is None:
        return {**result, "context": "unknown", "reason": "no_coordinator_profile"}
    boundary = profile["coordinator_handoff_tokens"]
    grace_s, hard_tokens = handoff_limits(profile)
    compaction_limit = _handoff_compaction_limit(profile)
    post_compact_boundary, post_compact_hard = _post_compact_limits(profile)

    measured = turn_occupancy(record, now=now) if occupancy is None else occupancy
    measured_tokens = measured.tokens if measured.observed_at is not None else None

    compaction_crossed = False
    compaction_count: int | None = None
    effective_boundary = boundary
    effective_hard_tokens = hard_tokens
    if compaction_limit is not None:
        result["boundary_compactions"] = compaction_limit
        counted = turn_compactions(record) if compactions is None else compactions
        if counted.count is not None:
            compaction_count = counted.count
            result["compaction_count"] = compaction_count
            if compaction_count >= compaction_limit:
                result["compactions"] = "at_boundary"
                if post_compact_boundary is None:
                    compaction_crossed = True
                else:
                    effective_boundary = post_compact_boundary
                    if post_compact_hard is not None:
                        effective_hard_tokens = post_compact_hard
                    compaction_crossed = (
                        compaction_count > compaction_limit
                        or (measured_tokens is not None and measured_tokens >= post_compact_boundary)
                    )
            else:
                result["compactions"] = "below_boundary"
        else:
            result["compactions"] = "unknown"
            result["compaction_reason"] = counted.reason

    result.update(profile_id=profile["profile_id"], boundary_tokens=effective_boundary)
    if measured_tokens is not None:
        result["context_tokens"] = measured_tokens
        result["context"] = "at_boundary" if measured_tokens >= effective_boundary else "below_boundary"
    else:
        result["context"] = "unknown"
        result["reason"] = measured.reason

    token_crossed = measured_tokens is not None and measured_tokens >= boundary
    if not compaction_crossed and not token_crossed:
        return result

    trigger = "compactions" if compaction_crossed else "tokens"
    active, settled, unproven = _child_inventory(record)
    slot = _handoff_slot(record)
    request: dict[str, Any] = {
        "schema": REQUEST_SCHEMA, "task_id": task_id, "run_nonce": run_nonce, "stream": stream,
        "profile_id": profile["profile_id"], "boundary_tokens": effective_boundary, "context_tokens": measured.tokens,
        "grace_seconds": grace_s,
        "observed_at": measured.observed_at, "requested_at": time.time() if now is None else now,
        "active_children": active, "settled_children": settled, "unproven_children": unproven,
    }
    if compaction_limit is not None:
        request["boundary_compactions"] = compaction_limit
        request["trigger"] = trigger
        if compaction_count is not None:
            request["compaction_count"] = compaction_count
    if effective_hard_tokens is not None:
        request["hard_tokens"] = effective_hard_tokens
    if slot is not None:
        request["handoff_recipient"] = slot
    if not publish:
        return {**result, "action": "handoff", "duplicate": False, "published": False, "request": request}
    if not _publish_once(path, request):
        request = _read_request(path, task_id, run_nonce) or request
        return {**result, "action": "handoff", "duplicate": True, "request": request}
    return {**result, "action": "handoff", "duplicate": False, "request": request}


def notify_handoff(
    request: Mapping[str, Any],
    *,
    plane_root: Path | None = None,
) -> dict[str, Any]:
    """Deliver urgent Fleet Comms handoff notifications to ``<task_id>`` and the bound slot; fail-open on errors.

    Uses deterministic per-recipient idempotency keys (``coordinator-handoff:<task_id>:<run_nonce>``
    for ``<task_id>`` and ``coordinator-handoff:<task_id>:<run_nonce>:<slot>`` for a distinct bound
    slot) so concurrent watchdog, watch-cycle, and dispatch-gate checks never deliver duplicates.
    Never removes or alters the durable ``context-handoff-<nonce>.json`` request on delivery failure.
    """
    task_id = str(request["task_id"])
    run_nonce = str(request["run_nonce"])
    stream = str(request["stream"])
    boundary = request["boundary_tokens"]
    tokens = request["context_tokens"]
    grace_s = request.get("grace_seconds", DEFAULT_HANDOFF_GRACE_SECONDS)
    hard_tokens = request.get("hard_tokens")
    trigger = request.get("trigger")
    boundary_compactions = request.get("boundary_compactions")
    compaction_count = request.get("compaction_count")
    req_path = request_path(task_id, run_nonce)
    recipients = _handoff_recipients(request)
    idempotency_key = f"coordinator-handoff:{task_id}:{run_nonce}"
    boundary_phrase = (
        "Compaction handoff limit reached."
        if trigger == "compactions"
        else "Context handoff boundary reached."
    )
    payload: dict[str, Any] = {
        "schema": REQUEST_SCHEMA,
        "action": "handoff",
        "urgent": True,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "stream": stream,
        "boundary_tokens": boundary,
        "context_tokens": tokens,
        "grace_seconds": grace_s,
        "hard_tokens": hard_tokens,
        "request_path": str(req_path),
        "recipients": list(recipients),
        "active_children_count": len(request.get("active_children") or ()),
        "settled_children_count": len(request.get("settled_children") or ()),
        "unproven_children_count": len(request.get("unproven_children") or ()),
        "instruction": (
            f"{boundary_phrase} New child dispatches are refused "
            "(coordinator_handoff_required). Finish the active decision, write your handoff note "
            "with active_children wait handles, settled_children evidence, and any unproven_children "
            "entries from request_path, record `dispatch handoff-receipt --outcome handoff`, and "
            "exit cleanly before the grace window or hard token ceiling expires."
        ),
    }
    if trigger is not None:
        payload["trigger"] = trigger
    if boundary_compactions is not None:
        payload["boundary_compactions"] = boundary_compactions
    if compaction_count is not None:
        payload["compaction_count"] = compaction_count
    body = json.dumps(payload, sort_keys=True)
    deliveries: dict[str, dict[str, Any]] = {}
    try:
        from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
        from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError
        from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root

        root = validate_plane_root(plane_root) if plane_root is not None else validate_plane_root(default_plane_root())
        with AuthorityService(root=root) as service:
            for recipient in recipients:
                recipient_key = idempotency_key if recipient == task_id else f"{idempotency_key}:{recipient}"
                try:
                    result = service.publish_message(
                        sender=NOTIFICATION_SENDER,
                        body=body,
                        recipients=(recipient,),
                        kind="request",
                        correlation_id=f"coordinator-handoff:{stream}",
                        idempotency_key=recipient_key,
                        provenance={"Source": NOTIFICATION_SENDER, "Via": "context-boundary-enforcement"},
                    )
                    deliveries[recipient] = {
                        "delivered": True,
                        "idempotency_key": recipient_key,
                        "message_id": result.message_id,
                        "delivery_id": result.delivery_ids[0] if result.delivery_ids else None,
                    }
                except (
                    AuthorityServiceError,
                    ArtifactStoreError,
                    OSError,
                    sqlite3.Error,
                    ValueError,
                ) as exc:
                    _LOG.warning(
                        "coordinator handoff notification failed open for %s -> %s (%s): %s",
                        task_id,
                        recipient,
                        recipient_key,
                        type(exc).__name__,
                    )
                    deliveries[recipient] = {
                        "delivered": False,
                        "idempotency_key": recipient_key,
                        "error": type(exc).__name__,
                    }
        primary = deliveries.get(task_id, {})
        return {
            "delivered": any(entry.get("delivered") is True for entry in deliveries.values()),
            "idempotency_key": idempotency_key,
            "message_id": primary.get("message_id"),
            "delivery_id": primary.get("delivery_id"),
            "recipients": list(recipients),
            "deliveries": deliveries,
        }
    except (
        PlaneRootAnchorError,
        AuthorityServiceError,
        ArtifactStoreError,
        OSError,
        sqlite3.Error,
        ValueError,
    ) as exc:
        _LOG.warning(
            "coordinator handoff notification failed open for %s (%s): %s",
            task_id,
            idempotency_key,
            type(exc).__name__,
        )
        return {
            "delivered": False,
            "idempotency_key": idempotency_key,
            "recipients": list(recipients),
            "deliveries": {
                recipient: {
                    "delivered": False,
                    "idempotency_key": idempotency_key if recipient == task_id else f"{idempotency_key}:{recipient}",
                    "error": type(exc).__name__,
                }
                for recipient in recipients
            },
            "error": type(exc).__name__,
        }


def _alert_unknown_context(
    decision: Mapping[str, Any], *, now: float, plane_root: Path | None = None,
) -> dict[str, Any] | None:
    """Tell the CTO once per spell that a running turn's context has been unknown for the configured time.

    A blind turn passes its handoff boundary unseen. A failed publication is retried on the next check. Returns
    the alert when this call published it, else None.
    """
    key = (str(decision["task_id"]), str(decision["run_nonce"]))
    if decision.get("action") == "handoff":
        _unknown_since.pop(key, None)
        return None
    context_unknown = decision.get("context") == "unknown"
    compactions_unknown = decision.get("compactions") == "unknown"
    if not context_unknown and not compactions_unknown:
        _unknown_since.pop(key, None)
        return None
    since, alerted = _unknown_since.setdefault(key, (now, False))
    if alerted:
        return None
    reason = decision.get("reason") if context_unknown else decision.get("compaction_reason")
    alert = {
        "schema": "lu.coordinator-context-unknown.v1", "action": "context_unknown", "urgent": True,
        "task_id": key[0], "run_nonce": key[1], "stream": decision["stream"], "reason": reason,
        "unknown_seconds": round(now - since),
        "instruction": "This coordinator's context size or compaction count cannot be read, so its handoff boundary "
                       "is not enforced. Ask it for a handoff, or fix the reading the reason names.",
    }
    try:
        from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
        from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, AuthorityService, AuthorityServiceError
        from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root

        if now - since < load_config_data("coordinator_reporting.yaml")["context_unknown_alert_seconds"]:
            return None
        with AuthorityService(root=validate_plane_root(plane_root or default_plane_root())) as service:
            service.publish_message(
                sender=NOTIFICATION_SENDER, body=json.dumps(alert, sort_keys=True), recipients=(DURABLE_CTO_RECIPIENT,),
                kind="request", correlation_id=f"coordinator-handoff:{decision['stream']}",
                idempotency_key=f"coordinator-context-unknown:{key[0]}:{key[1]}:{int(since)}",
                provenance={"Source": NOTIFICATION_SENDER, "Via": "context-boundary-enforcement"},
            )
    except (PlaneRootAnchorError, AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error, ValueError) as exc:
        _LOG.warning("coordinator unknown-context alert not delivered for %s: %s", key[0], type(exc).__name__)
        return None
    _unknown_since[key] = (since, True)
    return alert


def enforce_running_turn(
    task_id: str,
    run_nonce: str,
    *,
    now: float | None = None,
    occupancy: ContextOccupancy | None = None,
    compactions: CompactionCount | None = None,
    notify: bool = True,
    plane_root: Path | None = None,
) -> dict[str, Any]:
    """Proactively check a running coordinator turn, notify once on crossing, and enforce grace/ceiling backstop.

    Returns the ``check()`` decision, enriched with ``notification`` on first crossing, or with
    ``action == "terminate"`` when an unreceipted turn has exceeded its grace window or hard ceiling
    after a handoff request was published. Unknown, stale, or ambiguous readings never trigger a
    handoff or termination; after the configured time they alert the CTO (``alert``).
    """
    from lu_machinery.dispatcher import worker

    decision = check(task_id, run_nonce, now=now, occupancy=occupancy, compactions=compactions)
    # A turn placed on a peer writes its session there, so main reads nothing here even when the peer reads it.
    placed = worker._placed_server(store.read(task_id, run_nonce) or {}) is not None
    unreadable_here = placed and (
        (decision.get("context") == "unknown" and occupancy is None)
        or (decision.get("context") != "unknown" and decision.get("compactions") == "unknown" and compactions is None)
    )
    if notify and not unreadable_here and (alert := _alert_unknown_context(
            decision, now=time.time() if now is None else now, plane_root=plane_root)):
        decision["alert"] = alert
    if decision.get("action") != "handoff":
        return decision
    request = decision["request"]
    if notify and not decision.get("duplicate"):
        decision["notification"] = notify_handoff(request, plane_root=plane_root)

    # check() already returned action="none" if the turn stopped running or recorded handoff_receipt.
    record = store.read(task_id, run_nonce)
    if record is None:
        return decision
    profile = _profile(record)
    grace_s, hard_tokens = handoff_limits(profile)
    req_grace = request.get("grace_seconds")
    if type(req_grace) is int and req_grace > 0:
        grace_s = req_grace
    req_hard = request.get("hard_tokens")
    req_boundary = request.get("boundary_tokens")
    if type(req_hard) is int and req_hard > 0 and (type(req_boundary) is not int or req_hard > req_boundary):
        hard_tokens = req_hard

    current = time.time() if now is None else now
    requested_at = request.get("requested_at")
    req_path = request_path(task_id, run_nonce)
    if (
        isinstance(requested_at, (int, float))
        and not isinstance(requested_at, bool)
        and math.isfinite(requested_at)
    ):
        elapsed = current - float(requested_at)
        if elapsed >= grace_s:
            crossed_desc = (
                f"reaching {request['boundary_compactions']} compactions"
                if request.get("trigger") == "compactions" and request.get("boundary_compactions") is not None
                else f"crossing {request['boundary_tokens']} tokens"
            )
            diagnostic = (
                f"coordinator_handoff_grace_timeout: turn {task_id} did not record handoff-receipt "
                f"within {grace_s}s grace window after {crossed_desc} "
                f"(request {req_path})"
            )
            return {
                **decision,
                "action": "terminate",
                "terminate_reason": "coordinator_handoff_grace_timeout",
                "grace_seconds": grace_s,
                "elapsed_seconds": round(elapsed, 1),
                "diagnostic": diagnostic,
            }
    else:
        elapsed = 0.0

    # Hard token ceiling applies only after a prior check already published the handoff request
    # (never instant-killing a single-step jump before the turn has a chance to write its handoff note).
    if decision.get("duplicate") and hard_tokens is not None:
        measured = turn_occupancy(record, now=current) if occupancy is None else occupancy
        req_tokens = request.get("context_tokens")
        initial_tokens = req_tokens if type(req_tokens) is int else 0
        if (
            measured.tokens is not None
            and measured.observed_at is not None
            and measured.tokens >= hard_tokens
            and (initial_tokens < hard_tokens or measured.tokens > initial_tokens)
        ):
            after_desc = (
                f"after handoff request at {request['boundary_compactions']} compactions"
                if request.get("trigger") == "compactions" and request.get("boundary_compactions") is not None
                else f"after handoff request at {request['boundary_tokens']} tokens"
            )
            diagnostic = (
                f"coordinator_handoff_hard_ceiling: turn {task_id} reached {measured.tokens} tokens "
                f"(hard ceiling {hard_tokens}) {after_desc} "
                f"without recording handoff-receipt (request {req_path})"
            )
            return {
                **decision,
                "action": "terminate",
                "terminate_reason": "coordinator_handoff_hard_ceiling",
                "hard_tokens": hard_tokens,
                "context_tokens": measured.tokens,
                "grace_seconds": grace_s,
                "elapsed_seconds": round(max(0.0, elapsed), 1),
                "diagnostic": diagnostic,
            }
    return decision


def child_dispatch_refusal(
    parent_task_id: str,
    parent_run_nonce: str,
    *,
    now: float | None = None,
    publish: bool = True,
    notify: bool = True,
    plane_root: Path | None = None,
) -> str | None:
    """Return a typed ``coordinator_handoff_required`` refusal when the parent turn crossed its boundary, else None.

    Below-threshold and unverified (unknown, stale, ambiguous, unavailable) readings never refuse.
    """
    try:
        decision = check(parent_task_id, parent_run_nonce, now=now, publish=publish)
    except (OSError, ValueError) as exc:
        _LOG.warning(
            "coordinator child-dispatch context check skipped for %s: %s",
            parent_task_id,
            type(exc).__name__,
        )
        return None
    if decision.get("action") != "handoff":
        return None
    request = decision["request"]
    if publish and notify and not decision.get("duplicate"):
        notify_handoff(request, plane_root=plane_root)
    req_path = request_path(parent_task_id, parent_run_nonce)
    if request.get("trigger") == "compactions" and request.get("boundary_compactions") is not None:
        limit_desc = (
            f"{request['boundary_compactions']}-compaction handoff limit "
            f"({request.get('compaction_count')} compactions; request {req_path})"
        )
    else:
        limit_desc = (
            f"{request['boundary_tokens']}-token context handoff boundary "
            f"({request['context_tokens']} tokens; request {req_path})"
        )
    return (
        f"coordinator_handoff_required: coordinator turn {parent_task_id} reached its "
        f"{limit_desc}. "
        "Finish the active decision, write your handoff note, record "
        "`dispatch handoff-receipt --outcome handoff`, and exit cleanly; "
        "no new child dispatches are permitted."
    )
