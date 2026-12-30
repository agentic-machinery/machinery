"""Prepared work stored in the dispatcher queue and released when allowance would expire (#3584).

One store, no new service: each prepared job is one private (``0600``) ``<key>.prepared`` file
inside ``<tasks_dir>/admission-queue/``, invisible to ``queue.tickets()`` (``*.json``) and older
waiters. ``sweep()`` runs at hand-in and via ``python -m lu_machinery.dispatcher.prepared_work sweep``
(the account-watch timer runs it every ten minutes), checking the single shared account verdict
(:mod:`lu_machinery.dispatcher.pool_pace`) and the four overshoot/safety limits before releasing
matching jobs into ordinary ``queue.py`` tickets launched by the existing detached waiter.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, cast

from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher import placement, pool_pace, pool_selector, queue, scope, shown, store
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration.dispatch_admission import (
    NEVER_STARTED_LAUNCH_FIELDS,
    classify_never_started_refusal,
    is_unspawned_terminal_record,
)

SCHEMA_VERSION = "prepared-work.v1"
PREPARED_SUFFIX = ".prepared"
VALID_WHEN = frozenset({"expiring"})
MAX_UNSPAWNED_RETRIES = 3  # not-a-parameter: bounded pre-launch crash retry cap (#3584 review)
_CODEX_BURN_RATE = 2.0  # not-a-parameter: matches account_watch estimated pp/h per codex worker
_DEFAULT_BURN_RATE = 1.5  # not-a-parameter: matches account_watch estimated pp/h per non-codex worker
_UNUSABLE_PACE_REASONS = frozenset({"conserve", "cto_reserve", "session_used_up", "weekly_used_up"})
_PERMANENT_START_REFUSALS = frozenset({
    str(StartRefusal.ELIGIBILITY),
    str(StartRefusal.BOUNDARY),
    str(StartRefusal.REVIEW_SETUP),
    str(StartRefusal.MODEL_UNAVAILABLE),
})
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX32_RE = re.compile(r"^[a-f0-9]{32}$")
_DEFAULT_CTO_RECIPIENT = "claude-cto"  # not-a-parameter: fleet coordinator fallback for unattributed alerts
NotifyFn = Callable[[str, str, str], bool]


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _moment(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _number(value: object) -> float | None:
    return pool_pace._number(value)


def _prepared_path(filename: str, tasks: Path | None = None) -> Path:
    root = (tasks or tasks_dir()) / queue.DIRECTORY
    return root / filename


def _load_prepared(path: Path) -> dict[str, Any] | None:
    try:
        doc = placement._read_json(path)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if doc.get("schema_version") != SCHEMA_VERSION or not isinstance(doc.get("task_id"), str):
        return None
    return doc


def _save_prepared(doc: Mapping[str, Any], tasks: Path | None = None) -> None:
    root = tasks or tasks_dir()
    placement._write_json(root / queue.DIRECTORY / str(doc["file"]), doc, root=root)


def _unlink_prepared(doc: Mapping[str, Any], tasks: Path | None = None) -> None:
    placement._unlink_durable(_prepared_path(str(doc["file"]), tasks))


def list_prepared(tasks: Path | None = None) -> list[dict[str, Any]]:
    """Every open prepared job in FIFO hand-in order (oldest first)."""
    directory = (tasks or tasks_dir()) / queue.DIRECTORY
    if not directory.is_dir():
        return []
    found = [_load_prepared(path) for path in directory.glob(f"*{PREPARED_SUFFIX}")]
    return sorted((item for item in found if item is not None), key=lambda item: (str(item.get("queued_at") or ""), str(item["task_id"])))


def has_prepared(tasks: Path | None = None) -> bool:
    directory = (tasks or tasks_dir()) / queue.DIRECTORY
    return directory.is_dir() and any(directory.glob(f"*{PREPARED_SUFFIX}"))


def find_prepared(task_id: str, run_nonce: str | None = None, *, tasks: Path | None = None) -> dict[str, Any] | None:
    for item in list_prepared(tasks):
        if task_id in {item["task_id"], item.get("current_task_id")} and run_nonce in (None, item["run_nonce"]):
            return item
    return None


def find_by_key(key: str, *, tasks: Path | None = None) -> dict[str, Any] | None:
    return _load_prepared(_prepared_path(f"{key}{PREPARED_SUFFIX}", tasks))


def view(item: Mapping[str, Any]) -> dict[str, Any]:
    """Safe public view for ``dispatch status`` and Monitor (never includes brief text or argv)."""
    return {
        "task_id": item["task_id"],
        "current_task_id": item.get("current_task_id", item["task_id"]),
        "run_nonce": item["run_nonce"],
        "agent": item["agent"],
        "model": item["model"],
        "mode": item["mode"],
        "repo": item["repo"],
        "server": None,
        "submitter": item.get("submitter"),
        "brief_sha256": item["brief_sha256"],
        "queued_at": item["queued_at"],
        "limits": [f"prepared_{item['when']}"],
        "tries": int(item.get("attempts", 0)),
        "cancelling": bool(item.get("cancelling", False)),
        "status": "prepared",
        "waiter_alive": bool(item.get("active_ticket_file")),
        "priority": "prepared",
        "position": 0,
        "writer_run": None,
        "line": None,
        "prepared": True,
        "when": item["when"],
        "deadline": item["deadline"],
        "held_reason": item.get("held_reason"),
        "ticket": item.get("ticket"),
    }


def has_answered_record(item: Mapping[str, Any], *, tasks: Path | None = None) -> bool:
    """True once the prepared item's current attempt has an answered task record (pid or terminal status)."""
    current_id = str(item.get("current_task_id") or item["task_id"])
    record = store.read(current_id, str(item["run_nonce"]), missing_ok=True, tasks_root=tasks)
    return queue._answered(record)


def find_view(task_id: str, run_nonce: str | None = None, *, tasks: Path | None = None) -> dict[str, Any] | None:
    item = find_prepared(task_id, run_nonce, tasks=tasks)
    if item is None or has_answered_record(item, tasks=tasks):
        return None
    return view(item)


def read_verified_brief(item: Mapping[str, Any]) -> bytes:
    """Decode the stored brief bytes and prove they match the hand-in SHA-256."""
    raw_b64 = item.get("brief_b64")
    if not isinstance(raw_b64, str):
        raise ValueError("brief_sha256_mismatch: stored brief is missing")
    try:
        data = base64.b64decode(raw_b64.encode("ascii"), validate=True)
    except ValueError as exc:
        raise ValueError("brief_sha256_mismatch: stored brief is corrupt") from exc
    if store.digest(data) != item.get("brief_sha256"):
        raise ValueError("brief_sha256_mismatch: stored brief digest does not match")
    return data


def _default_notify(recipient: str, body: str, idempotency_key: str) -> bool:
    from lu_machinery.fleet import account_watch

    return account_watch._default_notify(recipient, body, idempotency_key)


def _notify_once(
    item: dict[str, Any],
    key: str,
    body: str,
    *,
    notify: NotifyFn,
) -> bool:
    notified = list(item.get("notified_keys") or [])
    if key in notified:
        return False
    recipient = item.get("submitter")
    target = recipient if isinstance(recipient, str) and _SLUG_RE.fullmatch(recipient) else _DEFAULT_CTO_RECIPIENT
    idem = "pw-" + hashlib.sha256(f"{item['task_id']}:{key}:{target}".encode()).hexdigest()[:24]
    sent = notify(target, body, idem)
    if sent:
        notified.append(key)
        item["notified_keys"] = notified
    return sent


def _record_terminal_unstarted(item: Mapping[str, Any], *, status: str, error: str, refusal_bucket: StartRefusal | None = None) -> None:
    task_id = str(item.get("current_task_id") or item["task_id"])
    run_nonce = str(item["run_nonce"])
    existing = store.read(task_id, missing_ok=True)
    if existing is not None:
        if existing.get("run_nonce") == run_nonce:
            return
        if is_unspawned_terminal_record(existing):
            from lu_machinery.dispatcher import worker

            worker.retire_unspawned_run(existing)
        else:
            return
    from lu_machinery.telemetry import emit

    when = store.now()
    record: dict[str, Any] = {
        "task_id": task_id,
        "run_nonce": run_nonce,
        "agent": item["agent"],
        "model": item["model"],
        "mode": item["mode"],
        "repo": item["repo"],
        "pr": None,
        "pinned_head": None,
        **emit.mint_trace(),
        "schema_version": 2,
        "requested_task_id": item["task_id"],
        "status": status,
        "requested_at": item["queued_at"],
        "started_at": when,
        "finished_at": when,
        "duration_s": 0,
        "pid": None,
        "provider_pgid": None,
        "usage": None,
        "error": error,
        "prepared_work": {
            "when": item["when"],
            "deadline": item["deadline"],
            "attempts": item.get("attempts", 0),
        },
    }
    if status == "failed" and refusal_bucket is not None:
        record["never_started_reason"] = str(refusal_bucket)
        record["error"] = store._format_refusal_error(refusal_bucket, error)
    store._write(store.record_path(task_id), record, exclusive=True)


def record_is_unspawned_retryable(record: Mapping[str, Any], *, tasks_root: Path | None = None) -> bool:
    """True only when a failed/crashed/rate_limited record proves no provider process started.

    A ``cancelled`` record is NEVER retryable (it ends the prepared job instead of restarting it).
    """
    status = record.get("status")
    if status == "cancelled" or status not in ("failed", "crashed", "rate_limited"):
        return False
    if any(record.get(field) is not None for field in (
        "provider_started_at", "provider_exited_at", "first_output_at", "last_output_at",
    )):
        return False
    no_child = "provider_pgid" in record and record["provider_pgid"] is None
    if (no_child and record.get("server") == placement.MAIN and status == "crashed"
            and record.get("usage") in (None, {"claude_usage_unknown_reason": "interrupted_before_usage_collection"})):
        return True
    if record.get("usage") is not None:
        return False
    if (status == "crashed" and record.get("returncode_reason") == "spawn_process_missing"
            and all(record.get(key) is None for key in NEVER_STARTED_LAUNCH_FIELDS)):
        return True
    server = record.get("server")
    if (no_child and isinstance(server, str) and server != placement.MAIN
            and status in ("failed", "crashed") and not record.get("never_started_reason")):
        task_id = record.get("task_id")
        nonce = record.get("run_nonce")
        if isinstance(task_id, str) and isinstance(nonce, str):
            root = tasks_root or store.record_path(task_id).parent
            return placement.refused_before_launch(root, task_id, nonce, server)
        return False
    return (
        is_unspawned_terminal_record(dict(record))
        or classify_never_started_refusal(dict(record))[0]
        or (status in ("failed", "rate_limited")
            and record.get("never_started_reason") in tuple(StartRefusal)
            and no_child)
    )


def record_is_permanent_refusal(record: Mapping[str, Any]) -> bool:
    """True when an unspawned refusal is permanent (policy, brief, or closed card) rather than transient."""
    bucket = str(record.get("never_started_reason") or "")
    if bucket in _PERMANENT_START_REFUSALS:
        return True
    error = str(record.get("error") or "")
    return any(marker in error for marker in (
        "brief_sha256_mismatch", "task_card_unreadable", "worklist requires", "invalid_worklist_route",
        "invalid_agent_model", "invalid_job_kind_for_mode", "invalid_owned_paths",
    ))


def _account_watch_enabled(config: Mapping[str, Any] | None) -> bool:
    from lu_machinery.api import subscriptions

    cfg = subscriptions.pace_config_or_none() if config is None else config
    if not isinstance(cfg, Mapping):
        return False
    watch_cfg = cfg.get("account_watch")
    return isinstance(watch_cfg, Mapping) and watch_cfg.get("enabled") is True


def validate_hand_in(
    *,
    when: object,
    deadline: object,
    agent: str,
    model: str,
    mode: str,
    job_kind: object,
    owned_paths: Sequence[str],
    max_duration_s: float | int,
    now: datetime,
    config: Mapping[str, Any] | None = None,
) -> tuple[str, datetime, int]:
    """Validate prepared-work parameters at hand-in before creating any file."""
    from lu_machinery.dispatcher.checks import check_worklist_job
    from lu_machinery.fleet import account_watch

    if not _account_watch_enabled(config):
        raise ValueError("prepared_work_disabled: account_watch.enabled is false or unreadable in pool_pace.yaml")
    if not isinstance(when, str) or when not in VALID_WHEN:
        raise ValueError(f"prepared_when_invalid: --when must be one of {', '.join(sorted(VALID_WHEN))}")
    parsed_deadline = _moment(deadline)
    if parsed_deadline is None or parsed_deadline <= now:
        raise ValueError("prepared_deadline_invalid: --deadline must be a future timezone-aware ISO-8601 timestamp")
    if isinstance(max_duration_s, bool) or not isinstance(max_duration_s, (int, float)):
        raise ValueError("prepared_duration_invalid: --hard-timeout must be a number of seconds")
    duration = int(max_duration_s)
    if not (account_watch.MIN_DURATION_S <= duration <= account_watch.MAX_DURATION_S):
        raise ValueError(
            f"prepared_duration_invalid: --hard-timeout must be between {account_watch.MIN_DURATION_S} "
            f"and {account_watch.MAX_DURATION_S} seconds"
        )
    check_worklist_job(agent, model, mode, job_kind, list(owned_paths))
    return when, parsed_deadline, duration


def enqueue_prepared(
    *,
    task_id: str,
    argv: Sequence[str],
    cwd: str,
    brief: bytes,
    when: str,
    deadline: str,
    agent: str,
    model: str,
    mode: str,
    repo: str,
    job_kind: str,
    owned_paths: Sequence[str],
    task_card: str | None = None,
    public_card: str | None = None,
    submitter: str | None = None,
    effort: str | None = None,
    asks_state: bool = False,
    max_duration_s: float | int,
    key: str | None = None,
    now: datetime | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Store one validated prepared job in ``admission-queue/<key>.prepared`` under the queue lock."""
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    if not isinstance(task_id, str) or not _SLUG_RE.fullmatch(task_id):
        raise ValueError("prepared_task_id_invalid: --task-id must be a safe token")
    resolved_when, parsed_deadline, duration = validate_hand_in(
        when=when, deadline=deadline, agent=agent, model=model, mode=mode,
        job_kind=job_kind, owned_paths=owned_paths, max_duration_s=max_duration_s, now=clock, config=config,
    )
    if not brief.strip():
        raise ValueError("brief_text_invalid: empty prepared brief")
    brief_sha256 = store.digest(brief)
    job_digest = key or store.digest(json.dumps([
        brief_sha256,
        {"agent": agent, "model": model, "mode": mode, "repo": repo, "owned_path": list(owned_paths),
         "hard_timeout": float(duration), "task_card": task_card},
    ], sort_keys=True).encode())
    filename = f"{job_digest}{PREPARED_SUFFIX}"
    normalized_deadline = _utc(parsed_deadline)
    entry: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "file": filename,
        "key": job_digest,
        "task_id": task_id,
        "current_task_id": task_id,
        "run_nonce": uuid.uuid4().hex,
        "attempts": 0,
        "argv": list(argv),
        "cwd": os.path.abspath(cwd),
        "brief_b64": base64.b64encode(brief).decode("ascii"),
        "brief_sha256": brief_sha256,
        "when": resolved_when,
        "deadline": normalized_deadline,
        "queued_at": _utc(clock),
        "agent": agent,
        "model": model,
        "mode": mode,
        "repo": repo,
        "job_kind": job_kind,
        "owned_paths": list(owned_paths),
        "task_card": task_card,
        "max_duration_s": duration,
        "submitter": submitter or _DEFAULT_CTO_RECIPIENT,
        "effort": effort,
        "ticket": public_card,
        "cancelling": False,
        "held_reason": None,
        "notified_keys": [],
        "active_ticket_file": None,
        **({shown.KEY: shown.STATE} if asks_state else {}),
    }
    with queue._locked():
        # Idempotent join or conflict check against existing prepared jobs.
        for existing in list_prepared():
            if existing["key"] == job_digest:
                if existing.get("cancelling"):
                    raise queue.Conflict(
                        f"start_already_prepared: {existing['task_id']} is being cancelled; submit again once it ended"
                    )
                if asks_state:
                    queue.close_app_view(job_digest)
                return {"joined": True, "already_started": False, "ticket": existing}
            if task_id in {existing["task_id"], existing.get("current_task_id")}:
                raise queue.Conflict(queue._ID_TAKEN)
        # Conflict check against active ordinary admission-queue tickets.
        # A failed ordinary run may still be sending its notice. Retire its ticket with its record.
        prior = store.read(task_id, missing_ok=True)
        retiring = prior.get("run_nonce") if prior and is_unspawned_terminal_record(prior) else None
        for ticket in queue._sweep(retiring=retiring):
            if ticket["file"] == f"{job_digest}.json":
                raise queue.Conflict(
                    f"start_already_queued: {ticket['task_id']} is already queued for this job"
                )
            if ticket["task_id"] == task_id:
                raise queue.Conflict(queue._ID_TAKEN)
        # The sweep can settle a dead waiter, so read the record again before deciding whether to reuse the id.
        previous = store.read(task_id, missing_ok=True)
        if previous is not None:
            if is_unspawned_terminal_record(previous):
                from lu_machinery.dispatcher import worker

                worker.retire_unspawned_run(previous)
            else:
                return {
                    "joined": False,
                    "already_started": True,
                    "task_id": task_id,
                    "run_nonce": previous.get("run_nonce"),
                    "status": previous.get("status"),
                }
        _save_prepared(entry)
    return {"joined": False, "already_started": False, "ticket": entry}


def cancel_prepared(task_id: str, run_nonce: str | None = None) -> dict[str, Any] | None:
    """Cancel a prepared job (and any active queue waiter for it) under the queue lock."""
    if find_prepared(task_id, run_nonce) is None:
        return None
    with queue._locked():
        item = find_prepared(task_id, run_nonce)
        if item is None:
            return None
        item["cancelling"] = True
        _save_prepared(item)
        # Cancel any active .json waiter so it cannot launch or retry.
        active_file = item.get("active_ticket_file")
        if isinstance(active_file, str):
            active = queue._load(queue.directory() / active_file)
            if active is not None:
                active["cancelling"] = True
                queue._save(active)
                if queue._own_record(active) is None:
                    (queue.directory() / active_file).unlink(missing_ok=True)
        current_id = str(item.get("current_task_id") or item["task_id"])
        record = store.read(current_id, item["run_nonce"], missing_ok=True)
        if record is None:
            _record_terminal_unstarted(item, status="cancelled", error="cancelled while prepared")
            _unlink_prepared(item)
            return store.read(current_id, item["run_nonce"])
        rec_status = record.get("status")
        if not (isinstance(rec_status, str) and rec_status in store.ACTIVE):
            _unlink_prepared(item)
            return record
        # Active record exists: leave normal worker.cancel() to stop the running supervisor,
        # while the cancelling mark prevents any further prepared retry.
        return None


def _resolve_verdicts(budget: Mapping[str, Any] | None, now: datetime) -> dict[str, dict[str, Any]]:
    """Consume the single shared verdict from ``pool_pace.pool_verdicts`` (never define a second verdict)."""
    if not isinstance(budget, Mapping) or not pool_pace.is_current(budget, now):
        return {}
    pools = budget.get("pools")
    if not isinstance(pools, Mapping):
        return {}
    return pool_pace.pool_verdicts(pools, now)


def _is_review_reserved(pool_id: str, row: Mapping[str, Any], verdict: Mapping[str, Any]) -> bool:
    return bool(
        verdict.get("reserved_for_reviews") is True
        or row.get("reserved_for_reviews") is True
        or pool_pace.is_review_reserved(pool_id, row)
    )


def pool_expiring_budget(
    pool_id: str,
    row: Mapping[str, Any],
    verdict: Mapping[str, Any],
    *,
    now: datetime,
    config: Mapping[str, Any] | None,
    released_count: int = 0,
    released_pct: float = 0.0,
    observed_prepared_count: int = 0,
) -> dict[str, Any] | None:
    """Return remaining expiring headroom for ``pool_id`` under the 4 overshoot/safety limits, or None.

    Enforces:
      1. Shared verdict must be ``too_slow`` or ``full_speed`` (never ``unknown``, ``used_up``, ``too_fast``).
      2. Never drains ``conserve``/``cto_reserve`` pools or unapproved ``spend_down`` credits, and a
         ``reserved_for_reviews`` pool only while no other account of its kind is usable.
      3. 20-minute stop window, 5-hour session < 85%, in-flight + just-released coverage subtraction, and reset fit.
    """
    from lu_machinery.api import subscriptions
    from lu_machinery.fleet import account_watch

    if pool_id not in account_watch.POOL_ACCOUNT_FLAGS:
        return None
    if row.get("stale") is True or row.get("status") != "cool" or row.get("conserve") is True:
        return None
    pace_reason = row.get("pace_reason")
    if row.get("spend_allowed") is False or (isinstance(pace_reason, str) and pace_reason in _UNUSABLE_PACE_REASONS):
        return None
    if _is_review_reserved(pool_id, row, verdict) and verdict.get("has_fallback") is True:
        return None  # kept for reviews while another account of its kind can take the work, as in pool_pace.choose()
    if row.get("spend_down") is True:
        allowed, _ = account_watch.credit_pool_auto_drain_allowed(pool_id, config)
        if not allowed:
            return None
    state = verdict.get("verdict")
    if state in ("unknown", "used_up", "too_fast"):
        return None
    if not (state == "too_slow" or verdict.get("full_speed") is True):
        return None

    used = pool_pace._used(row)
    reset = _moment(row.get("weekly_resets_at") or row.get("resets_at"))
    if used is None or not 0.0 <= used <= 100.0 or reset is None or reset <= now:
        return None

    hours_left = (reset - now).total_seconds() / 3600.0
    # Limit 1: nothing starts in the last 20 minutes before reset.
    if hours_left <= account_watch.STOP_MINUTES / 60.0:
        return None

    # Limit 2: 5-hour session window at or above 85%.
    raw_session = row.get("session")
    session_used = _number(raw_session.get("used_pct")) if isinstance(raw_session, Mapping) else None
    if session_used is not None and session_used >= account_watch.MAX_SESSION_USED_PCT:
        return None

    # Limit 3: in-flight count must be known; running + just-released jobs must not already cover spendable allowance.
    in_flight = row.get("in_flight")
    if isinstance(in_flight, bool) or not isinstance(in_flight, int) or in_flight < 0:
        return None

    sub_cfg = ((config or {}).get("subscription_pools") or {}).get(pool_id)
    cfg_owner = _number(sub_cfg.get("owner_reserve_pct")) if isinstance(sub_cfg, Mapping) else None
    owner_res = cfg_owner if cfg_owner is not None else (_number(row.get("owner_reserve_pct")) or 0.0)
    floor_pct = subscriptions.protected_balance(row, owner_res)
    extra_reserve = max(0.0, floor_pct - account_watch.MIN_FLOOR_PCT)

    short_only = hours_left <= account_watch.FINAL_WINDOW_HOURS
    keep_pct = (account_watch.STOP_LEFT_PCT if short_only else pool_pace.TARGET_LEFT_PCT) + extra_reserve
    remaining = max(0.0, 100.0 - used)
    spendable_above_keep = remaining - keep_pct
    if spendable_above_keep <= 0.0:
        return None
    per_worker = _CODEX_BURN_RATE if pool_id.startswith("codex") else _DEFAULT_BURN_RATE
    full_speed = bool(verdict.get("full_speed"))
    in_final_window = full_speed or hours_left <= pool_pace.FINAL_DAY_HOURS
    # Limit 3: in the full-speed / final-day drain window, running + just-released workers already
    # covering the remaining spendable allowance stop further releases.
    if in_final_window and (in_flight + released_count) * per_worker * hours_left >= spendable_above_keep:
        return None
    projected_expire = _number(verdict.get("projected_expire_pct"))
    if in_final_window:
        available_pct = spendable_above_keep - (in_flight + released_count) * per_worker * hours_left
        # Also cap by single-pass released_pct so short jobs cannot exceed spendable_above_keep.
        available_pct = min(available_pct, spendable_above_keep - released_pct)
    else:
        # Outside the full-speed window (too_slow): budget against the expiring share (capped by
        # spendable_above_keep), subtracting already-released jobs and any active workers' burn if
        # recent measured burn has not reflected them yet.
        expiring_cap = spendable_above_keep if projected_expire is None else min(spendable_above_keep, projected_expire)
        burn_now = _number(verdict.get("burn_pct_per_hour")) or 0.0
        non_prepared_in_flight = max(0, in_flight - max(0, observed_prepared_count))
        unmeasured_in_flight = non_prepared_in_flight * per_worker if burn_now <= 0.0 else 0.0
        available_pct = expiring_cap - released_pct - unmeasured_in_flight
    if available_pct <= 0.0:
        return None

    max_job_s = hours_left * 3600.0 - account_watch.STOP_MINUTES * 60.0
    if short_only:
        max_job_s = min(max_job_s, float(account_watch.FINAL_MAX_DURATION_S))
    return {
        "pool": pool_id,
        "reset": reset,
        "hours_left": hours_left,
        "short_only": short_only,
        "per_worker": per_worker,
        "available_pct": available_pct,
        "max_job_s": max_job_s,
        "projected_expire_pct": projected_expire or 0.0,
        "full_speed": full_speed,
        "deficit": _number(row.get("pace_deficit_pct_per_hour")) or 0.0,
        "remaining": remaining,
        "released_count": released_count,
    }


def _job_fits_pool(item: Mapping[str, Any], pool_budget: Mapping[str, Any]) -> float | None:
    """Return estimated weekly-percent use if ``item`` fits ``pool_budget`` before reset, else None."""
    from lu_machinery.fleet import account_watch

    duration = int(item["max_duration_s"])
    if duration >= float(pool_budget["max_job_s"]):
        return None
    if pool_budget["short_only"] and duration > account_watch.FINAL_MAX_DURATION_S:
        return None
    est_use_pct = float(pool_budget["per_worker"]) * (duration / 3600.0)
    if est_use_pct >= float(pool_budget["available_pct"]):
        return None
    return est_use_pct


def _launch_argv(item: Mapping[str, Any], pool_id: str) -> list[str]:
    """Build the clean dispatch argv for one released prepared job (no saved caller environment)."""
    from lu_machinery.fleet import account_watch

    flag, account_label = account_watch.POOL_ACCOUNT_FLAGS[pool_id]
    if account_label in account_watch._API_KEY_LABELS:
        raise ValueError(f"api_key_label_refused: {account_label}")
    cmd = [
        "dispatch",
        "--agent", str(item["agent"]),
        "--model", str(item["model"]),
        "--mode", str(item["mode"]),
        "--repo", str(item["repo"]),
        "--worktree",
        "--hard-timeout", str(int(item["max_duration_s"])),
        "--task-id", str(item["current_task_id"]),
        "--prompt", "-",
        "--job-kind", str(item["job_kind"]),
        "--initiator", str(item.get("submitter") or _DEFAULT_CTO_RECIPIENT),
        flag, account_label,
        "--account-reason", f"prepared expiring {pool_id}",
    ]
    if item.get("effort"):
        cmd.extend(["--effort", str(item["effort"])])
    if item.get("task_card"):
        cmd.extend(["--task-card", str(item["task_card"])])
    if shown.KEY in item:
        cmd.extend(["--app-shows", shown.STATE])
    paths = list(item.get("owned_paths") or ())
    for path in paths:
        cmd.append(f"--owned-path={path}")
    if paths:
        cmd.append("--refuse-on-overlap")
    return cmd


def _reconcile_item_locked(
    item: dict[str, Any],
    *,
    now: datetime,
    notify: NotifyFn,
) -> str:
    """Reconcile one prepared job under ``queue._locked()``.

    Returns one of: ``"ready"``, ``"active"``, ``"started"``, ``"cancelled"``,
    ``"expired"``, ``"permanent_refusal"``, ``"retries_exhausted"``, ``"held"``.
    """
    from lu_machinery.dispatcher import worker

    task_id = str(item["task_id"])
    current_id = str(item.get("current_task_id") or task_id)
    run_nonce = str(item["run_nonce"])

    if item.get("cancelling"):
        active_file = item.get("active_ticket_file")
        if isinstance(active_file, str):
            (queue.directory() / active_file).unlink(missing_ok=True)
        if store.read(current_id, run_nonce, missing_ok=True) is None:
            _record_terminal_unstarted(item, status="cancelled", error="cancelled while prepared")
        _unlink_prepared(item)
        return "cancelled"

    record = store.read(current_id, run_nonce, missing_ok=True)
    if record is not None:
        if record.get("provider_started_at") is not None:
            _unlink_prepared(item)
            return "started"
        rec_status = record.get("status")
        if isinstance(rec_status, str) and rec_status in store.ACTIVE:
            with contextlib.suppress(OSError, ValueError):
                record = worker._observe(record)
            if record.get("provider_started_at") is not None:
                _unlink_prepared(item)
                return "started"
            rec_status = record.get("status")
            if isinstance(rec_status, str) and rec_status in store.ACTIVE:
                return "active"
        if record.get("status") == "cancelled":
            # Cancelled during launch: never restart.
            _unlink_prepared(item)
            return "cancelled"
        if record_is_unspawned_retryable(record):
            if record_is_permanent_refusal(record):
                _notify_once(
                    item,
                    f"refused:{current_id}:{run_nonce}",
                    f"Prepared work {task_id} was permanently refused ({record.get('error') or 'refused'}) and dropped.",
                    notify=notify,
                )
                _unlink_prepared(item)
                return "permanent_refusal"
            is_overlap_race = "owned_path_overlap_refused" in str(record.get("error") or "")
            attempts = int(item.get("attempts", 0))
            if not is_overlap_race:
                attempts += 1
                if attempts >= MAX_UNSPAWNED_RETRIES:
                    _notify_once(
                        item,
                        f"exhausted:{task_id}",
                        f"Prepared work {task_id} failed to start after {attempts} unspawned attempts; stopping.",
                        notify=notify,
                    )
                    _unlink_prepared(item)
                    return "retries_exhausted"
            # Retryable unspawned failure/crash (or raced owned-path overlap): mint a fresh nonce.
            next_nonce = uuid.uuid4().hex
            next_id = current_id
            if is_unspawned_terminal_record(record):
                with contextlib.suppress(OSError, ValueError):
                    worker.retire_unspawned_run(record)
            if store.read(next_id, missing_ok=True) is not None:
                suffix_n = attempts + 1
                while store.read(f"{task_id}-r{suffix_n}", missing_ok=True) is not None:
                    suffix_n += 1
                next_id = f"{task_id}-r{suffix_n}"
            item.update(
                attempts=attempts,
                current_task_id=next_id,
                run_nonce=next_nonce,
                active_ticket_file=None,
                released_pool=None,
                released_est_pct=None,
                released_at=None,
            )
            _save_prepared(item)
        else:
            deadline = _moment(item.get("deadline"))
            if deadline is None or now >= deadline:
                _notify_once(
                    item,
                    f"expired:{task_id}",
                    f"Prepared work {task_id} reached its deadline ({item.get('deadline')}) while held on an "
                    "uncertain attempt and expired.",
                    notify=notify,
                )
                _unlink_prepared(item)
                return "expired"
            reason = f"uncertain_attempt:{current_id}:{record.get('status')}"
            item["held_reason"] = reason
            _notify_once(
                item,
                f"held:{current_id}:{run_nonce}",
                f"Prepared work {task_id} ({current_id}) ended with status {record.get('status')} without proof that "
                "nothing ran; holding the job without retry.",
                notify=notify,
            )
            _save_prepared(item)
            return "held"

    # Check whether an ordinary .json waiter is currently alive for this prepared job.
    active_file = item.get("active_ticket_file")
    if isinstance(active_file, str):
        active_ticket = queue._load(queue.directory() / active_file, item["run_nonce"])
        if active_ticket is not None and queue._alive(active_ticket):
            return "active"
        item.update(active_ticket_file=None, released_pool=None, released_est_pct=None, released_at=None)
        _save_prepared(item)

    deadline = _moment(item.get("deadline"))
    if deadline is None or now >= deadline:
        if not item.get("held_reason"):
            _record_terminal_unstarted(
                item,
                status="cancelled",
                error="prepared_deadline_expired: deadline passed before an eligible expiring account started the job",
            )
        _notify_once(
            item,
            f"expired:{task_id}",
            f"Prepared work {task_id} reached its deadline ({item.get('deadline')}) unstarted and expired.",
            notify=notify,
        )
        _unlink_prepared(item)
        return "expired"

    if item.get("held_reason"):
        return "held"
    return "ready"


def expire_due(*, now: datetime | None = None, notify_fn: NotifyFn | None = None) -> list[str]:
    """Expire any prepared jobs whose deadline has passed, notifying their submitters."""
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    notify = notify_fn or _default_notify
    expired: list[str] = []
    with queue._locked():
        for item in list_prepared():
            if _reconcile_item_locked(item, now=clock, notify=notify) == "expired":
                expired.append(str(item["task_id"]))
    return expired


_PREPARED_STRIPPED_ENV = frozenset({
    "LEARN_UKRAINIAN_DISPATCH_TASK_ID",
    "LEARN_UKRAINIAN_RUN_NONCE",
    "LEARN_UKRAINIAN_DISPATCH_RUN_NONCE",
    "LU_DISPATCH_RUN_NONCE",
    "LU_PLACED_LAUNCH",
    "LU_PLACED_WORKTREE",
    "LU_ADMISSION_TICKET",
    "TRACEPARENT",
    "TRACESTATE",
    "LU_RUN_ID",
    "LU_SESSION_ID",
    "LU_TELEMETRY_SOURCE",
    "SESSION_HANDOFF_AGENT",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "LU_TURN_NONCE",
    "LU_PARENT_TASK_ID",
    "LU_PARENT_RUN_NONCE",
})


def _prepared_waiter_env() -> dict[str, str]:
    """Environment for a prepared waiter: drop the sweeper's run, turn, trace, and session identity."""
    return {key: val for key, val in os.environ.items() if key not in _PREPARED_STRIPPED_ENV}


def _release_to_waiter_locked(
    item: dict[str, Any],
    pool_id: str,
    brief: bytes,
    *,
    now: datetime,
    est_use_pct: float,
) -> dict[str, Any]:
    """Create the ordinary ``admission-queue/<key>.json`` ticket and spawn the existing waiter. Under ``queue._locked()``."""
    from lu_machinery.dispatcher.worker import _identity
    from lu_machinery.orchestration import dispatch_admission

    launch_argv = _launch_argv(item, pool_id)
    ticket_file = f"{item['key']}.json"
    ticket: dict[str, Any] = {
        "agent": item["agent"],
        "model": item["model"],
        "mode": item["mode"],
        "repo": item["repo"],
        "pr": None,
        "branch": None,
        "pinned_head": None,
        "file": ticket_file,
        "task_id": item["current_task_id"],
        "run_nonce": item["run_nonce"],
        "brief_sha256": item["brief_sha256"],
        "server": None,
        "servers": [placement.MAIN],
        "write": item["mode"] in dispatch_admission.WRITE_CAPABLE_MODES,
        "review": False,
        "submitter": item.get("submitter"),
        "writer_run": None,
        "queued_at": _utc(now),
        "tries": 0,
        "ticket": item.get("ticket"),
        "cancelling": False,
        "limits": [f"prepared_{item['when']}"],
        "waits_for": [],
        "unfit": {},
        "meter": None,
        "holds_back": False,
        "holds_turn": False,
        "for_turn": False,
        "line": None,
        "refusal_reason": None,
        "never_started_reason": str(StartRefusal.CAPACITY),
        "prepared_file": item["file"],
        "prepared_when": item["when"],
        "prepared_deadline": item["deadline"],
        "prepared_pool": pool_id,
    }
    payload = json.dumps({
        "argv": launch_argv,
        "cwd": str(queue.tasks_dir()),  # also safe for an older waiter that restores this field
        "brief": base64.b64encode(brief).decode("ascii"),
    }).encode("utf-8")
    process = queue._spawn(ticket, env=_prepared_waiter_env())
    ticket.update(pid=process.pid, process_start=_identity(process.pid))
    queue._save(ticket)
    try:
        with cast("IO[bytes]", process.stdin) as pipe:
            pipe.write(payload)
    except OSError:
        (queue.directory() / ticket_file).unlink(missing_ok=True)
        raise
    item["active_ticket_file"] = ticket_file
    item["released_pool"] = pool_id
    item["released_est_pct"] = round(float(est_use_pct), 4)
    item["released_at"] = _utc(now)
    _save_prepared(item)
    return ticket


def _paths_conflict(repo: str, paths: Sequence[str], claimed: Sequence[tuple[str, list[str]]]) -> bool:
    if not paths:
        return False
    from lu_machinery.dispatcher.checks import _paths_overlap

    return any(
        other_repo == repo and any(_paths_overlap(path, other) for path in paths for other in other_paths)
        for other_repo, other_paths in claimed
    )


def _rank_pool(info: Mapping[str, Any]) -> tuple[int, float, float, str]:
    """Earliest reset first (full-speed first), then higher expiring share / deficit."""
    reset = cast("datetime", info["reset"])
    return (
        0 if info["full_speed"] else 1,
        reset.timestamp(),
        -float(info["projected_expire_pct"]),
        str(info["pool"]),
    )


def _collect_live_releases_locked(
    snap_generated_at: datetime | None,
    *,
    exclude_file: str | None = None,
) -> tuple[dict[str, int], dict[str, float], dict[str, int], list[tuple[str, list[str]]]]:
    """Collect active/running prepared burn and write scopes under ``queue._locked()``.

    - ``released_pct`` always charges every active prepared waiter and every running prepared task
      until it ends, regardless of snapshot ``generated_at`` (so refreshed ``too_slow`` snapshots
      with positive burn never forget running prepared work).
    - ``released_count`` counts only waiters/starts not yet reflected in snapshot ``in_flight``,
      avoiding double-counting ``(in_flight + released_count)`` in the final-day window.
    - ``observed_prepared_count`` counts running prepared tasks already reflected in snapshot
      ``in_flight`` so ``unmeasured_in_flight`` does not double-charge them when ``burn_now == 0``.
    """
    from lu_machinery.fleet import account_watch

    released_count: dict[str, int] = {}
    released_pct: dict[str, float] = {}
    observed_prepared: dict[str, int] = {}
    claimed_scopes: list[tuple[str, list[str]]] = []
    counted_ids: set[str] = set()

    def _charge(pool_id: str, est_pct: float, task_id: str, *, in_snapshot: bool) -> None:
        if task_id in counted_ids:
            return
        counted_ids.add(task_id)
        released_pct[pool_id] = released_pct.get(pool_id, 0.0) + max(0.0, est_pct)
        if in_snapshot:
            observed_prepared[pool_id] = observed_prepared.get(pool_id, 0) + 1
        else:
            released_count[pool_id] = released_count.get(pool_id, 0) + 1

    for other in list_prepared():
        if exclude_file is not None and other.get("file") == exclude_file:
            continue
        current_id = str(other.get("current_task_id") or other["task_id"])
        rec = store.read(current_id, str(other["run_nonce"]), missing_ok=True)
        rec_status = rec.get("status") if isinstance(rec, Mapping) else None
        rec_active = isinstance(rec_status, str) and rec_status in store.ACTIVE
        waiter_alive = False
        active_file = other.get("active_ticket_file")
        if isinstance(active_file, str):
            active_ticket = queue._load(queue.directory() / active_file, str(other["run_nonce"]))
            waiter_alive = active_ticket is not None and queue._alive(active_ticket)
        if not waiter_alive and not rec_active:
            continue
        pool_id = other.get("released_pool")
        est_pct = _number(other.get("released_est_pct"))
        released_at = _moment(other.get("released_at"))
        in_snapshot = (
            rec is not None
            and snap_generated_at is not None
            and released_at is not None
            and released_at < snap_generated_at
        )
        if isinstance(pool_id, str) and est_pct is not None:
            _charge(pool_id, est_pct, current_id, in_snapshot=in_snapshot)
        paths, _ = scope.with_generated_outputs(list(other.get("owned_paths") or ()), other["repo"])
        if paths:
            claimed_scopes.append((str(other["repo"]), paths))

    # Also include active prepared tasks whose .prepared file was already removed on provider_started_at.
    prefix = "prepared expiring "
    with contextlib.suppress(OSError, ValueError):
        for rec in store.list_tasks(statuses=frozenset(store.ACTIVE)):
            choice = rec.get("account_choice")
            reason = choice.get("reason") if isinstance(choice, Mapping) else rec.get("account_reason")
            if not isinstance(reason, str) or not reason.startswith(prefix):
                continue
            pool_id = reason[len(prefix):].strip()
            if not pool_id:
                continue
            tid = str(rec.get("task_id") or "")
            started_at = _moment(rec.get("provider_started_at") or rec.get("started_at"))
            in_snapshot = (
                snap_generated_at is not None
                and started_at is not None
                and started_at < snap_generated_at
            )
            dur = _number(rec.get("hard_timeout")) or float(account_watch.MAX_DURATION_S)
            per_worker = _CODEX_BURN_RATE if pool_id.startswith("codex") else _DEFAULT_BURN_RATE
            _charge(pool_id, (dur / 3600.0) * per_worker, tid, in_snapshot=in_snapshot)

    return released_count, released_pct, observed_prepared, claimed_scopes


def sweep(
    *,
    budget: Mapping[str, Any] | None = None,
    budget_fn: Callable[[], Mapping[str, Any] | None] | None = None,
    config: Mapping[str, Any] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    notify_fn: NotifyFn | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reconcile prepared jobs and release all eligible ones into existing queue waiters.

    Runs at hand-in and via ``python -m lu_machinery.dispatcher.prepared_work sweep`` (the
    account-watch timer runs it every ten minutes). Re-checks snapshot freshness and the four
    overshoot limits before every release, subtracting estimated burn of running and
    just-released jobs across consecutive and concurrent sweeps instead of using 1-per-pool or
    2-per-tick caps.
    """
    from lu_machinery.api import subscriptions
    from lu_machinery.dispatcher import checks
    from lu_machinery.fleet import account_watch

    clock = now_fn or (lambda: datetime.now(UTC))
    notify = notify_fn or _default_notify
    read_budget = budget_fn or (lambda: budget if budget is not None else _read_budget_safe())
    cfg = subscriptions.pace_config_or_none() if config is None else config
    report: dict[str, Any] = {
        "evaluated_at": _utc(clock()),
        "enabled": _account_watch_enabled(cfg),
        "reconciled": [],
        "released": [],
        "skipped": [],
    }

    ready_files: list[str] = []
    with queue._locked():
        now = clock().astimezone(UTC)
        for item in list_prepared():
            outcome = _reconcile_item_locked(item, now=now, notify=notify)
            if outcome == "ready":
                ready_files.append(str(item["file"]))
            else:
                report["reconciled"].append({"task_id": item["task_id"], "outcome": outcome})

    if not report["enabled"] or not ready_files:
        return report

    dry_count: dict[str, int] = {}
    dry_pct: dict[str, float] = {}
    dry_scopes: list[tuple[str, list[str]]] = []

    for filename in ready_files:
        now = clock().astimezone(UTC)
        # Recheck snapshot age and verdicts before EVERY release (Point 8).
        snap = read_budget()
        verdicts = _resolve_verdicts(snap, now)
        pools = snap.get("pools") if isinstance(snap, Mapping) and isinstance(snap.get("pools"), Mapping) else {}
        if not verdicts or not isinstance(pools, Mapping):
            report["skipped"].append({"file": filename, "reason": "budget_unavailable_or_stale"})
            break

        snap_gen = _moment(snap.get("generated_at")) if isinstance(snap, Mapping) else None

        with queue._locked():
            loaded = _load_prepared(_prepared_path(filename))
            if loaded is None:
                continue
            item = loaded
            outcome = _reconcile_item_locked(item, now=now, notify=notify)
            if outcome != "ready":
                report["reconciled"].append({"task_id": item["task_id"], "outcome": outcome})
                continue
            try:
                brief = read_verified_brief(item)
            except ValueError as exc:
                _record_terminal_unstarted(item, status="failed", error=str(exc), refusal_bucket=StartRefusal.SETUP)
                _notify_once(item, f"corrupt:{item['task_id']}", f"Prepared work {item['task_id']} failed brief verification ({exc}).", notify=notify)
                _unlink_prepared(item)
                report["reconciled"].append({"task_id": item["task_id"], "outcome": "permanent_refusal"})
                continue

            # Rebuild live burn and scope seeds under the queue lock before every release so
            # concurrent sweeps and refreshed snapshots never miss already-released work.
            released_count, released_pct, observed_prepared, claimed_scopes = _collect_live_releases_locked(
                snap_gen, exclude_file=filename,
            )
            if dry_run:
                for pool_k, cnt in dry_count.items():
                    released_count[pool_k] = released_count.get(pool_k, 0) + cnt
                for pool_k, pct in dry_pct.items():
                    released_pct[pool_k] = released_pct.get(pool_k, 0.0) + pct
                claimed_scopes = [*claimed_scopes, *dry_scopes]

            paths, _ = scope.with_generated_outputs(list(item.get("owned_paths") or ()), item["repo"])
            live_overlap = (
                bool(paths)
                and bool(checks.owned_path_overlap(paths, str(item["current_task_id"]), str(item["repo"]))[0])
            )
            if _paths_conflict(str(item["repo"]), paths, claimed_scopes) or live_overlap:
                report["skipped"].append({"task_id": item["task_id"], "reason": "owned_path_overlap"})
                continue

            # Evaluate all matching pools against the 4 limits with running + just-released burn subtracted.
            candidates: list[tuple[dict[str, Any], float]] = []
            for pool_id, row in pools.items():
                if not isinstance(pool_id, str) or not isinstance(row, Mapping):
                    continue
                if not account_watch.pool_matches_item(pool_id, item):
                    continue
                verdict = verdicts.get(pool_id) or {"verdict": "unknown"}
                pbudget = pool_expiring_budget(
                    pool_id, row, verdict, now=now, config=cfg,
                    released_count=released_count.get(pool_id, 0),
                    released_pct=released_pct.get(pool_id, 0.0),
                    observed_prepared_count=observed_prepared.get(pool_id, 0),
                )
                if pbudget is None:
                    continue
                est_use = _job_fits_pool(item, pbudget)
                if est_use is not None:
                    candidates.append((pbudget, est_use))

            if not candidates:
                report["skipped"].append({"task_id": item["task_id"], "reason": "no_expiring_pool_fits"})
                continue

            chosen_budget, est_use = min(candidates, key=lambda pair: _rank_pool(pair[0]))
            pool_id = str(chosen_budget["pool"])
            if dry_run:
                report["released"].append({
                    "task_id": item["current_task_id"],
                    "pool": pool_id,
                    "est_use_pct": round(est_use, 3),
                    "dry_run": True,
                })
                dry_count[pool_id] = dry_count.get(pool_id, 0) + 1
                dry_pct[pool_id] = dry_pct.get(pool_id, 0.0) + est_use
                if paths:
                    dry_scopes.append((str(item["repo"]), paths))
            else:
                ticket = _release_to_waiter_locked(item, pool_id, brief, now=now, est_use_pct=est_use)
                report["released"].append({
                    "task_id": ticket["task_id"],
                    "run_nonce": ticket["run_nonce"],
                    "pool": pool_id,
                    "est_use_pct": round(est_use, 3),
                })

    return report


def _read_budget_safe() -> Mapping[str, Any] | None:
    try:
        return pool_selector.read_budget()
    except (OSError, ValueError):
        return None


def waiter_should_continue(
    ticket: Mapping[str, Any],
    *,
    budget: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    notify_fn: NotifyFn | None = None,
) -> bool:
    """Recheck prepared condition and deadline before each waiter attempt (Point 3 & Point 8).

    Returns False when the condition/deadline/config no longer holds (caller unlinks its ``.json``
    ticket and exits cleanly without writing a failure record).
    """
    prepared_file = ticket.get("prepared_file")
    if not isinstance(prepared_file, str):
        return True
    from lu_machinery.api import subscriptions

    clock = (now or datetime.now(UTC)).astimezone(UTC)
    notify = notify_fn or _default_notify
    cfg = subscriptions.pace_config_or_none() if config is None else config
    if not _account_watch_enabled(cfg):
        return False

    with queue._locked():
        item = _load_prepared(_prepared_path(prepared_file))
        if item is None or item.get("cancelling"):
            return False
        deadline = _moment(item.get("deadline"))
        if deadline is None or clock >= deadline:
            _reconcile_item_locked(item, now=clock, notify=notify)
            return False

    pool_id = ticket.get("prepared_pool")
    if not isinstance(pool_id, str):
        return False
    snap = _read_budget_safe() if budget is None else budget
    verdicts = _resolve_verdicts(snap, clock)
    pools = snap.get("pools") if isinstance(snap, Mapping) and isinstance(snap.get("pools"), Mapping) else {}
    row = pools.get(pool_id) if isinstance(pools, Mapping) else None
    if not isinstance(row, Mapping) or pool_id not in verdicts:
        return False
    pbudget = pool_expiring_budget(pool_id, row, verdicts[pool_id], now=clock, config=cfg)
    if pbudget is None:
        return False
    return _job_fits_pool(item, pbudget) is not None


def clear_active_waiter_locked(ticket: Mapping[str, Any]) -> None:
    """Clear the waiter pointer when a prepared waiter stands down cleanly. Under ``queue._locked()``."""
    prepared_file = ticket.get("prepared_file")
    if not isinstance(prepared_file, str):
        return
    item = _load_prepared(_prepared_path(prepared_file))
    if item is not None and item.get("active_ticket_file") == ticket.get("file"):
        item.update(active_ticket_file=None, released_pool=None, released_est_pct=None, released_at=None)
        _save_prepared(item)


def after_waiter_exit(
    ticket: Mapping[str, Any],
    *,
    now: datetime | None = None,
    notify_fn: NotifyFn | None = None,
) -> str | None:
    """Reconcile the parent ``.prepared`` file once its waiter process finishes."""
    prepared_file = ticket.get("prepared_file")
    if not isinstance(prepared_file, str):
        return None
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    notify = notify_fn or _default_notify
    with queue._locked():
        item = _load_prepared(_prepared_path(prepared_file))
        if item is None:
            return None
        return _reconcile_item_locked(item, now=clock, notify=notify)


_ALLOWED_HAND_IN_ARGS = frozenset({
    "command",
    "agent",
    "model",
    "mode",
    "repo",
    "worktree",
    "hard_timeout",
    "task_id",
    "prompt",
    "prompt_file",
    "job_kind",
    "task_card",
    "owned_path",
    "initiator",
    "effort",
    "when",
    "deadline",
    "dry_run",
    "refuse_on_overlap",
})


def _dispatch_parser_defaults() -> dict[str, Any]:
    """Return ``{dest: default}`` for every option on the ``dispatch`` subcommand parser."""
    from lu_machinery.dispatcher import cli

    parser = cli.build_parser()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, Mapping) and "dispatch" in choices:
            sub = choices["dispatch"]
            return {act.dest: act.default for act in sub._actions if act.dest != "help"}
    return {}


def _unsupported_hand_in_options(args: argparse.Namespace) -> list[str]:
    """Return every non-default CLI option outside the allowlist carried by ``_launch_argv``."""
    defaults = _dispatch_parser_defaults()
    unsupported: list[str] = []
    for dest, value in sorted(vars(args).items()):
        if dest == "worktree":
            # Bare --worktree sets const=""; an explicit path cannot be carried by _launch_argv().
            if isinstance(value, str) and value:
                unsupported.append("--worktree=<path>")
            continue
        if dest in _ALLOWED_HAND_IN_ARGS:
            continue
        default = defaults.get(dest, argparse.SUPPRESS)
        if default is argparse.SUPPRESS or value != default:
            unsupported.append(f"--{dest.replace('_', '-')}")
    return unsupported


def handle_cli_hand_in(
    args: argparse.Namespace,
    *,
    agent: str,
    repo_info: Mapping[str, Any],
    task_id: str,
    brief_bytes: bytes,
    raw_argv: Sequence[str],
    public_card: str | None,
    job_kind: object,
    asks_state: bool = False,
) -> int:
    """Validate and store a ``dispatch --when expiring --deadline ...`` hand-in, then run ``sweep()``."""
    from lu_machinery.dispatcher import checks
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV

    when = getattr(args, "when", None)
    deadline = getattr(args, "deadline", None)
    if (when is None) != (deadline is None):
        raise ValueError("prepared_work_options: --when and --deadline must be provided together")
    unsupported = _unsupported_hand_in_options(args)
    if unsupported:
        raise ValueError(
            "prepared_work_refused: prepared work accepts only the worklist form "
            f"(--job-kind, --task-card, --owned-path for writers); unsupported option(s): {', '.join(unsupported)}"
        )
    if not args.task_card:
        raise ValueError("prepared_work_refused: --when requires an open --task-card")
    if args.mode not in ("read-only", "workspace-write"):
        raise ValueError("prepared_work_refused: prepared work supports only read-only and workspace-write modes")

    clock = datetime.now(UTC)
    resolved_when, parsed_deadline, duration = validate_hand_in(
        when=when, deadline=deadline, agent=agent, model=args.model, mode=args.mode,
        job_kind=job_kind, owned_paths=list(args.owned_path or ()),
        max_duration_s=args.hard_timeout, now=clock,
    )
    checks.check_task_card(args.task_card, [], repo_info.get("github"), require_open_issue=True)

    submitter = args.initiator or os.environ.get(TASK_ID_ENV) or _DEFAULT_CTO_RECIPIENT
    key = queue.job_key(args, agent, str(repo_info["key"]), store.digest(brief_bytes), account=None)
    if args.dry_run:
        print(json.dumps({
            "prepared": True,
            "when": resolved_when,
            "deadline": _utc(parsed_deadline),
            "task_id": task_id,
            "agent": agent,
            "model": args.model,
            "mode": args.mode,
            "repo": repo_info["key"],
            "job_kind": job_kind,
            "owned_paths": list(args.owned_path or ()),
            "max_duration_s": duration,
            "brief_sha256": store.digest(brief_bytes),
        }, indent=2))
        return 0

    result = enqueue_prepared(
        task_id=task_id,
        argv=raw_argv,
        cwd=os.getcwd(),
        brief=brief_bytes,
        when=resolved_when,
        deadline=_utc(parsed_deadline),
        agent=agent,
        model=args.model,
        mode=args.mode,
        repo=str(repo_info["key"]),
        job_kind=str(job_kind),
        owned_paths=list(args.owned_path or ()),
        task_card=args.task_card,
        public_card=public_card,
        submitter=submitter,
        effort=getattr(args, "effort", None),
        asks_state=asks_state,
        max_duration_s=duration,
        key=key,
        now=clock,
    )
    if result["already_started"]:
        print(
            f"dispatcher: prepared job {task_id} already exists as {result['status']}; treated as started",
            file=sys.stderr,
        )
        print(task_id, result.get("run_nonce") or "", sep="\n")
        return 0

    ticket = result["ticket"]
    if not result["joined"]:
        with contextlib.suppress(OSError, ValueError):
            sweep()
    print(
        f"dispatcher: {'already prepared' if result['joined'] else 'prepared'} "
        f"(when={ticket['when']}, deadline={ticket['deadline']}); "
        f"`dispatch cancel {ticket['task_id']}` drops it",
        file=sys.stderr,
    )
    print(ticket["task_id"], ticket["run_nonce"], sep="\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.dispatcher.prepared_work",
        description="Inspect or sweep prepared work stored in admission-queue/.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sw = sub.add_parser("sweep", help="Reconcile prepared jobs and release eligible ones to queue waiters")
    sw.add_argument("--dry-run", action="store_true", help="Evaluate without spawning waiters")
    ls = sub.add_parser("list", help="List prepared jobs")
    ls.add_argument("--json", action="store_true", help="Emit JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "list":
        rows = [view(item) for item in list_prepared()]
        if args.json:
            print(json.dumps(rows, indent=2, sort_keys=True))
        else:
            for row in rows:
                print(f"{row['task_id']}\t{row['agent']}/{row['model']}\twhen={row['when']}\tdeadline={row['deadline']}")
        return 0
    report = sweep(dry_run=args.dry_run)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
