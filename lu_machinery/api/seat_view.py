"""Unified per-seat Monitor read view: one sub-second call for every coordinator (#3584).

Serves ``GET /api/state/seat/v1?seat=<name>`` (schema ``state-seat.v1``) strictly from stored
Monitor snapshots and bounded local/loopback readers — no GitHub HTTP calls, no provider API
calls, no subprocesses on the request path, and no second state store.

Works in both Monitor serving modes:
  * **Snapshot mode** (production default): reads the collector's pre-rendered records from the
    read-only SQLite WAL snapshot store via :func:`snapshot_store.get_snapshot_reader` with true
    wall-clock ages.
  * **Legacy mode** (fixtures/tests/fallback): reads the in-process stored Monitor caches.

Sections returned:
  * ``accounts``        Unified per-account verdict from :func:`pool_pace.account_verdict`.
  * ``inbox``           Unread Fleet Comms deliveries and who waits for an answer (body-free).
  * ``tasks``           Running, queued, gone, unknown, and recently ended tasks of that seat.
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
    snapshot_store,
    state_router,
    subscriptions,
    telemetry_router,
)
from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.api.state_helpers import cache_get_stored, cache_set, ctx_scoped_ttl_key
from lu_machinery.common import json_depth
from lu_machinery.control_plane import storage
from lu_machinery.dispatcher import placement, pool_pace, queue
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
_SNAPSHOT_JSON_MAX_DEPTH = 32  # not-a-parameter: structural JSON decode guard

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

_OWNER_FIELDS: tuple[str, ...] = (
    "parent",
    "parent_task_id",
    "recipient",
    "submitter",
    "coordinator",
    "owner",
    "deputy",
    "initiator",
)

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


def _read_snapshot_json(
    ctx: MonitorContext, key: str, now: datetime,
) -> tuple[dict[str, Any], float, snapshot_store.SnapshotRecord] | None:
    """Read one pre-rendered JSON record from the read-only SQLite snapshot store with wall-clock age."""
    if not snapshot_store.is_snapshot_serve_mode(ctx):
        return None
    reader = snapshot_store.get_snapshot_reader(ctx)
    record = reader.read_page_view("attention") if key == "state:pages:v1" else reader.read_snapshot(key)
    if record is None or record.status_code != 200 or not record.body:
        return None
    try:
        decoded = json_depth.loads(record.body.decode("utf-8"), max_depth=_SNAPSHOT_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(decoded, dict):
        return None
    anchor = record.observed_at if record.observed_at is not None else record.collected_at
    age_s = max(0.0, now.timestamp() - anchor)
    return decoded, age_s, record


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


def _pool_in_flight(ctx: MonitorContext, now: datetime) -> dict[str, int] | None:
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "delegate:active", now)
        if snap is None:
            return None
        active, age, _rec = snap
    else:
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


def _accounts_from_pools(
    pools_by_id: Mapping[str, Mapping[str, Any]],
    *,
    labels_by_pool: Mapping[str, str],
    in_flight: Mapping[str, int] | None,
    now: datetime,
    snapshot_age_s: float | None = None,
) -> dict[str, Any]:
    """Project unified per-account verdicts from a pool map using :func:`pool_pace.account_verdict`."""
    fallbacks = pool_pace.fallback_siblings(pools_by_id, now)
    rows: list[dict[str, Any]] = []
    fresh_count = 0
    stale_count = 0
    missing_count = 0
    newest_read: datetime | None = None

    for pool_id, label in labels_by_pool.items():
        state = pools_by_id.get(pool_id) or {}
        uh_raw = state.get("unspent_headroom")
        uh: Mapping[str, Any] = uh_raw if isinstance(uh_raw, Mapping) else {}
        read_at = state.get("meter_read_at")
        read_dt = _parse_iso(read_at)
        if read_dt is not None and (newest_read is None or read_dt > newest_read):
            newest_read = read_dt
        is_stale = bool(state.get("stale")) or (
            read_dt is not None and (now - read_dt).total_seconds() > pool_pace.MAX_BUDGET_AGE_S
        )
        reading_status = "stale" if is_stale else ("fresh" if read_at else "unknown")
        has_fb = (
            bool(state["has_fallback"])
            if isinstance(state.get("has_fallback"), bool)
            else fallbacks.get(pool_id, False)
        )
        reserved = pool_pace.is_review_reserved(pool_id, state)
        burn_3h = state.get("burn_3h_pct_per_hour") if "burn_3h_pct_per_hour" in state else uh.get("burn_pct_per_hour")
        verdict = pool_pace.account_verdict(
            state,
            now,
            pool=pool_id,
            has_fallback=has_fb,
            reserved_for_reviews=reserved,
            burn_pct_per_hour=burn_3h,
            use_row_burn=False,
            read_at=read_at,
            reading_status=reading_status,
            deadline_at=state.get("drain_deadline_at"),
        )
        if is_stale:
            stale_count += 1
        elif verdict["verdict"] == "unknown":
            missing_count += 1
        else:
            fresh_count += 1

        row_in_flight = state.get("in_flight")
        resolved_in_flight = (
            row_in_flight
            if isinstance(row_in_flight, int) and not isinstance(row_in_flight, bool)
            else (None if in_flight is None else in_flight.get(pool_id, 0))
        )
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
            "in_flight": resolved_in_flight,
        })

    rows.sort(
        key=lambda r: (
            _VERDICT_PRIORITY.get(str(r["verdict"]), 9),
            r["resets_in_s"] if isinstance(r["resets_in_s"], int) else math.inf,
            str(r["pool"]),
        )
    )
    observed_at = _iso(newest_read) if newest_read is not None else None
    age = _age_s(observed_at, now)
    if age is None and snapshot_age_s is not None:
        age = round(snapshot_age_s, 1)
    if fresh_count == 0 and stale_count == 0:
        sec_state, reason = "unknown", "no_pool_reading"
    elif fresh_count == 0:
        sec_state, reason = "stale", "all_pool_readings_stale"
    elif stale_count > 0:
        sec_state, reason = "partial", "some_pool_readings_stale"
    elif missing_count > 0:
        sec_state, reason = "partial", "some_pool_readings_missing"
    else:
        sec_state, reason = "fresh", None

    return {
        "state": sec_state,
        "reason": reason,
        "observed_at": observed_at,
        "age_s": age,
        "total": len(rows),
        "items": rows,
    }


def _accounts_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Unified verdict per subscription account from :func:`pool_pace.account_verdict`."""
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "routing-budget:dispatch", now)
        if snap is None:
            return {
                "state": "unknown",
                "reason": "routing_budget_warming",
                "observed_at": None,
                "age_s": None,
                "total": 0,
                "items": [],
            }
        payload, snap_age, _rec = snap
        raw_pools = payload.get("pools")
        if not isinstance(raw_pools, Mapping):
            return {
                "state": "unknown",
                "reason": "routing_budget_invalid",
                "observed_at": panel_values.timestamp(payload.get("generated_at")),
                "age_s": round(snap_age, 1),
                "total": 0,
                "items": [],
            }
        pools_map = {str(k): v for k, v in raw_pools.items() if isinstance(k, str) and isinstance(v, Mapping)}
        shown = {pool_id: label for label, pool_id in subscriptions.POOL_IDS.items() if pool_id in pools_map}
        for pool_id in pools_map:
            shown.setdefault(pool_id, pool_id)
        return _accounts_from_pools(
            pools_map,
            labels_by_pool=shown,
            in_flight=_pool_in_flight(ctx, now),
            now=now,
            snapshot_age_s=snap_age,
        )

    snapshot = subscriptions.subscriptions_snapshot(now=now)
    config = subscriptions.pace_config_or_none()
    states = subscriptions.pool_statuses(
        snapshot, config=config, now=now, readings=subscriptions.READINGS,
    )
    labels_by_pool = {pool_id: label for label, pool_id in subscriptions.shown_pool_ids().items()}
    return _accounts_from_pools(
        states,
        labels_by_pool=labels_by_pool,
        in_flight=_pool_in_flight(ctx, now),
        now=now,
    )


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

                msg_sender = (
                    str(sender_raw).strip()
                    if isinstance(sender_raw, str) and sender_raw.strip()
                    else "unknown"  # not-a-parameter: missing sender placeholder
                )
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


def _row_owners(item: Mapping[str, Any], owners_map: Mapping[str, set[str]]) -> set[str]:
    found: set[str] = set()
    task_id = item.get("task_id")
    if isinstance(task_id, str) and task_id in owners_map:
        found.update(owners_map[task_id])
    for key in _OWNER_FIELDS:
        val = item.get(key)
        if isinstance(val, str) and val:
            found.add(val)
    return found


def _classify_task_seat_match(
    item: Mapping[str, Any],
    seat: str,
    seat_ids: set[str],
    owners_map: Mapping[str, set[str]],
) -> str:
    """Return ``'match'``, ``'other'``, or ``'unattributed'`` for one task row."""
    if _is_cto_seat(seat):
        return "match"
    task_id = item.get("task_id")
    if isinstance(task_id, str) and (
        task_id in seat_ids or any(task_id.startswith(f"{prefix}-") for prefix in seat_ids)
    ):
        return "match"
    found_owners = _row_owners(item, owners_map)
    if found_owners & seat_ids:
        return "match"
    if found_owners:
        return "other"
    return "unattributed"


def _record_owners_into(owners: dict[str, set[str]], rows: object) -> None:
    if not isinstance(rows, list):
        return
    for task in rows:
        if not isinstance(task, Mapping):
            continue
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            continue
        found = {
            str(task[k])
            for k in _OWNER_FIELDS
            if isinstance(task.get(k), str) and task.get(k)
        }
        if found:
            owners.setdefault(task_id, set()).update(found)


def _task_owners_map(ctx: MonitorContext, now: datetime) -> dict[str, set[str]]:
    """Collect known task -> owner/parent/submitter attribution without scanning the whole archive."""
    owners: dict[str, set[str]] = {}
    if snapshot_store.is_snapshot_serve_mode(ctx):
        for key in ("delegate:active", "delegate:tasks:all:500"):
            snap = _read_snapshot_json(ctx, key, now)
            if snap is not None:
                _record_owners_into(owners, snap[0].get("tasks"))
    else:
        reading = delegate_router.active_snapshot(ctx).read_stored(wake=False)
        if reading is not None and isinstance(reading[0], Mapping):
            _record_owners_into(owners, reading[0].get("tasks"))
    # Queued starts hold explicit submitter/recipient on each small admission-queue ticket.
    try:
        tasks_dir = delegate_router._tasks_dir(ctx)
        for ticket in queue.tickets(tasks_dir):
            if isinstance(ticket, Mapping):
                _record_owners_into(owners, [ticket])
    except OSError:
        pass
    return owners


def _stored_work_sources(
    ctx: MonitorContext, now: datetime,
) -> tuple[tuple[dict[str, Any], float] | None, tuple[dict[str, Any], float] | None, float]:
    """Return ``(running_work, ended_work, stale_after_s)`` from snapshot store or cache."""
    default_bound = float(fleet_workers_router.WORKERS_SNAPSHOT_STALE_AFTER_S)
    if snapshot_store.is_snapshot_serve_mode(ctx):
        brief = _read_snapshot_json(ctx, "monitor:brief:v1", now)
        if brief is None:
            return None, None, default_bound
        payload, brief_age, record = brief
        proof = snapshot_store.get_snapshot_reader(ctx).current_visibility()
        confirmed = proof.confirmed if proof is not None else frozenset()
        snapshot_store._withhold_unconfirmed_titles(payload, confirmed)
        running_raw = payload.get("running")
        ended_raw = payload.get("ended")
        bounds: list[float] = [record.stale_after_s] if record.stale_after_s > 0 else []
        running_tuple: tuple[dict[str, Any], float] | None = None
        if isinstance(running_raw, Mapping):
            r_state = running_raw.get("state")
            if isinstance(running_raw.get("bound_s"), (int, float)) and running_raw["bound_s"] > 0:
                bounds.append(float(running_raw["bound_s"]))
            r_age = (
                float(running_raw["age_s"]) + brief_age
                if isinstance(running_raw.get("age_s"), (int, float))
                else brief_age
            )
            running_tuple = (
                {
                    "readable": r_state != "unknown",
                    "complete": r_state == "fresh" and isinstance(running_raw.get("items"), list),
                    "queue_readable": running_raw.get("waiting") is not None,
                    "items": running_raw.get("items") if isinstance(running_raw.get("items"), list) else [],
                },
                r_age,
            )
        ended_tuple: tuple[dict[str, Any], float] | None = None
        if isinstance(ended_raw, Mapping):
            e_state = ended_raw.get("state")
            items = ended_raw.get("items")
            if "start_reasons" in ended_raw and e_state != "unknown":
                # The full seat history must belong to this brief, even across a concurrent refresh.
                history = _read_snapshot_json(ctx, snapshot_store.SEAT_ENDED_KEY, now)
                items = None
                if history and history[2].collected_at == record.collected_at:
                    snapshot_store._withhold_unconfirmed_titles({"ended": history[0]}, confirmed)
                    items = history[0].get("items")
                if not isinstance(items, list) or len(items) != sum(ended_raw[k] for k in ("total", "failed", "deferred", "not_started")):
                    e_state = "unknown"
            if isinstance(ended_raw.get("bound_s"), (int, float)) and ended_raw["bound_s"] > 0:
                bounds.append(float(ended_raw["bound_s"]))
            e_age = (
                float(ended_raw["age_s"]) + brief_age
                if isinstance(ended_raw.get("age_s"), (int, float))
                else brief_age
            )
            ended_tuple = (
                {
                    "readable": e_state != "unknown",
                    "complete": e_state == "fresh",
                    "window_hours": ended_raw.get("window_hours"),
                    "items": items if isinstance(items, list) else [],
                },
                e_age,
            )
        return running_tuple, ended_tuple, (max(bounds) if bounds else default_bound)

    # The worker reading may be older than GitHub's last word on a repository, so its rows are checked again here.
    confirmed = git_hygiene_router.confirmed_public_by_key(ctx)

    def stored(which: tuple[str]) -> tuple[dict[str, Any], float] | None:
        reading = fleet_workers_router.stored_work(ctx, which)
        if reading is None:
            return None
        work = {**reading[0], "items": [dict(item) for item in reading[0].get("items") or () if isinstance(item, Mapping)]}
        snapshot_store._withhold_unconfirmed_titles({"running": work}, confirmed)
        # ``complete`` speaks of this server's own store. A server that did not report, or not in full, is a gap too.
        reports_whole = all(report.get("complete") is True for report in work.get("server_reports") or ())
        work["complete"] = work.get("complete") is True and not work.get("unseen_servers") and reports_whole
        return work, reading[1]

    return stored(fleet_workers_router.RUNNING_WORK), stored(fleet_workers_router.ENDED_WORK), default_bound


def _task_group(state: object) -> str:
    """Keep seat and server counts consistent with the fleet collector's live states."""
    if state in ("starting", "working", "in_review"):
        return "running"
    if state in ("waiting", "waiting_gone"):
        return "queued"
    if state == "gone":
        return "gone"
    return "unknown"


def _tasks_section(ctx: MonitorContext, seat: str, now: datetime) -> tuple[dict[str, Any], set[str]]:
    """Group current and recently ended tasks of ``seat`` from stored worker snapshots."""
    seat_ids = set(_seat_recipients(seat))
    owners = _task_owners_map(ctx, now)

    running_stored, ended_stored, bound = _stored_work_sources(ctx, now)

    groups: dict[str, list[dict[str, Any]]] = {"running": [], "queued": [], "gone": [], "unknown": []}
    ended_items: list[dict[str, Any]] = []
    seat_task_ids: set[str] = set()
    reasons: list[str] = []
    ages: list[float] = []
    unattributed_count = 0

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
                match = _classify_task_seat_match(raw, seat, seat_ids, owners)
                if match == "unattributed":
                    unattributed_count += 1
                    continue
                if match != "match":
                    continue
                task_id = raw.get("task_id")
                if isinstance(task_id, str):
                    seat_task_ids.add(task_id)
                group = _task_group(raw.get("state"))
                groups[group].append({
                    "task_id": task_id,
                    "state": "unknown" if group == "unknown" else raw.get("state"),
                    "agent": raw.get("agent"),
                    "model": raw.get("model"),
                    "repository": raw.get("repository"),
                    "title": raw.get("title"),
                    "server": raw.get("server"),
                    "started_at": raw.get("started_at"),
                    "limits": list(raw.get("limits") or []),
                })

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
                match = _classify_task_seat_match(raw, seat, seat_ids, owners)
                if match == "unattributed":
                    unattributed_count += 1
                    continue
                if match != "match":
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

    if unattributed_count > 0:
        reasons.append("some_task_owners_unknown")
    if groups["unknown"]:
        reasons.append("some_task_states_unknown")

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
            "unattributed_count": unattributed_count,
            "counts": {
                **{
                    name: None if running_stored is None or running_unreadable else len(rows)
                    for name, rows in groups.items()
                },
                "just_ended": None if ended_stored is None or not ended_stored[0].get("readable") else len(ended_items),
                "just_ended_failed": (
                    None
                    if ended_stored is None or not ended_stored[0].get("readable")
                    else sum(1 for item in ended_items if item.get("result") == "failed")
                ),
            },
            **{name: rows[:_MAX_TASK_ITEMS] for name, rows in groups.items()},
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
    if ci is None or review is None:
        return "unknown"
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
    if review == "pending":
        return "review"
    if merge_state == "clean" and ci == review == "success":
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


def _stored_pull_requests_source(
    ctx: MonitorContext, now: datetime,
) -> tuple[dict[str, Any], float] | None:
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "git:pull-requests", now)
        if snap is None:
            return None
        payload, age_s, record = snap
        if not snapshot_store.visibility_is_current(record, age_s, now=now.timestamp()):
            # Fail closed: redact unconfirmed public PR details when visibility proof has expired.
            rows = payload.get("repositories")
            if isinstance(rows, list):
                payload = {
                    **payload,
                    "repositories": [
                        git_hygiene_router._withhold_repository_row(r)
                        if isinstance(r, dict) and r.get("private") is False
                        else r
                        for r in rows
                    ],
                }
        return payload, age_s
    return git_hygiene_router.stored_pull_requests(ctx, schedule_refresh=False)


def _pull_requests_section(
    ctx: MonitorContext, seat: str, seat_task_ids: set[str], now: datetime,
) -> dict[str, Any]:
    """Open pull requests belonging to ``seat`` with what each waits for (cache-only)."""
    stored = _stored_pull_requests_source(ctx, now)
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
    snap = None
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "state:pages:v1", now)
        stored = (snap[0], snap[1]) if snap is not None else None
    else:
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
    attention = snapshot if snap is not None and snap[2].page_view == "attention" else page_attention(snapshot)
    observed_at = panel_values.timestamp(snapshot.get("generated_at")) or _iso(now - timedelta(seconds=age_s))
    return {
        "state": "stale" if stale else "fresh",
        "reason": "page_life_stale" if stale else None,
        "observed_at": observed_at,
        "age_s": round(age_s, 1),
        "total_with_missing": attention["total_with_missing"],
        "by_kind": attention["by_kind"],
        "items": attention["items"],
    }


def page_attention(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """The bounded seat summary. Age and stale state belong to the reading, not the collection."""
    projected = page_life.project_list_response(snapshot, missing="any")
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
    return {
        "availability": snapshot.get("availability"),
        "reason": snapshot.get("reason"),
        "generated_at": snapshot.get("generated_at"),
        "total_with_missing": len(raw_pages),
        "by_kind": dict(sorted(by_kind.items())),
        "items": items,
    }


def _owner_questions_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Open questions to the owner from the stored owner-waits reading."""
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "owner-waits:default", now)
        payload = snap[0] if snap is not None else None
    else:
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


def _cached_server_health(ctx: MonitorContext, now: datetime) -> tuple[dict[str, Any], float]:
    """Read server health and its stale bound from snapshot store (snapshot mode) or short-TTL cache (legacy).

    In snapshot mode, ``record.stale_after_s`` governs staleness (matching ``monitor_schedule.yaml``).
    In legacy mode, cached readings are served only while younger than ``_SERVERS_CACHE_TTL_S`` (15 s);
    once expired, Prometheus is queried fresh and only ``availability == 'ok'`` responses are cached.
    """
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "telemetry:servers:trusted", now)
        if snap is not None:
            payload, _age, record = snap
            bound = record.stale_after_s if record.stale_after_s > 0 else _SERVERS_STALE_AFTER_S
            return payload, bound
        return (
            {
                "availability": "unknown",
                "reason": "servers_snapshot_warming",
                "generated_at": _iso(now),
                "result": {"servers": []},
            },
            _SERVERS_STALE_AFTER_S,
        )
    key = ctx_scoped_ttl_key(ctx, "seat-view", "servers")
    stored = cache_get_stored(key)
    if stored is not None:
        cached_payload, age = stored
        if isinstance(cached_payload, dict) and cached_payload.get("availability") == "ok" and age < _SERVERS_CACHE_TTL_S:
            return cached_payload, _SERVERS_STALE_AFTER_S
    reading = telemetry_router._server_health_reading(ctx)
    if reading.get("availability") == "ok":
        cache_set(key, reading)
    return reading, _SERVERS_STALE_AFTER_S


def _live_workers_by_server(ctx: MonitorContext, now: datetime) -> dict[str, int] | None:
    """Live tasks by server, or None unless every server's list is complete and recent."""
    running, _ended, bound = _stored_work_sources(ctx, now)
    if running is None:
        return None
    work, age = running
    if age > bound or not work.get("readable") or not work.get("complete"):
        return None
    counts: dict[str, int] = {}
    for item in work["items"]:
        group = _task_group(item.get("state")) if isinstance(item, Mapping) else "unknown"
        if group == "unknown":
            return None
        if group != "running":
            continue
        server = item.get("server")
        key = server if isinstance(server, str) else ""
        counts[key] = counts.get(key, 0) + 1
    return counts


def _disk_census_by_server(ctx: MonitorContext, now: datetime) -> dict[str, Mapping[str, Any]]:
    if snapshot_store.is_snapshot_serve_mode(ctx):
        snap = _read_snapshot_json(ctx, "ops:disk", now)
        source: Mapping[str, Any] | None = snap[0] if snap is not None else None
    else:
        stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "ops", "disk"))
        source = stored[0] if stored is not None and isinstance(stored[0], Mapping) else None
    if source is None or source.get("status") != "ok":
        return {}
    by_server: dict[str, Mapping[str, Any]] = {}
    for row in source.get("servers") or ():
        if isinstance(row, Mapping) and isinstance(row.get("server"), str):
            by_server[row["server"]] = row
    return by_server


def _servers_section(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """Load, memory, disk, and live worker counts for both servers (main and second)."""
    health, stale_after_s = _cached_server_health(ctx, now)
    live_by_server = _live_workers_by_server(ctx, now)
    disk_census = _disk_census_by_server(ctx, now)
    raw_servers = (
        health.get("result", {}).get("servers")
        if isinstance(health.get("result"), Mapping)
        else None
    )
    slots = [slot for slot in (raw_servers if isinstance(raw_servers, list) else ()) if isinstance(slot, Mapping)]
    known_worker_keys: set[str] = {placement.MAIN}
    for slot in slots:
        hid = slot.get("host_id")
        if isinstance(hid, str) and hid:
            known_worker_keys.add(hid)
    unattributed_workers: int | None = (
        sum(count for key, count in live_by_server.items() if key not in known_worker_keys)
        if live_by_server is not None
        else None
    )

    items: list[dict[str, Any]] = []
    oldest_sample: datetime | None = None
    any_up = False
    any_down_or_unknown = False

    for slot in slots:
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

        worker_key = placement.MAIN if server_key == "main" else host_id
        if live_by_server is None or worker_key is None:
            live_workers: int | None = None
        else:
            assigned = live_by_server.get(worker_key, 0)
            # If any worker has no recorded server, a zero on one server cannot prove none run there.
            live_workers = None if assigned == 0 and (unattributed_workers or 0) > 0 else assigned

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
    elif age is not None and age > stale_after_s:
        sec_state, reason = "stale", "servers_metrics_stale"
    elif any_down_or_unknown:
        sec_state, reason = "partial", "some_servers_unavailable"
    elif live_by_server is None:
        sec_state, reason = "partial", "live_workers_unavailable"
    else:
        sec_state, reason = "fresh", None

    return {
        "state": sec_state,
        "reason": reason,
        "observed_at": observed_at,
        "age_s": age,
        "unattributed_workers": unattributed_workers,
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
