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
from collections.abc import Mapping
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
    agy_transcript_path,
    codex_rollout_paths,
    read_context_occupancy,
)
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import store
from lu_machinery.lib.context_profiles import resolve_coordinator_profile
from lu_machinery.lib.session_record import validate_session_id
from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

REQUEST_SCHEMA = "lu.coordinator-context-handoff.v1"
DEFAULT_HANDOFF_GRACE_SECONDS = 600
DEFAULT_HANDOFF_HARD_TOKENS = 260_000
WATCHDOG_CONTEXT_CHECK_INTERVAL_S = 15.0
NOTIFICATION_SENDER = "coordinator-handoff"
_LOG = logging.getLogger(__name__)
_MAX_CONTEXT_COUNT = 100_000_000
_SAFE_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
# What a settled child's record proves, so the successor need not re-derive it.
_EVIDENCE = ("result_sha256", "head_sha", "delivery_pr", "delivery_merge_sha", "finished_at")


def _codex_thread(stdout: Path) -> str | None:
    """The one thread a ``codex exec --json`` stream started, or None."""
    threads: set[object] = set()
    try:
        with stdout.open("rb") as handle:
            for line in handle:
                if b'"thread.started"' not in line or not line.endswith(b"\n"):
                    continue
                event = json_depth.loads(line, max_depth=512)
                if isinstance(event, dict) and event.get("type") == "thread.started":
                    threads.add(event.get("thread_id"))
    except (OSError, ValueError, RecursionError):
        return None
    thread = next(iter(threads)) if len(threads) == 1 else None
    return thread if isinstance(thread, str) else None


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


def _agy_state_dir(agy_account: object) -> Path | None:
    """Resolve the AGY state directory (``<home>/.gemini/antigravity-cli``) for ``agy_account``."""
    try:
        label = resolve_agy_account_label(agy_account)
        if default_state_projected():
            # Inside a bound account's mount namespace, $HOME/.gemini/antigravity-cli is that bound
            # account's state and masks account a's state.
            if label == DEFAULT_AGY_ACCOUNT:
                return None
            return default_agy_home() / ".gemini" / "antigravity-cli"
        return agy_account_home(label) / ".gemini" / "antigravity-cli"
    except (AgyAccountRefused, OSError):
        return None


def turn_occupancy(record: Mapping[str, Any], *, now: float | None = None) -> ContextOccupancy:
    """The turn's current context size from its own native session, or a named unknown."""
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
        if cid is not None and (state_dir := _agy_state_dir(record.get("agy_account"))) is not None:
            transcript = agy_transcript_path(cid, state_dir)
            if transcript is not None and transcript.is_file():
                # Native transcript.jsonl carries exact per-step created_at timestamps and updates live
                # even when stream-json stdout stops flushing mid-turn (#2952).
                return read_context_occupancy(transcript, "agy_transcript", session_id=cid, now=now)
        return read_context_occupancy(stdout_path, "agy", now=now)
    if agent != "codex":
        return read_context_occupancy(Path(stdout), agent, now=now)
    # ``codex exec --json`` reports usage only when the turn ends; the live reading is in the rollout.
    if (thread := _codex_thread(Path(stdout))) is None:
        return ContextOccupancy(None, "ambiguous_session")
    try:
        paths = codex_rollout_paths(thread, [codex_account_home(record.get("codex_account") or "sub")])
    except (CodexAccountRefused, OSError):
        paths = []
    if len(paths) != 1:
        return ContextOccupancy(None, "ambiguous_session" if paths else "transcript_unavailable")
    return read_context_occupancy(paths[0], "codex", session_id=thread, now=now)


def _profile(record: Mapping[str, Any]) -> dict[str, Any] | None:
    model = record.get("resolved_model") or record.get("observed_model") or record.get("model")
    return resolve_coordinator_profile(record.get("agent"), model)


def handoff_limits(profile: Mapping[str, Any] | None) -> tuple[int, int]:
    """Return ``(grace_seconds, hard_tokens)`` for a coordinator profile, with safe defaults."""
    grace = profile.get("coordinator_handoff_grace_seconds") if isinstance(profile, Mapping) else None
    hard = profile.get("coordinator_handoff_hard_tokens") if isinstance(profile, Mapping) else None
    grace_s = grace if type(grace) is int and grace > 0 else DEFAULT_HANDOFF_GRACE_SECONDS
    hard_tokens = hard if type(hard) is int and hard > 0 else DEFAULT_HANDOFF_HARD_TOKENS
    return grace_s, hard_tokens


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


def _children(record: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Wait handles of running children and evidence of settled ones; None when any child is unproven."""
    from lu_machinery.dispatcher import worker

    scan = worker._scan_turn_children(record)
    if worker._child_state_refusal(scan) is not None:
        return None
    active, settled = [], []
    for child in scan["children"]:
        # Judge each run by its own record: a relaunched task id also has a superseded run.
        try:
            proof = store.read_for_wait(child["task_id"], child["run_nonce"])
        except ValueError:  # replaced since the scan
            return None
        if proof is None:
            return None
        row = {key: proof.get(key) for key in ("task_id", "run_nonce", "status")}
        state = "live" if row["status"] in store.ACTIVE else worker._terminal_child_unsettled_state(proof)
        if state == "live":
            active.append(row)
        elif state is None:
            settled.append({**row, **{key: proof[key] for key in _EVIDENCE if proof.get(key) is not None}})
        else:
            return None
    return active, settled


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
    if (request := _read_request(path, task_id, run_nonce)) is not None:
        return {**result, "action": "handoff", "duplicate": True, "request": request}

    if (profile := _profile(record)) is None:
        return {**result, "context": "unknown", "reason": "no_coordinator_profile"}
    boundary = profile["coordinator_handoff_tokens"]
    grace_s, hard_tokens = handoff_limits(profile)
    result.update(profile_id=profile["profile_id"], boundary_tokens=boundary)
    measured = turn_occupancy(record, now=now) if occupancy is None else occupancy
    if measured.tokens is None or measured.observed_at is None:
        return {**result, "context": "unknown", "reason": measured.reason}
    result["context_tokens"] = measured.tokens
    if measured.tokens < boundary:
        return {**result, "context": "below_boundary"}
    result["context"] = "at_boundary"
    if (children := _children(record)) is None:
        # Asking now could lose a child. The next check asks again once every child is proven.
        return {**result, "reason": "child_state_unproven"}
    active, settled = children
    request = {
        "schema": REQUEST_SCHEMA, "task_id": task_id, "run_nonce": run_nonce, "stream": stream,
        "profile_id": profile["profile_id"], "boundary_tokens": boundary, "context_tokens": measured.tokens,
        "grace_seconds": grace_s, "hard_tokens": hard_tokens,
        "observed_at": measured.observed_at, "requested_at": time.time() if now is None else now,
        "active_children": active, "settled_children": settled,
    }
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
    """Deliver one urgent Fleet Comms handoff notification to the running turn; fail-open on errors.

    Uses deterministic idempotency key ``coordinator-handoff:<task_id>:<run_nonce>`` so concurrent
    watchdog, watch-cycle, and dispatch-gate checks never deliver duplicates. Never removes or
    alters the durable ``context-handoff-<nonce>.json`` request on delivery failure.
    """
    task_id = str(request["task_id"])
    run_nonce = str(request["run_nonce"])
    stream = str(request["stream"])
    boundary = request["boundary_tokens"]
    tokens = request["context_tokens"]
    grace_s = request.get("grace_seconds", DEFAULT_HANDOFF_GRACE_SECONDS)
    hard_tokens = request.get("hard_tokens", DEFAULT_HANDOFF_HARD_TOKENS)
    req_path = request_path(task_id, run_nonce)
    idempotency_key = f"coordinator-handoff:{task_id}:{run_nonce}"
    body = json.dumps(
        {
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
            "active_children_count": len(request.get("active_children") or ()),
            "settled_children_count": len(request.get("settled_children") or ()),
            "instruction": (
                "Context handoff boundary reached. New child dispatches are refused "
                "(coordinator_handoff_required). Finish the active decision, write your handoff note "
                "with active_children wait handles and settled_children evidence from request_path, "
                "record `dispatch handoff-receipt --outcome handoff`, and exit cleanly before the "
                "grace window or hard token ceiling expires."
            ),
        },
        sort_keys=True,
    )
    try:
        from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
        from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError
        from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root

        root = validate_plane_root(plane_root) if plane_root is not None else validate_plane_root(default_plane_root())
        with AuthorityService(root=root) as service:
            result = service.publish_message(
                sender=NOTIFICATION_SENDER,
                body=body,
                recipients=(task_id,),
                kind="request",
                correlation_id=f"coordinator-handoff:{stream}",
                idempotency_key=idempotency_key,
                provenance={"Source": NOTIFICATION_SENDER, "Via": "context-boundary-enforcement"},
            )
            return {
                "delivered": True,
                "idempotency_key": idempotency_key,
                "message_id": result.message_id,
                "delivery_id": result.delivery_ids[0] if result.delivery_ids else None,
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
        return {"delivered": False, "idempotency_key": idempotency_key, "error": type(exc).__name__}


def enforce_running_turn(
    task_id: str,
    run_nonce: str,
    *,
    now: float | None = None,
    occupancy: ContextOccupancy | None = None,
    notify: bool = True,
    plane_root: Path | None = None,
) -> dict[str, Any]:
    """Proactively check a running coordinator turn, notify once on crossing, and enforce grace/ceiling backstop.

    Returns the ``check()`` decision, enriched with ``notification`` on first crossing, or with
    ``action == "terminate"`` when an unreceipted turn has exceeded its grace window or hard ceiling
    after a handoff request was published. Unknown, stale, or ambiguous readings never trigger a
    handoff or termination.
    """
    decision = check(task_id, run_nonce, now=now, occupancy=occupancy)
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
    if type(req_hard) is int and req_hard > 0:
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
            diagnostic = (
                f"coordinator_handoff_grace_timeout: turn {task_id} did not record handoff-receipt "
                f"within {grace_s}s grace window after crossing {request['boundary_tokens']} tokens "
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
    if decision.get("duplicate"):
        measured = turn_occupancy(record, now=current) if occupancy is None else occupancy
        req_tokens = request.get("context_tokens")
        initial_tokens = req_tokens if type(req_tokens) is int else 0
        if (
            measured.tokens is not None
            and measured.observed_at is not None
            and measured.tokens >= hard_tokens
            and (initial_tokens < hard_tokens or measured.tokens > initial_tokens)
        ):
            diagnostic = (
                f"coordinator_handoff_hard_ceiling: turn {task_id} reached {measured.tokens} tokens "
                f"(hard ceiling {hard_tokens}) after handoff request at {request['boundary_tokens']} tokens "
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
    return (
        f"coordinator_handoff_required: coordinator turn {parent_task_id} reached its "
        f"{request['boundary_tokens']}-token context handoff boundary "
        f"({request['context_tokens']} tokens; request {req_path}). "
        "Finish the active decision, write your handoff note, record "
        "`dispatch handoff-receipt --outcome handoff`, and exit cleanly; "
        "no new child dispatches are permitted."
    )
