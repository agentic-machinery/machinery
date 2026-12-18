"""Decide when a dispatched coordinator turn hands off because its context is full (#2952).

The decision reads the turn's own task record and native session file. It writes one durable request per
run and nothing else: it starts no turn and touches no lease. The turn then ends through the existing
``dispatch handoff-receipt --outcome handoff``, settlement releases the claim through its fenced
envelope, and the successor claims the stream when the CTO dispatches it.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, codex_account_home
from lu_machinery.api.telemetry.transcript_tokens import (
    _CLOCK_SLACK_S,
    CONTEXT_SAMPLE_MAX_AGE_S,
    ContextOccupancy,
    codex_rollout_paths,
    read_context_occupancy,
)
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import store
from lu_machinery.lib.context_profiles import resolve_coordinator_profile
from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

REQUEST_SCHEMA = "lu.coordinator-context-handoff.v1"
_MAX_REPORTED_TOKENS = 100_000_000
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


def turn_occupancy(record: Mapping[str, Any], *, now: float | None = None) -> ContextOccupancy:
    """The turn's current context size from its own native session, or a named unknown."""
    logs = record.get("log_paths")
    stdout = logs.get("stdout") if isinstance(logs, dict) else None
    if not isinstance(stdout, str):
        return ContextOccupancy(None, "transcript_unavailable")
    agent = str(record.get("agent"))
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
        if isinstance(window_tokens, bool) or not isinstance(window_tokens, int) or not 0 < window_tokens <= _MAX_REPORTED_TOKENS:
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
    if isinstance(context_tokens, bool) or not isinstance(context_tokens, int) or not 0 < context_tokens <= _MAX_REPORTED_TOKENS:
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
        "observed_at": measured.observed_at, "requested_at": time.time() if now is None else now,
        "active_children": active, "settled_children": settled,
    }
    if not _publish_once(path, request):
        request = _read_request(path, task_id, run_nonce) or request
        return {**result, "action": "handoff", "duplicate": True, "request": request}
    return {**result, "action": "handoff", "duplicate": False, "request": request}
