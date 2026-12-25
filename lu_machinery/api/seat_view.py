"""Unified per-seat Monitor read view: one sub-second call for every coordinator (#3584).

Serves ``GET /api/state/seat/v1?seat=<name>`` (schema ``state-seat.v1``) strictly from stored
Monitor snapshots and bounded local/loopback readers — no GitHub HTTP calls, no provider API
calls, no subprocesses on the request path, and no second state store.

Sections returned:
  * ``accounts``        Unified per-account verdict from :func:`pool_pace.account_verdict`.
  * ``inbox``           Unread Fleet Comms deliveries and who waits for an answer (body-free).
  * ``tasks``           Running, queued, and recently ended tasks of that seat.
  * ``pull_requests``   Open pull requests of that seat with what each one waits for.
  * ``pages``           Content pages with a missing or invalid workflow step.
  * ``owner_questions`` Open questions waiting on the owner.
  * ``servers``         Load, memory, disk, and live worker counts of both servers.

Every section isolates its own reader errors and reports ``state`` (``fresh``, ``stale``,
``partial``, or ``unknown``) with an explicit ``reason`` when missing, unreadable, or stale.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import (
    delegate_router,
    fleet_router,
    fleet_workers_router,
    git_hygiene_router,
    journal_router,
    page_life,
    page_life_router,
    panel_values,
    state_router,
    subscriptions,
    telemetry_router,
)
from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.api.state_helpers import (
    cache_get_stored,
    cache_set,
    ctx_scoped_ttl_key,
    schedule_cache_refresh,
)
from lu_machinery.control_plane import storage
from lu_machinery.dispatcher import placement, pool_pace
from lu_machinery.fleet_comms.efficiency_metrics import load_fleet_seat_roster
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError
from lu_machinery.lib.readonly_sqlite import is_sqlite_connection

router = APIRouter(tags=["state"])

SCHEMA = "state-seat.v1"
SECTIONS = (
    "accounts",
    "inbox",
    "tasks",
    "pull_requests",
    "pages",
    "owner_questions",
    "servers",
)

_SEAT_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
_NO_STORE = {"Cache-Control": "no-store"}

_SERVERS_CACHE_TTL_S = 15.0  # not-a-parameter: short loopback Prometheus cache for sub-second seat view
_SERVERS_STALE_AFTER_S = 120.0  # not-a-parameter: two 60 s scrape cycles
_OWNER_QUESTIONS_FRESH_S = 90.0  # not-a-parameter: matches orient_steering.OWNER_WAITS_FRESH_S
_INBOX_FRESH_S = 60.0  # not-a-parameter: matches fleet_router.PANEL_FRESHNESS_BOUND_S

_MAX_INBOX_ITEMS = 25  # not-a-parameter: bounded summary cap
_MAX_TASK_ITEMS = 50  # not-a-parameter: bounded summary cap
_MAX_ENDED_ITEMS = 25  # not-a-parameter: bounded summary cap
_MAX_PR_ITEMS = 50  # not-a-parameter: bounded summary cap
_MAX_PAGE_ITEMS = 25  # not-a-parameter: bounded summary cap
_MAX_OWNER_ITEMS = 25  # not-a-parameter: bounded summary cap

_VERDICT_PRIORITY: dict[str, int] = {
    "too_fast": 0,
    "too_slow": 1,
    "unknown": 2,
    "ok": 3,
    "used_up": 4,
}

_PR_STATES_ORDER: tuple[str, ...] = (
    "ci_fix",
    "merge_conflict",
    "enqueue",
    "review_fixes",
    "behind_base",
    "review",
    "ci",
    "merge_queue",
    "draft",
    "unknown",
)
_PR_ORDER: dict[str, int] = {name: idx for idx, name in enumerate(_PR_STATES_ORDER)}

_PR_WAIT_LABELS: dict[str, str] = {
    "ci_fix": "failing checks",
    "merge_conflict": "merge conflict",
    "enqueue": "ready to enqueue",
    "review_fixes": "review changes requested",
    "behind_base": "behind base branch",
    "review": "independent review",
    "ci": "checks running",
    "merge_queue": "merge queue",
    "draft": "draft",
    "unknown": "status unknown",
}

_DATABASE_ERRORS: tuple[type[Exception], ...] = (sqlite3.Error,)
try:
    from psycopg import Error as PostgresError
except ModuleNotFoundError as exc:
    if exc.name != "psycopg":
        raise
else:
    _DATABASE_ERRORS += (PostgresError,)

_INBOX_ERRORS: tuple[type[Exception], ...] = (
    PlaneRootAnchorError,
    storage.ControlPlaneError,
    OSError,
    ValueError,
    *_DATABASE_ERRORS,
)
_SECTION_ERRORS: tuple[type[Exception], ...] = (
    RuntimeError,
    KeyError,
    TypeError,
    AttributeError,
    LookupError,
    *_INBOX_ERRORS,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _age_s(observed_at: str | None, now: datetime) -> float | None:
    moment = _parse_iso(observed_at)
    if moment is None:
        return None
    return round(max(0.0, (now - moment).total_seconds()), 1)


def _is_cto_seat(seat: str) -> bool:
    return seat == "cto" or seat.endswith("-cto")


def _seat_recipients(seat: str) -> list[str]:
    """Return the Fleet Comms recipient identifiers belonging to ``seat``."""
    recipients: list[str] = [seat]
    try:
        seats, _driver_status, _external_status = load_fleet_seat_roster()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return recipients
    for entry in seats:
        if entry.seat == seat or seat in entry.recipients:
            for item in entry.recipients:
                if item not in recipients:
                    recipients.append(item)
            if entry.seat not in recipients:
                recipients.append(entry.seat)
    return recipients


def _pool_in_flight(ctx: MonitorContext) -> dict[str, int] | None:
    reading = delegate_router.active_snapshot(ctx).read_stored(wake=False)
    if reading is None:
        return None
    active, age = reading
    if age > git_hygiene_router.LIVE_WORKERS_MAX_AGE_S or not isinstance(active, Mapping):
        return None
    tasks = active.get("tasks")
    if not isinstance(tasks, list):
        return None
    counts: dict[str, int] = {}
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        agent = state_router.normalize_seat(task.get("agent"))
        if agent and (pool := state_router._in_flight_pool_key(agent, dict(task), None)):
            counts[pool] = counts.get(pool, 0) + 1
    return counts


def _accounts_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Unified verdict per subscription account from :func:`pool_pace.account_verdict`."""
    snapshot = subscriptions.subscriptions_snapshot(now=now)
    config = subscriptions.pace_config_or_none()
    states = subscriptions.pool_statuses(
        snapshot, config=config, now=now, readings=subscriptions.READINGS,
    )
    in_flight = _pool_in_flight(ctx)
    fallbacks = pool_pace.fallback_siblings(states, now)

    rows: list[dict[str, Any]] = []
    fresh_count = 0
    stale_count = 0
    newest_read: datetime | None = None

    for label, pool_id in subscriptions.shown_pool_ids().items():
        state = states.get(pool_id) or {}
        uh_raw = state.get("unspent_headroom")
        uh: Mapping[str, Any] = uh_raw if isinstance(uh_raw, Mapping) else {}
        read_at = state.get("meter_read_at")
        read_dt = _parse_iso(read_at)
        if read_dt is not None and (newest_read is None or read_dt > newest_read):
            newest_read = read_dt
        is_stale = bool(state.get("stale"))
        reading_status = "stale" if is_stale else ("fresh" if read_at else "unknown")
        has_fb = fallbacks.get(pool_id, False)
        reserved = pool_pace.is_review_reserved(pool_id, state)
        verdict = pool_pace.account_verdict(
            state,
            now,
            pool=pool_id,
            has_fallback=has_fb,
            reserved_for_reviews=reserved,
            burn_pct_per_hour=uh.get("burn_pct_per_hour"),
            use_row_burn=False,
            read_at=read_at,
            reading_status=reading_status,
            deadline_at=state.get("drain_deadline_at"),
        )
        if is_stale:
            stale_count += 1
        elif verdict["verdict"] != "unknown" or read_dt is not None:
            fresh_count += 1

        rows.append({
            "pool": pool_id,
            "label": label,
            "verdict": verdict["verdict"],
            "verdict_label": verdict["verdict_label"],
            "reason": verdict["reason"],
            "used_pct": verdict["used_pct"],
            "projected_expire_pct": verdict["projected_expire_pct"],
            "runs_out_at": verdict["runs_out_at"],
            "runs_out_before_reset_s": verdict["runs_out_before_reset_s"],
            "required_burn_pct_per_hour": verdict["required_burn_pct_per_hour"],
            "burn_pct_per_hour": verdict["burn_pct_per_hour"],
            "held_by_line": verdict["held_by_line"],
            "line_starts_at": verdict["line_starts_at"],
            "full_speed": verdict["full_speed"],
            "has_fallback": verdict["has_fallback"],
            "reserved_for_reviews": verdict["reserved_for_reviews"],
            "resets_at": state.get("weekly_resets_at") or state.get("resets_at"),
            "resets_in_s": round(verdict["resets_in_s"]) if verdict["resets_in_s"] is not None else None,
            "status": state.get("status"),
            "pace_reason": state.get("pace_reason"),
            "in_flight": None if in_flight is None else in_flight.get(pool_id, 0),
        })

    rows.sort(
        key=lambda r: (
            _VERDICT_PRIORITY.get(str(r["verdict"]), 9),
            r["resets_in_s"] if isinstance(r["resets_in_s"], int) else math.inf,
            str(r["pool"]),
        )
    )
    observed_at = _iso(newest_read) if newest_read is not None else None
    if fresh_count == 0 and stale_count == 0:
        sec_state, reason = "unknown", "no_pool_reading"
    elif fresh_count == 0:
        sec_state, reason = "stale", "all_pool_readings_stale"
    elif stale_count > 0:
        sec_state, reason = "partial", "some_pool_readings_stale"
    else:
        sec_state, reason = "fresh", None

    return {
        "state": sec_state,
        "reason": reason,
        "observed_at": observed_at,
        "age_s": _age_s(observed_at, now),
        "total": len(rows),
        "items": rows,
    }


def _inbox_section(ctx: MonitorContext, seat: str, now: datetime) -> dict[str, Any]:
    """Unread Fleet Comms deliveries and who waits for an answer (body-free, read-only)."""
    recipients = _seat_recipients(seat)
    observed_at = _iso(now)
    empty = {
        "observed_at": observed_at,
        "age_s": 0.0,
        "recipients": recipients,
        "unread_count": None,
        "questions_waiting": None,
        "waiting_senders": [],
        "waiting_for_answer": [],
    }
    try:
        with fleet_router._read_connection(ctx, pg_supported=True) as (connection, availability):
            if connection is None or availability != "available":
                return {"state": "unknown", "reason": availability, **empty}
            if not fleet_router._table_exists(connection, "authority_deliveries"):
                return {"state": "unknown", "reason": "table_missing", **empty}
            has_messages = fleet_router._table_exists(connection, "comms_messages")
            sqlite_conn = is_sqlite_connection(connection)
            recipient_param: Any = json.dumps(recipients) if sqlite_conn else recipients
            if sqlite_conn:
                count_sql = (
                    "SELECT COUNT(*) FROM authority_deliveries AS d "
                    "WHERE d.recipient IN (SELECT value FROM json_each(?)) "
                    "AND d.state IN ('queued', 'running')"
                )
                rows_sql = (
                    "SELECT d.message_id, d.recipient, d.state, d.created_at, m.sender, m.kind "
                    "FROM authority_deliveries AS d "
                    "LEFT JOIN comms_messages AS m ON m.message_id = d.message_id "
                    "WHERE d.recipient IN (SELECT value FROM json_each(?)) "
                    "AND d.state IN ('queued', 'running') "
                    "ORDER BY d.created_at ASC, d.message_id ASC LIMIT ?"
                    if has_messages
                    else "SELECT d.message_id, d.recipient, d.state, d.created_at, NULL AS sender, NULL AS kind "
                    "FROM authority_deliveries AS d "
                    "WHERE d.recipient IN (SELECT value FROM json_each(?)) "
                    "AND d.state IN ('queued', 'running') "
                    "ORDER BY d.created_at ASC, d.message_id ASC LIMIT ?"
                )
                questions_sql = (
                    "SELECT COUNT(*) FROM authority_deliveries AS d "
                    "INNER JOIN comms_messages AS m ON m.message_id = d.message_id "
                    "WHERE d.recipient IN (SELECT value FROM json_each(?)) "
                    "AND d.state IN ('queued', 'running') AND m.kind = 'question'"
                )
            else:
                count_sql = (
                    "SELECT COUNT(*) FROM authority_deliveries AS d "
                    "WHERE d.recipient = ANY(%s) AND d.state IN ('queued', 'running')"
                )
                rows_sql = (
                    "SELECT d.message_id, d.recipient, d.state, d.created_at, m.sender, m.kind "
                    "FROM authority_deliveries AS d "
                    "LEFT JOIN comms_messages AS m ON m.message_id = d.message_id "
                    "WHERE d.recipient = ANY(%s) AND d.state IN ('queued', 'running') "
                    "ORDER BY d.created_at ASC, d.message_id ASC LIMIT %s"
                    if has_messages
                    else "SELECT d.message_id, d.recipient, d.state, d.created_at, NULL AS sender, NULL AS kind "
                    "FROM authority_deliveries AS d "
                    "WHERE d.recipient = ANY(%s) AND d.state IN ('queued', 'running') "
                    "ORDER BY d.created_at ASC, d.message_id ASC LIMIT %s"
                )
                questions_sql = (
                    "SELECT COUNT(*) FROM authority_deliveries AS d "
                    "INNER JOIN comms_messages AS m ON m.message_id = d.message_id "
                    "WHERE d.recipient = ANY(%s) AND d.state IN ('queued', 'running') "
                    "AND m.kind = 'question'"
                )

            count_row = connection.execute(count_sql, (recipient_param,)).fetchone()
            unread_count = int(count_row[0]) if count_row is not None else 0
            rows = connection.execute(rows_sql, (recipient_param, _MAX_INBOX_ITEMS)).fetchall()

            questions_waiting = 0
            if has_messages:
                q_row = connection.execute(questions_sql, (recipient_param,)).fetchone()
                questions_waiting = int(q_row[0]) if q_row is not None else 0

            waiting_senders: list[str] = []
            items: list[dict[str, Any]] = []
            for row in rows:
                msg_id = row[0] if not isinstance(row, Mapping) else row["message_id"]
                recipient = row[1] if not isinstance(row, Mapping) else row["recipient"]
                deliv_state = row[2] if not isinstance(row, Mapping) else row["state"]
                created_raw = row[3] if not isinstance(row, Mapping) else row["created_at"]
                sender_raw = row[4] if not isinstance(row, Mapping) else row["sender"]
                kind_raw = row[5] if not isinstance(row, Mapping) else row["kind"]

                msg_sender = str(sender_raw).strip() if isinstance(sender_raw, str) and sender_raw.strip() else "unknown"  # not-a-parameter: missing sender placeholder
                if msg_sender != "unknown" and msg_sender not in waiting_senders:  # not-a-parameter: missing sender sentinel
                    waiting_senders.append(msg_sender)
                created_ts = panel_values.timestamp(created_raw)
                items.append({
                    "message_id": msg_id if isinstance(msg_id, str) else None,
                    "recipient": recipient if isinstance(recipient, str) else None,
                    "sender": msg_sender,
                    "kind": panel_values.choice(kind_raw, fleet_router._DELIVERY_KINDS, "other")
                    if kind_raw is not None
                    else "unknown",
                    "state": str(deliv_state) if isinstance(deliv_state, str) else "unknown",
                    "created_at": created_ts,
                    "waited_s": _age_s(created_ts, now),
                })

            return {
                "state": "fresh",
                "reason": None,
                "observed_at": observed_at,
                "age_s": 0.0,
                "recipients": recipients,
                "unread_count": unread_count,
                "questions_waiting": questions_waiting,
                "waiting_senders": waiting_senders,
                "waiting_for_answer": items,
            }
    except _INBOX_ERRORS as exc:
        return {"state": "unknown", "reason": f"inbox_unreadable:{type(exc).__name__}", **empty}


def _task_belongs_to_seat(item: Mapping[str, Any], seat: str, seat_ids: set[str], active_parents: Mapping[str, set[str]]) -> bool:
    if _is_cto_seat(seat):
        return True
    task_id = item.get("task_id")
    if isinstance(task_id, str):
        if task_id in seat_ids:
            return True
        if any(task_id.startswith(f"{prefix}-") for prefix in seat_ids):
            return True
        if active_parents.get(task_id, set()) & seat_ids:
            return True
    for key in ("parent", "parent_task_id", "recipient", "submitter", "coordinator"):
        val = item.get(key)
        if isinstance(val, str) and val in seat_ids:
            return True
    return False


def _active_task_owners(ctx: MonitorContext) -> dict[str, set[str]]:
    """Map task_id -> {parent_task_id, recipient, initiator} from the stored active snapshot."""
    owners: dict[str, set[str]] = {}
    reading = delegate_router.active_snapshot(ctx).read_stored(wake=False)
    if reading is None or not isinstance(reading[0], Mapping):
        return owners
    for task in reading[0].get("tasks") or ():
        if not isinstance(task, Mapping):
            continue
        task_id = task.get("task_id")
        if not isinstance(task_id, str):
            continue
        found = {
            str(task[k])
            for k in ("parent_task_id", "recipient", "initiator", "coordinator")
            if isinstance(task.get(k), str) and task.get(k)
        }
        if found:
            owners[task_id] = found
    return owners


def _tasks_section(ctx: MonitorContext, seat: str, now: datetime) -> tuple[dict[str, Any], set[str]]:
    """Running, queued, and recently ended tasks of ``seat`` from stored worker snapshots."""
    bound = float(fleet_workers_router.WORKERS_SNAPSHOT_STALE_AFTER_S)
    seat_ids = set(_seat_recipients(seat))
    owners = _active_task_owners(ctx)

    running_stored = fleet_workers_router.stored_work(ctx, fleet_workers_router.RUNNING_WORK)
    ended_stored = fleet_workers_router.stored_work(ctx, fleet_workers_router.ENDED_WORK)

    running_items: list[dict[str, Any]] = []
    queued_items: list[dict[str, Any]] = []
    ended_items: list[dict[str, Any]] = []
    seat_task_ids: set[str] = set()
    reasons: list[str] = []
    ages: list[float] = []

    if running_stored is None:
        reasons.append("running_work_not_read_yet")
    else:
        work, age = running_stored
        ages.append(age)
        if not work.get("readable"):
            reasons.append("task_store_unreadable")
        else:
            if not work.get("complete"):
                reasons.append("some_task_records_unreadable")
            if not work.get("queue_readable"):
                reasons.append("waiting_starts_unreadable")
            for raw in work.get("items") or ():
                if not isinstance(raw, Mapping):
                    continue
                if not _task_belongs_to_seat(raw, seat, seat_ids, owners):
                    continue
                task_id = raw.get("task_id")
                if isinstance(task_id, str):
                    seat_task_ids.add(task_id)
                row = {
                    "task_id": task_id,
                    "state": raw.get("state"),
                    "agent": raw.get("agent"),
                    "model": raw.get("model"),
                    "repository": raw.get("repository"),
                    "title": raw.get("title"),
                    "server": raw.get("server"),
                    "started_at": raw.get("started_at"),
                    "limits": list(raw.get("limits") or []),
                }
                if raw.get("state") in ("waiting", "waiting_gone"):
                    queued_items.append(row)
                else:
                    running_items.append(row)

    ended_window_hours: int | None = None
    if ended_stored is None:
        reasons.append("ended_work_not_read_yet")
    else:
        ework, eage = ended_stored
        ages.append(eage)
        if not ework.get("readable"):
            reasons.append("ended_work_unreadable")
        else:
            if not ework.get("complete"):
                reasons.append("some_ended_records_unreadable")
            if isinstance(ework.get("window_hours"), int):
                ended_window_hours = ework["window_hours"]
            for raw in ework.get("items") or ():
                if not isinstance(raw, Mapping):
                    continue
                if not _task_belongs_to_seat(raw, seat, seat_ids, owners):
                    continue
                task_id = raw.get("task_id")
                if isinstance(task_id, str):
                    seat_task_ids.add(task_id)
                ended_items.append({
                    "task_id": task_id,
                    "result": raw.get("result"),
                    "code": raw.get("code"),
                    "agent": raw.get("agent"),
                    "model": raw.get("model"),
                    "repository": raw.get("repository"),
                    "title": raw.get("title"),
                    "ended_at": raw.get("ended_at"),
                })

    max_age = round(max(ages), 1) if ages else None
    observed_at = _iso(now - timedelta(seconds=max_age)) if max_age is not None else None
    running_unreadable = running_stored is not None and not running_stored[0].get("readable")
    ended_unreadable = ended_stored is not None and not ended_stored[0].get("readable")
    if (running_stored is None and ended_stored is None) or (running_unreadable and ended_unreadable):
        sec_state = "unknown"
    elif max_age is not None and max_age > bound:
        sec_state = "stale"
        reasons.append("tasks_snapshot_stale")
    elif reasons:
        sec_state = "partial"
    else:
        sec_state = "fresh"

    return (
        {
            "state": sec_state,
            "reason": ",".join(reasons) if reasons else None,
            "observed_at": observed_at,
            "age_s": max_age,
            "scope": "fleet" if _is_cto_seat(seat) else "seat",
            "ended_window_hours": ended_window_hours,
            "counts": {
                "running": None if running_stored is None or not running_stored[0].get("readable") else len(running_items),
                "queued": None if running_stored is None or not running_stored[0].get("readable") else len(queued_items),
                "just_ended": None if ended_stored is None or not ended_stored[0].get("readable") else len(ended_items),
                "just_ended_failed": (
                    None
                    if ended_stored is None or not ended_stored[0].get("readable")
                    else sum(1 for item in ended_items if item.get("result") == "failed")
                ),
            },
            "running": running_items[:_MAX_TASK_ITEMS],
            "queued": queued_items[:_MAX_TASK_ITEMS],
            "just_ended": ended_items[:_MAX_ENDED_ITEMS],
        },
        seat_task_ids,
    )


def _pr_waits_for(pr: Mapping[str, Any]) -> str:
    """Classify what one open pull request is waiting for from its stored fields."""
    if pr.get("draft") is True:
        return "draft"
    if isinstance(pr.get("queue"), Mapping):
        return "merge_queue"
    ci = pr.get("ci")
    merge_state = pr.get("merge_state")
    review = pr.get("review")
    if ci in ("failure", "error"):
        return "ci_fix"
    if merge_state == "dirty":
        return "merge_conflict"
    if review in ("failure", "error"):
        return "review_fixes"
    if merge_state == "behind":
        return "behind_base"
    if ci == "pending":
        return "ci"
    if review == "pending" or (review is None and merge_state == "blocked"):
        return "review"
    if merge_state == "clean" and review in ("success", None):
        return "enqueue"
    if merge_state == "blocked":
        return "review"
    return "unknown"


def _pr_belongs_to_seat(
    pr: Mapping[str, Any], seat: str, seat_ids: set[str], seat_task_ids: set[str],
) -> bool:
    if _is_cto_seat(seat):
        return True
    ref = pr.get("task_reference")
    if isinstance(ref, str) and (ref in seat_ids or ref in seat_task_ids or any(ref.startswith(f"{p}-") for p in seat_ids)):
        return True
    head_branch = pr.get("_head_branch")
    if isinstance(head_branch, str):
        branch_tail = head_branch.rsplit("/", 1)[-1]
        if branch_tail in seat_ids or branch_tail in seat_task_ids or any(branch_tail.startswith(f"{p}-") for p in seat_ids):
            return True
    return False


def _pull_requests_section(
    ctx: MonitorContext, seat: str, seat_task_ids: set[str], now: datetime,
) -> dict[str, Any]:
    """Open pull requests belonging to ``seat`` with what each waits for (cache-only)."""
    stored = git_hygiene_router.stored_pull_requests(ctx, schedule_refresh=False)
    bound = float(git_hygiene_router.PULL_REQUESTS_FRESHNESS_BOUND_S)
    if stored is None:
        return {
            "state": "unknown",
            "reason": "pull_requests_pending",
            "observed_at": None,
            "age_s": None,
            "scope": "fleet" if _is_cto_seat(seat) else "seat",
            "total": None,
            "items": [],
        }
    payload, cache_age = stored
    observed_at = panel_values.timestamp(payload.get("observed_at"))
    age = _age_s(observed_at, now)
    if age is None:
        age = round(cache_age, 1)
    if payload.get("status") != "ok":
        return {
            "state": "unknown",
            "reason": f"pull_requests_{payload.get('reason') or 'unknown'}",
            "observed_at": observed_at,
            "age_s": age,
            "scope": "fleet" if _is_cto_seat(seat) else "seat",
            "total": None,
            "items": [],
        }

    seat_ids = set(_seat_recipients(seat))
    items: list[dict[str, Any]] = []
    unreadable_repos: list[str] = []

    for repo_row in payload.get("repositories") or ():
        if not isinstance(repo_row, Mapping):
            continue
        repo_key = str(repo_row.get("key") or "")
        if repo_row.get("status") != "ok":
            if repo_key:
                unreadable_repos.append(repo_key)
            continue
        private = repo_row.get("private") is not False
        repo_slug = None if private else repo_row.get("repository")
        for pr in repo_row.get("pull_requests") or ():
            if not isinstance(pr, Mapping):
                continue
            if not _pr_belongs_to_seat(pr, seat, seat_ids, seat_task_ids):
                continue
            waits_for = _pr_waits_for(pr)
            created_at = panel_values.timestamp(pr.get("created_at"))
            items.append({
                "repo_key": repo_key,
                "repository": repo_slug,
                "private": private,
                "number": pr.get("number"),
                "title": pr.get("title"),
                "url": pr.get("url"),
                "task_reference": pr.get("task_reference"),
                "draft": pr.get("draft") is True,
                "created_at": created_at,
                "age_s": _age_s(created_at, now),
                "ci": pr.get("ci"),
                "review": pr.get("review"),
                "merge_state": pr.get("merge_state"),
                "queue": pr.get("queue"),
                "waits_for": waits_for,
                "waits_for_label": _PR_WAIT_LABELS[waits_for],
            })

    items.sort(
        key=lambda row: (
            _PR_ORDER.get(str(row["waits_for"]), len(_PR_STATES_ORDER)),
            row["created_at"] or "9999",
            row["number"] if isinstance(row["number"], int) else 0,
        )
    )
    if age > bound:
        sec_state, reason = "stale", "pull_requests_stale"
    elif unreadable_repos:
        sec_state, reason = "partial", "some_repositories_unreadable"
    else:
        sec_state, reason = "fresh", None

    return {
        "state": sec_state,
        "reason": reason,
        "observed_at": observed_at,
        "age_s": age,
        "scope": "fleet" if _is_cto_seat(seat) else "seat",
        "total": len(items),
        "unreadable_repositories": unreadable_repos,
        "items": items[:_MAX_PR_ITEMS],
    }


def _pages_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Content pages with a missing or invalid workflow step from the stored page-life snapshot."""
    stored = page_life_router.stored_snapshot(ctx, schedule_refresh=False)
    bound = float(page_life_router.STALE_AFTER_SECONDS)
    if stored is None:
        return {
            "state": "unknown",
            "reason": "page_life_not_ready",
            "observed_at": None,
            "age_s": None,
            "total_with_missing": None,
            "by_kind": {},
            "items": [],
        }
    snapshot, age_s = stored
    unavailable = snapshot.get("availability") != "ok"
    if unavailable:
        return {
            "state": "unknown",
            "reason": str(snapshot.get("reason") or "page_life_unavailable"),
            "observed_at": panel_values.timestamp(snapshot.get("generated_at")),
            "age_s": round(age_s, 1),
            "total_with_missing": None,
            "by_kind": {},
            "items": [],
        }
    stale = age_s > bound
    projected = page_life.project_list_response(
        snapshot,
        missing="any",
        age_s=age_s,
        stale=stale,
        stale_after_s=bound,
    )
    raw_pages_val = projected.get("pages")
    raw_pages: list[Any] = raw_pages_val if isinstance(raw_pages_val, list) else []
    by_kind: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for page in raw_pages:
        if not isinstance(page, Mapping):
            continue
        kind = str(page.get("kind") or "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if len(items) < _MAX_PAGE_ITEMS:
            items.append({
                "kind": kind,
                "slug": page.get("slug"),
                "title": page.get("title"),
                "url": page.get("url"),
                "missing_steps": list(page.get("missing_steps") or []),
                "invalid_steps": list(page.get("invalid_steps") or []),
                "attention_steps": list(page.get("attention_steps") or []),
                "next_action": page.get("next_action"),
                "waiting_for": page.get("waiting_for"),
            })
    observed_at = panel_values.timestamp(snapshot.get("generated_at")) or _iso(now - timedelta(seconds=age_s))
    return {
        "state": "stale" if stale else "fresh",
        "reason": "page_life_stale" if stale else None,
        "observed_at": observed_at,
        "age_s": round(age_s, 1),
        "total_with_missing": len(raw_pages),
        "by_kind": dict(sorted(by_kind.items())),
        "items": items,
    }


def _owner_questions_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Open questions to the owner from the stored owner-waits reading."""
    payload = journal_router.stored_owner_waits(ctx)
    if payload is None:
        return {
            "state": "unknown",
            "reason": "owner_waits_pending",
            "observed_at": None,
            "age_s": None,
            "total": None,
            "oldest_since": None,
            "items": [],
        }
    if payload.get("availability") != "available":
        return {
            "state": "unknown",
            "reason": f"owner_waits_{payload.get('availability') or 'unknown'}",
            "observed_at": panel_values.timestamp(payload.get("observed_at")),
            "age_s": None,
            "total": None,
            "oldest_since": None,
            "items": [],
        }
    observed_at = panel_values.timestamp(payload.get("as_of")) or panel_values.timestamp(payload.get("observed_at"))
    age = _age_s(observed_at, now)
    raw_items_val = payload.get("items")
    raw_items: list[Any] = raw_items_val if isinstance(raw_items_val, list) else []
    oldest: str | None = None
    items: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        since = panel_values.timestamp(item.get("since"))
        if since is not None and (oldest is None or since < oldest):
            oldest = since
        if len(items) < _MAX_OWNER_ITEMS:
            items.append({
                "id": item.get("id"),
                "lane": item.get("lane"),
                "what": item.get("what"),
                "since": since,
                "blocks": item.get("blocks"),
                "links": item.get("links") or [],
            })
    stale = age is not None and age > _OWNER_QUESTIONS_FRESH_S
    return {
        "state": "stale" if stale else ("fresh" if observed_at is not None else "unknown"),
        "reason": "owner_waits_stale" if stale else (None if observed_at is not None else "no_observation"),
        "observed_at": observed_at,
        "age_s": age,
        "total": len(raw_items),
        "oldest_since": oldest,
        "items": items,
    }


def _cached_server_health(ctx: MonitorContext) -> dict[str, Any]:
    key = ctx_scoped_ttl_key(ctx, "seat-view", "servers")
    stored = cache_get_stored(key)
    if stored is not None:
        payload, age = stored
        if isinstance(payload, dict):
            if age >= _SERVERS_CACHE_TTL_S:
                schedule_cache_refresh(
                    key,
                    _SERVERS_CACHE_TTL_S,
                    lambda: telemetry_router._server_health_reading(ctx),
                )
            return payload
    reading = telemetry_router._server_health_reading(ctx)
    if reading.get("availability") == "ok":
        cache_set(key, reading)
    return reading


def _live_workers_by_server(ctx: MonitorContext) -> dict[str, int] | None:
    reading = delegate_router.active_snapshot(ctx).read_stored(wake=False)
    if reading is None:
        return None
    payload, age = reading
    if age > git_hygiene_router.LIVE_WORKERS_MAX_AGE_S or not isinstance(payload, Mapping):
        return None
    counts = payload.get("live_by_server")
    if not isinstance(counts, Mapping):
        return None
    return {str(k): int(v) for k, v in counts.items() if isinstance(k, str) and type(v) is int}


def _disk_census_by_server(ctx: MonitorContext) -> dict[str, Mapping[str, Any]]:
    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "ops", "disk"))
    if stored is None or not isinstance(stored[0], Mapping) or stored[0].get("status") != "ok":
        return {}
    by_server: dict[str, Mapping[str, Any]] = {}
    for row in stored[0].get("servers") or ():
        if isinstance(row, Mapping) and isinstance(row.get("server"), str):
            by_server[row["server"]] = row
    return by_server


def _servers_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Load, memory, disk, and live worker counts for both servers (main and second)."""
    health = _cached_server_health(ctx)
    live_by_server = _live_workers_by_server(ctx)
    disk_census = _disk_census_by_server(ctx)
    raw_servers = (
        health.get("result", {}).get("servers")
        if isinstance(health.get("result"), Mapping)
        else None
    )
    items: list[dict[str, Any]] = []
    oldest_sample: datetime | None = None
    any_up = False
    any_down_or_unknown = False

    for slot in raw_servers if isinstance(raw_servers, list) else ():
        if not isinstance(slot, Mapping):
            continue
        server_key = str(slot.get("server_key") or "")
        host_id = slot.get("host_id") if isinstance(slot.get("host_id"), str) else None
        load_1m = slot.get("load_1m")
        cpus = slot.get("cpus")
        load_per_cpu = (
            round(float(load_1m) / float(cpus), 2)
            if isinstance(load_1m, (int, float)) and isinstance(cpus, int) and cpus > 0
            else None
        )
        obs = panel_values.timestamp(slot.get("observed_at"))
        obs_dt = _parse_iso(obs)
        if obs_dt is not None and (oldest_sample is None or obs_dt < oldest_sample):
            oldest_sample = obs_dt
        scrape_state = str(slot.get("scrape_state") or "unknown")
        if scrape_state == "up":
            any_up = True
        else:
            any_down_or_unknown = True

        # Map worker count: main server uses placement.MAIN ("main"), remote uses opaque host_id.
        worker_key = placement.MAIN if server_key == "main" else host_id
        live_workers = (
            live_by_server.get(worker_key, 0)
            if live_by_server is not None and worker_key is not None
            else None
        )
        census_row = disk_census.get(host_id) if host_id is not None else None
        census_summary = (
            {
                "status": census_row.get("status"),
                "census_at": census_row.get("census_at"),
                "filesystems": [
                    {
                        "filesystem": fs.get("filesystem"),
                        "used_bytes": fs.get("used_bytes"),
                        "size_bytes": fs.get("size_bytes"),
                        "complete": fs.get("complete"),
                    }
                    for fs in (census_row.get("filesystems") or ())
                    if isinstance(fs, Mapping)
                ],
            }
            if census_row is not None
            else None
        )
        items.append({
            "server_key": server_key,
            "label": slot.get("label"),
            "host_id": host_id,
            "scrape_state": scrape_state,
            "observed_at": obs,
            "age_s": _age_s(obs, now),
            "load_1m": load_1m,
            "load_5m": slot.get("load_5m"),
            "cpus": cpus,
            "load_per_cpu": load_per_cpu,
            "memory": slot.get("memory"),
            "disk_root": slot.get("disk_root"),
            "disk_census": census_summary,
            "live_workers": live_workers,
        })

    observed_at = _iso(oldest_sample) if oldest_sample is not None else panel_values.timestamp(health.get("generated_at"))
    age = _age_s(_iso(oldest_sample), now) if oldest_sample is not None else None
    if health.get("availability") != "ok" or not any_up:
        sec_state = "unknown"
        reason = str(health.get("reason") or "servers_unavailable")
    elif age is not None and age > _SERVERS_STALE_AFTER_S:
        sec_state, reason = "stale", "servers_metrics_stale"
    elif any_down_or_unknown:
        sec_state, reason = "partial", "some_servers_unavailable"
    else:
        sec_state, reason = "fresh", None

    return {
        "state": sec_state,
        "reason": reason,
        "observed_at": observed_at,
        "age_s": age,
        "items": items,
    }


def build_seat_view(ctx: MonitorContext, *, seat: str, now: datetime | None = None) -> dict[str, Any]:
    """Build the unified ``state-seat.v1`` response for ``seat`` from stored Monitor readers."""
    started = time.monotonic()
    clock = (now or _utc_now()).astimezone(UTC)
    sections: dict[str, dict[str, Any]] = {}
    seat_task_ids: set[str] = set()

    def run(name: str, builder: Callable[[], dict[str, Any]]) -> None:
        try:
            sections[name] = builder()
        except _SECTION_ERRORS as exc:
            sections[name] = {
                "state": "unknown",
                "reason": f"{name}_reader_failed:{type(exc).__name__}",
                "observed_at": None,
                "age_s": None,
            }

    run("accounts", lambda: _accounts_section(ctx, clock))
    run("inbox", lambda: _inbox_section(ctx, seat, clock))

    def _run_tasks() -> dict[str, Any]:
        nonlocal seat_task_ids
        section, ids = _tasks_section(ctx, seat, clock)
        seat_task_ids = ids
        return section

    run("tasks", _run_tasks)
    run("pull_requests", lambda: _pull_requests_section(ctx, seat, seat_task_ids, clock))
    run("pages", lambda: _pages_section(ctx, clock))
    run("owner_questions", lambda: _owner_questions_section(ctx, clock))
    run("servers", lambda: _servers_section(ctx, clock))

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    return {
        "schema": SCHEMA,
        "seat": seat,
        "as_of": _iso(clock),
        "elapsed_ms": elapsed_ms,
        "stale": [name for name in SECTIONS if sections[name].get("state") == "stale"],
        "unknown": [name for name in SECTIONS if sections[name].get("state") == "unknown"],
        "accounts": sections["accounts"],
        "inbox": sections["inbox"],
        "tasks": sections["tasks"],
        "pull_requests": sections["pull_requests"],
        "pages": sections["pages"],
        "owner_questions": sections["owner_questions"],
        "servers": sections["servers"],
    }


@router.get("/seat/v1")
async def get_seat_view(
    request: Request,
    seat: str | None = Query(None, description="Seat identifier, e.g. claude-cto, codex-infra."),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Return one sub-second unified operational snapshot for ``seat`` (loopback-only)."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal
    if seat is None or not _SEAT_RE.fullmatch(seat):
        return JSONResponse(
            status_code=400,
            content={"detail": "valid seat query parameter is required"},
            headers=_NO_STORE,
        )
    payload = await asyncio.to_thread(build_seat_view, ctx, seat=seat)
    return JSONResponse(content=payload, headers=_NO_STORE)
