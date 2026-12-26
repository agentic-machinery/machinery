"""Efficiency metrics from durable Fleet Comms authority timestamps (no content).

Backlog, dead-letters and metrics read the authority tables read-only. The
legacy broker collectors are removed with the legacy stores (#515).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError
from lu_machinery.common.task_store_paths import CollectorTaskBatch, TaskRecordReadRefusal, read_cached_task_record
from lu_machinery.control_plane.storage import (
    Authority,
    ControlPlaneError,
    StoreId,
    assert_component_supported,
    resolve_authority,
)
from lu_machinery.control_plane.storage import connect as cp_connect
from lu_machinery.fleet_comms.authority import (
    CLEANUP_EXPIRY_REASON,
    DURABLE_CTO_RECIPIENT,
    RECIPIENT_SETTLED_REASON,
    load_external_recipients,
)
from lu_machinery.fleet_comms.opsec_store import batch_tasks_store, comms_plane_store
from lu_machinery.lib.readonly_sqlite import is_sqlite_connection, open_readonly
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME

# Alert thresholds are intentionally reported, not enforced here. #5646 owns
# consuming them. Dispatch uses the delegate default floor of 7,200 seconds.
DISPATCH_BOTTLENECK_THRESHOLD_S = 7_200
FORMAL_CF_PUBLICATION_THRESHOLD_S = 3_600
GATE_TO_MERGE_THRESHOLD_S = 3_600

# ``mergedAt`` is immutable once GitHub sets it. The plane connection opened
# below is read-only and must not grow a cache table, so facts live in a JSON
# file under ``batch_state/``. A null ``mergedAt`` is not final (the PR can
# still merge) and is never stored. Closed-unmerged PRs are left uncached
# because this lookup does not fetch ``closedAt``.
_MERGE_CACHE_ENV = "FLEET_COMMS_PR_MERGE_CACHE"
_GRAPHQL_BATCH_SIZE = 50
_GH_TIMEOUT_S = 30
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_AUTHORITY_BACKLOG_STATES = ("queued", "running")
_RETIRED_AGENTS = frozenset({"gemini"})


class EfficiencyMetricsReadError(ControlPlaneError):
    """Authority metrics could not be read; contains no driver details or content."""


def _authority_file_missing(db_path: Path) -> bool:
    """Only file-backed authorities depend on a local database file."""
    return resolve_authority(StoreId.FLEET_COMMS) is not Authority.PG and not db_path.is_file()


@contextmanager
def _connect_ro(db_path: Path) -> Iterator[Any]:
    """Open the configured authority read-only, without creating schema or files."""
    import psycopg
    from psycopg.rows import dict_row

    authority = assert_component_supported(StoreId.FLEET_COMMS, "efficiency_metrics")
    if authority is not Authority.PG and not db_path.is_file():
        raise FileNotFoundError(db_path)
    conn = (
        cp_connect(StoreId.FLEET_COMMS, path=db_path, read_only=True)
        if authority is Authority.PG
        else open_readonly(db_path)
    )
    try:
        if authority is Authority.PG:
            conn.row_factory = dict_row
            conn.autocommit = True
            conn.execute("SET TIME ZONE 'UTC'")
        else:
            conn.row_factory = sqlite3.Row
        yield conn
    except psycopg.Error as exc:
        raise EfficiencyMetricsReadError("control-plane store 'fleet_comms' metrics read failed") from exc
    finally:
        conn.close()


@contextmanager
def _read_snapshot(conn: Any) -> Iterator[None]:
    """Pin multi-statement authority reads to one consistent read-only snapshot."""
    if is_sqlite_connection(conn):
        conn.execute("BEGIN")
    else:
        conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    try:
        yield
    finally:
        with suppress(Exception):
            conn.execute("ROLLBACK")


def _placeholder(conn: Any) -> str:
    return "?" if is_sqlite_connection(conn) else "%s"


def _table_exists(conn: Any, name: str) -> bool:
    if is_sqlite_connection(conn):
        query = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
    else:
        query = "SELECT 1 FROM pg_class WHERE oid = to_regclass(%s) AND relkind IN ('r', 'p')"
    exists = conn.execute(query, (name,)).fetchone() is not None
    if not exists and not is_sqlite_connection(conn):
        raise EfficiencyMetricsReadError("control-plane store 'fleet_comms' metrics table unavailable")
    return exists


def _column_names(conn: Any, table: str) -> set[str]:
    if is_sqlite_connection(conn):
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return {
        str(r["attname"])
        for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%s) "
            "AND attnum > 0 AND NOT attisdropped",
            (table,),
        ).fetchall()
    }


def _delivery_latency(
    conn: Any, *, table: str, start: str, end: str, delivered_only: bool = False,
) -> dict[str, Any] | None:
    """Aggregate durable timestamps; identifiers are collector-owned constants."""
    if is_sqlite_connection(conn):
        duration = f"(julianday({end}) - julianday({start})) * 86400.0"
    else:
        duration = f"EXTRACT(EPOCH FROM ({end}::timestamptz - {start}::timestamptz))"
    state_filter = "AND status = 'delivered'" if delivered_only else ""
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS n, AVG({duration}) AS avg_s,
               MIN({duration}) AS min_s, MAX({duration}) AS max_s
        FROM {table}
        WHERE {end} IS NOT NULL AND {end} != ''
          AND {start} IS NOT NULL AND {start} != ''
          {state_filter}
        """
    ).fetchone()
    if not row or not row["n"]:
        return None
    return {
        "n": int(row["n"]),
        "avg": round(float(row["avg_s"] or 0.0), 3),
        "min": round(float(row["min_s"] or 0.0), 3),
        "max": round(float(row["max_s"] or 0.0), 3),
    }


def _empty_backlog(*, exclude_retired: bool) -> dict[str, Any]:
    return {
        "total": 0,
        "by_agent": {},
        "by_status": {},
        "exclude_retired": sorted(_RETIRED_AGENTS) if exclude_retired else [],
        "rows": [],
    }


def collect_delivery_backlog_authority(
    plane_db: Path,
    *,
    limit: int = 100,
    exclude_retired: bool = True,
) -> dict[str, Any]:
    """Authority-plane backlog from ``authority_deliveries`` (queued/running)."""
    if _authority_file_missing(plane_db):
        return _empty_backlog(exclude_retired=exclude_retired)
    with _connect_ro(plane_db) as conn:
        if not _table_exists(conn, "authority_deliveries"):
            return _empty_backlog(exclude_retired=exclude_retired)
        placeholders = ",".join(_placeholder(conn) for _ in _AUTHORITY_BACKLOG_STATES)
        rows = conn.execute(
            f"""
            SELECT delivery_id, message_id, recipient, state, attempt_count,
                   created_at, updated_at
            FROM authority_deliveries
            WHERE state IN ({placeholders})
            ORDER BY COALESCE(updated_at, created_at, '') DESC
            LIMIT {_placeholder(conn)}
            """,
            (*_AUTHORITY_BACKLOG_STATES, limit),
        ).fetchall()
        by_agent: dict[str, int] = {}
        by_status: dict[str, int] = {}
        out_rows: list[dict[str, Any]] = []
        for r in rows:
            agent = str(r["recipient"] or "")
            if exclude_retired and agent in _RETIRED_AGENTS:
                continue
            status = str(r["state"] or "")
            by_agent[agent] = by_agent.get(agent, 0) + 1
            by_status[status] = by_status.get(status, 0) + 1
            out_rows.append(
                {
                    "delivery_id": r["delivery_id"],
                    "message_id": r["message_id"],
                    "to_agent": agent,
                    "status": status,
                    "attempt_count": int(r["attempt_count"] or 0),
                    "dispatched_at": r["updated_at"] or r["created_at"],
                }
            )
        return {
            "total": len(out_rows),
            "by_agent": by_agent,
            "by_status": by_status,
            "exclude_retired": sorted(_RETIRED_AGENTS) if exclude_retired else [],
            "rows": out_rows,
        }


def collect_dead_letters_authority(plane_db: Path, *, limit: int = 100) -> dict[str, Any]:
    """Authority-plane dead letters from ``authority_dead_letters`` (metadata only)."""
    empty: dict[str, Any] = {"total": 0, "by_reason": {}, "rows": []}
    if _authority_file_missing(plane_db):
        return empty
    with _connect_ro(plane_db) as conn, _read_snapshot(conn):
        if not _table_exists(conn, "authority_dead_letters"):
            return empty
        total = conn.execute("SELECT COUNT(*) AS c FROM authority_dead_letters").fetchone()["c"]
        by_reason_rows = conn.execute(
            """
            SELECT reason_code, COUNT(*) AS c
            FROM authority_dead_letters
            GROUP BY reason_code
            ORDER BY c DESC
            """
        ).fetchall()
        rows = conn.execute(
            f"""
            SELECT dead_letter_id, delivery_id, job_id, reason_code, created_at
            FROM authority_dead_letters
            ORDER BY created_at DESC, dead_letter_id DESC
            LIMIT {_placeholder(conn)}
            """,
            (limit,),
        ).fetchall()
        return {
            "total": int(total),
            "by_reason": {str(r["reason_code"]): int(r["c"]) for r in by_reason_rows},
            "rows": [
                {
                    "dead_letter_id": r["dead_letter_id"],
                    "delivery_id": r["delivery_id"],
                    "job_id": r["job_id"],
                    "reason": r["reason_code"],
                    "reason_code": r["reason_code"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ],
        }


def collect_efficiency_metrics_authority(plane_db: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Aggregate authority-plane delivery/job efficiency (timestamps only)."""
    observed_at = normalize_observation_time(now)
    metrics: dict[str, Any] = {
        "content_included": False,
        "observed_at": format_utc_z(observed_at),
        "deliveries": {},
        "jobs": {},
        "dead_letters": 0,
        "latency_seconds": {},
    }
    if _authority_file_missing(plane_db):
        return metrics
    with _connect_ro(plane_db) as conn, _read_snapshot(conn):
        deliveries = _table_exists(conn, "authority_deliveries")
        if deliveries:
            for r in conn.execute(
                "SELECT state, COUNT(*) AS c FROM authority_deliveries GROUP BY state"
            ):
                metrics["deliveries"][str(r["state"])] = int(r["c"])
            latency = _delivery_latency(
                conn, table="authority_deliveries", start="created_at", end="completed_at",
            )
            if latency:
                metrics["latency_seconds"]["delivery_created_to_done"] = latency
            gemini_pending = conn.execute(
                f"""
                SELECT COUNT(*) AS c FROM authority_deliveries
                WHERE recipient = 'gemini'
                  AND state IN ({",".join(_placeholder(conn) for _ in _AUTHORITY_BACKLOG_STATES)})
                """,
                _AUTHORITY_BACKLOG_STATES,
            ).fetchone()["c"]
            metrics["retired_endpoint_pending"] = {"gemini": int(gemini_pending)}

        jobs = _table_exists(conn, "authority_jobs")
        if jobs:
            for r in conn.execute(
                "SELECT state, COUNT(*) AS c FROM authority_jobs GROUP BY state"
            ):
                metrics["jobs"][str(r["state"])] = int(r["c"])

        failure_summary = _authority_failure_windows(conn, deliveries=deliveries, jobs=jobs, now=observed_at)
        metrics.update(failure_summary)
        lifetime = failure_summary["failure_lifetime"]
        if "dead_letters" in lifetime:
            # Derive the raw dead-letter total from the exact same rows scanned for
            # failure_lifetime so concurrent writers can never split the breakdown.
            metrics["dead_letters"] = int(
                lifetime["dead_letters"] + lifetime.get("dead_letters_excluded_cleanup", 0)
            )

    return metrics


_REQUEST_MESSAGE_RECIPIENT = (
    "(SELECT m.recipient FROM comms_messages m WHERE m.message_id = j.subject_id AND j.job_kind = 'request')"
)

OBSERVATION_WINDOWS: dict[str, timedelta] = {
    "24h": timedelta(days=1),
    "7d": timedelta(days=7),
}
"""Rolling reconciliation windows shared by metrics and detail routes."""

EXPECTED_CLEANUP_REASONS: tuple[str, ...] = (CLEANUP_EXPIRY_REASON, RECIPIENT_SETTLED_REASON)
"""Dead-letter reasons written by designed cleanup (operator expiry or settled worker), not faults."""

_EXPECTED_CLEANUP_SET = frozenset(EXPECTED_CLEANUP_REASONS)
RECENT_DEAD_LETTERS_LIMIT = 50

AUTHORITY_DEAD_LETTER_ID_RE = re.compile(r"authority-dead-letter_[0-9a-f]{32}")
AUTHORITY_DELIVERY_ID_RE = re.compile(r"authority-delivery_[0-9a-f]{32}")
AUTHORITY_JOB_ID_RE = re.compile(r"authority-job_[0-9a-f]{32}")
EVENT_SET_VERSION_RE = re.compile(r"[0-9a-f]{64}")


def event_set_version(event_ids: Sequence[str]) -> str:
    """Stable SHA-256 fingerprint of an ordered event-ID set for cross-page reconciliation."""
    return hashlib.sha256("\n".join(event_ids).encode("utf-8")).hexdigest()


def normalize_observation_time(now: datetime | None = None) -> datetime:
    """Truncate the observation instant to whole-second UTC to match canonical authority timestamps."""
    return (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)


def format_utc_z(value: datetime) -> str:
    """Format an aware timestamp as whole-second canonical UTC (``YYYY-MM-DDTHH:MM:SSZ``)."""
    return normalize_observation_time(value).isoformat().replace("+00:00", "Z")


def observation_window_bounds(since: str, *, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return inclusive whole-second UTC ``(cutoff, observed_at)`` bounds for a rolling window.

    Raises ``ValueError("window_out_of_range")`` when subtracting the window underflows ``datetime.min``.
    """
    observed_at = normalize_observation_time(now)
    try:
        cutoff = observed_at - OBSERVATION_WINDOWS[since]
    except OverflowError as exc:
        raise ValueError("window_out_of_range") from exc
    return cutoff, observed_at


@dataclass(frozen=True)
class FleetSeat:
    """One configured Fleet Comms owner seat and its admitted authority recipient aliases."""

    seat: str
    kind: str
    epic: str | None
    recipients: tuple[str, ...]


def load_fleet_seat_roster() -> tuple[list[FleetSeat], str, str]:
    """Load driver and external seats once so metrics and delivery routes share canonical seat keys."""
    # Lazy imports: fleet_comms CLI imports this module at startup under ``python -I``,
    # and driver_lanes mutates sys.path on import; only Monitor API routes call this roster helper.
    from lu_machinery import agent_identity
    from lu_machinery.ops import driver_lanes

    seats: list[FleetSeat] = []
    driver_roster = "available"
    try:
        lanes = driver_lanes.load_registry().lanes
    except (OSError, ValueError, RuntimeError):
        lanes = ()
        driver_roster = "unavailable"
    for lane in lanes:
        cto = lane.name == "cto"
        recipients = (
            (DURABLE_CTO_RECIPIENT, lane.sender)
            if cto and lane.sender != DURABLE_CTO_RECIPIENT
            else (lane.sender,)
        )
        seats.append(FleetSeat(lane.name, "cto" if cto else "driver", lane.epic, recipients))

    external: tuple[str, ...]
    external_roster: str
    try:
        assignments_path = agent_identity.default_assignments_path()
    except (OSError, ValueError, RuntimeError):
        external, external_roster = (), "unavailable"
    else:
        external, external_roster = load_external_recipients(assignments_path)
    lane_names = {name for seat in seats for name in (seat.seat, *seat.recipients)}
    if lane_names.intersection(external):
        return seats, driver_roster, "unavailable"
    seats.extend(FleetSeat(name, "external", None, (name,)) for name in external)
    return seats, driver_roster, external_roster


def recipient_seat_map(seats: Sequence[FleetSeat]) -> dict[str, str]:
    """Map each unambiguous configured recipient alias to its canonical public seat key."""
    recipient_counts = Counter(name for item in seats for name in item.recipients)
    return {
        name: item.seat
        for item in seats
        for name in item.recipients
        if recipient_counts[name] == 1
    }


def _dead_letter_query(
    *, deliveries: bool, job_columns: set[str], message_recipient: str,
) -> str:
    """Shared body-free SQL projection over ``authority_dead_letters`` for metrics and detail."""
    job_state_expr = "j.state" if "state" in job_columns else "NULL"
    if deliveries and {"subject_id", "job_kind"} <= job_columns:
        return f"""SELECT l.dead_letter_id AS dead_letter_id,
                l.delivery_id AS delivery_id,
                l.job_id AS job_id,
                d.message_id AS delivery_message_id,
                j.job_kind AS job_kind,
                COALESCE(d.recipient, {message_recipient},
                (SELECT CASE WHEN COUNT(DISTINCT recipient) = 1 THEN MIN(recipient)
                    ELSE 'authority-job' END FROM authority_deliveries
                    WHERE message_id = j.subject_id AND j.job_kind = 'request')) AS recipient,
                l.created_at AS event_time, l.reason_code AS reason_code,
                COALESCE(d.state, {job_state_expr}, 'unknown') AS subject_state
                FROM authority_dead_letters l
                LEFT JOIN authority_deliveries d ON d.delivery_id = l.delivery_id
                LEFT JOIN authority_jobs j ON j.job_id = l.job_id"""
    if deliveries:
        return """SELECT l.dead_letter_id AS dead_letter_id,
                l.delivery_id AS delivery_id,
                l.job_id AS job_id,
                d.message_id AS delivery_message_id,
                NULL AS job_kind,
                COALESCE(d.recipient, 'authority-job') AS recipient, l.created_at AS event_time,
                l.reason_code AS reason_code,
                COALESCE(d.state, 'unknown') AS subject_state
                FROM authority_dead_letters l
                LEFT JOIN authority_deliveries d ON d.delivery_id = l.delivery_id"""
    return """SELECT dead_letter_id,
                delivery_id,
                job_id,
                NULL AS delivery_message_id,
                NULL AS job_kind,
                'authority-job' AS recipient, created_at AS event_time, reason_code,
                'unknown' AS subject_state
                FROM authority_dead_letters"""


def _authority_failure_windows(
    conn: Any, *, deliveries: bool, jobs: bool, now: datetime | None = None,
) -> dict[str, Any]:
    """Count terminal events, not creation cohorts; never read message bodies.

    Jobs with exactly one message recipient inherit it (a request message names
    it and has no delivery since #594; older ones also had one). Other jobs use the
    explicit authority-job bucket, keeping each event in exactly one group.
    Dead letters with an expected-cleanup reason (``expired_by_cleanup`` or
    ``recipient_settled``) record designed cleanup, not an unresolved fault: they
    are excluded from failure totals and reported under ``excluded_cleanup`` and
    ``failure_lifetime.dead_letters_excluded_cleanup`` so every stored row
    reconciles without inflating failure counts.
    """
    observed_at = normalize_observation_time(now)
    windows: dict[str, Any] = {label: {} for label in OBSERVATION_WINDOWS}
    lifetime: dict[str, int] = {}
    job_columns = _column_names(conn, "authority_jobs") if jobs else set()
    # A request message names its recipient; since #594 it has no delivery to name it.
    message_recipient = (
        _REQUEST_MESSAGE_RECIPIENT if _table_exists(conn, "comms_messages") else "NULL"
    )
    sources = {}
    if deliveries:
        sources["failed_deliveries"] = """SELECT recipient, COALESCE(completed_at, updated_at) AS event_time
            FROM authority_deliveries WHERE state = 'failed'"""
    if jobs:
        sources["failed_jobs"] = (
            f"""SELECT COALESCE({message_recipient},
                (SELECT CASE WHEN COUNT(DISTINCT recipient) = 1
                THEN MIN(recipient) ELSE 'authority-job' END FROM authority_deliveries
                WHERE message_id = j.subject_id AND j.job_kind = 'request')) AS recipient,
                COALESCE(j.completed_at, j.updated_at) AS event_time
                FROM authority_jobs j WHERE j.state = 'failed'"""
            if deliveries and {"subject_id", "job_kind", "completed_at"} <= job_columns else
            """SELECT 'authority-job' AS recipient, COALESCE(completed_at, updated_at) AS event_time
                FROM authority_jobs WHERE state = 'failed'"""
            if "completed_at" in job_columns else
            """SELECT 'authority-job' AS recipient, updated_at AS event_time
                FROM authority_jobs WHERE state = 'failed'"""
        )
    if _table_exists(conn, "authority_dead_letters"):
        sources["dead_letters"] = _dead_letter_query(
            deliveries=deliveries, job_columns=job_columns, message_recipient=message_recipient,
        )
    # The same UTC parser handles SQLite text and PostgreSQL lifecycle text.
    # Queries are literals plus the constant fragment above; no identifiers or values are interpolated.
    cutoffs = {label: observed_at - delta for label, delta in OBSERVATION_WINDOWS.items()}
    for metric, query in sources.items():
        lifetime[metric] = 0
        recent_entries: dict[str, list[tuple[datetime, dict[str, str]]]] = {}
        undated_dead_letters = 0
        if metric == "dead_letters":
            lifetime["dead_letters_excluded_cleanup"] = 0
        for label in cutoffs:
            windows[label][metric] = {"total": 0, "by_recipient": {}}
            if metric == "dead_letters":
                windows[label][metric]["by_cause"] = dict.fromkeys(DEAD_LETTER_CAUSES, 0)
                windows[label][metric]["excluded_cleanup"] = {
                    "total": 0,
                    "by_reason": dict.fromkeys(EXPECTED_CLEANUP_REASONS, 0),
                }
                windows[label][metric]["recent"] = []
                recent_entries[label] = []
        for row in conn.execute(query):
            if metric == "dead_letters":
                reason_code = str(row["reason_code"])
                is_cleanup = reason_code in _EXPECTED_CLEANUP_SET
                if is_cleanup:
                    lifetime["dead_letters_excluded_cleanup"] += 1
                else:
                    lifetime[metric] += 1
            else:
                reason_code = ""
                is_cleanup = False
                lifetime[metric] += 1
            event_time = _parse_timestamp(row["event_time"])
            if event_time is None:
                if metric == "dead_letters" and not is_cleanup:
                    undated_dead_letters += 1
                continue
            for label, cutoff in cutoffs.items():
                if cutoff <= event_time <= observed_at:
                    bucket = windows[label][metric]
                    if is_cleanup:
                        excluded = bucket["excluded_cleanup"]
                        excluded["total"] += 1
                        excluded["by_reason"][reason_code] += 1
                        continue
                    bucket["total"] += 1
                    recipient = str(row["recipient"])
                    grouped = bucket["by_recipient"]
                    grouped[recipient] = grouped.get(recipient, 0) + 1
                    if "by_cause" in bucket:
                        is_job = row["job_id"] is not None
                        cause = dead_letter_cause(reason_code, is_job=is_job)
                        bucket["by_cause"][cause] += 1
                        recent_entries[label].append((
                            event_time,
                            {
                                "dead_letter_id": str(row["dead_letter_id"] or ""),
                                "dead_lettered_at": format_utc_z(event_time),
                                "cause": cause,
                                "recipient": recipient,
                                "state": str(row["subject_state"] or "unknown"),
                                "subject_kind": "job" if is_job else "delivery",
                            },
                        ))
        if metric == "dead_letters":
            for label, entries in recent_entries.items():
                entries.sort(
                    key=lambda item: (item[0], item[1]["dead_letter_id"]),
                    reverse=True,
                )
                recent_slice = [item[1] for item in entries[:RECENT_DEAD_LETTERS_LIMIT]]
                windows[label][metric]["recent"] = recent_slice
                total_window = int(windows[label][metric]["total"])
                omitted = max(0, total_window - len(recent_slice))
                if omitted > 0:
                    coverage_reason = "truncated_recent_sample"
                elif undated_dead_letters > 0:
                    coverage_reason = "undated_dead_letters_excluded"
                else:
                    coverage_reason = "complete"
                windows[label][metric]["recent_coverage"] = {
                    "returned": len(recent_slice),
                    "total": total_window,
                    "omitted": omitted,
                    "truncated": omitted > 0,
                    "undated_excluded": undated_dead_letters,
                    "event_set_version": event_set_version([item[1]["dead_letter_id"] for item in entries]),
                    "reason": coverage_reason,
                    "owner": "none" if coverage_reason == "complete" else "fleet-comms",
                }
    return {"failure_windows": windows, "failure_lifetime": lifetime}


def collect_dead_letter_events_authority(
    plane_db: Path,
    *,
    since: str = "7d",
    now: datetime | None = None,
    include_cleanup: bool = False,
    subject_kind: str | None = None,
    cause: str | None = None,
    recipients: Collection[str] | None = None,
    exclude_recipients: Collection[str] | None = None,
    expected_event_set_version: str | None = None,
    batch: CollectorTaskBatch | None = None,
    limit: int = RECENT_DEAD_LETTERS_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Page body-free dead-letter events (both delivery and job) over exact metric bounds."""
    if since != "all" and since not in OBSERVATION_WINDOWS:
        raise ValueError(f"unknown_since: {since}")
    if limit < 0 or offset < 0:
        raise ValueError("limit and offset must be non-negative")
    if since != "all":
        cutoff, observed_at = observation_window_bounds(since, now=now)
    else:
        cutoff = None
        observed_at = normalize_observation_time(now)
    window_meta = {
        "since": format_utc_z(cutoff) if cutoff is not None else None,
        "until": format_utc_z(observed_at),
        "bounds": "[since,until]" if cutoff is not None else "(all,until]",
    }
    empty_cleanup = {
        "total": 0,
        "by_reason": dict.fromkeys(EXPECTED_CLEANUP_REASONS, 0),
    }
    if _authority_file_missing(plane_db):
        return {
            "availability": "db_missing",
            "observed_at": format_utc_z(observed_at),
            "window": window_meta,
            "total": None,
            "rows": [],
            "excluded_cleanup": empty_cleanup,
            "coverage": {
                "complete": False,
                "reason": "db_missing",
                "owner": "fleet-comms",
                "undated_excluded": 0,
            },
        }
    recipient_allow = frozenset(recipients) if recipients is not None else None
    recipient_deny = frozenset(exclude_recipients) if exclude_recipients is not None else None
    with _connect_ro(plane_db) as conn, _read_snapshot(conn):
        if not _table_exists(conn, "authority_dead_letters"):
            return {
                "availability": "table_missing",
                "observed_at": format_utc_z(observed_at),
                "window": window_meta,
                "total": None,
                "rows": [],
                "excluded_cleanup": empty_cleanup,
                "coverage": {
                    "complete": False,
                    "reason": "table_missing",
                    "owner": "fleet-comms",
                    "undated_excluded": 0,
                },
            }
        deliveries = _table_exists(conn, "authority_deliveries")
        jobs = _table_exists(conn, "authority_jobs")
        job_columns = _column_names(conn, "authority_jobs") if jobs else set()
        message_recipient = (
            _REQUEST_MESSAGE_RECIPIENT if _table_exists(conn, "comms_messages") else "NULL"
        )
        query = _dead_letter_query(
            deliveries=deliveries, job_columns=job_columns, message_recipient=message_recipient,
        )
        matched: list[tuple[datetime, dict[str, Any]]] = []
        excluded_total = 0
        excluded_by_reason: dict[str, int] = dict.fromkeys(EXPECTED_CLEANUP_REASONS, 0)
        undated_excluded = 0
        min_dt = datetime.min.replace(tzinfo=UTC)
        def dated_rows() -> Iterator[tuple[Any, datetime | None]]:
            # Keep undated rows for each filter's own coverage count. Discard
            # old history before the body-free projection enters the batch.
            for item in conn.execute(query):
                at = _parse_timestamp(item["event_time"])
                if at is None or ((cutoff is None or at >= cutoff) and at <= observed_at):
                    yield item, at

        candidates = dated_rows() if batch is None else batch.once(
            ("dead-letter-rows", plane_db, cutoff, observed_at, query), lambda: tuple(dated_rows()),
        )
        for row, event_time in candidates:
            reason_code = str(row["reason_code"])
            is_cleanup = reason_code in _EXPECTED_CLEANUP_SET
            is_job = row["job_id"] is not None
            row_subject_kind = "job" if is_job else "delivery"
            recipient = str(row["recipient"])
            if recipient_allow is not None and recipient not in recipient_allow:
                continue
            if recipient_deny is not None and recipient in recipient_deny:
                continue
            if subject_kind is not None and row_subject_kind != subject_kind:
                continue
            if cutoff is not None and event_time is None:
                if not is_cleanup or include_cleanup:
                    undated_excluded += 1
                continue
            if is_cleanup:
                excluded_total += 1
                excluded_by_reason[reason_code] += 1
                if not include_cleanup:
                    continue
            row_cause = (
                reason_code if is_cleanup else dead_letter_cause(reason_code, is_job=is_job)
            )
            if cause is not None and row_cause != cause:
                continue
            dead_letter_id = str(row["dead_letter_id"] or "")
            matched.append((
                event_time if event_time is not None else min_dt,
                {
                    "dead_letter_id": dead_letter_id,
                    "dead_lettered_at": format_utc_z(event_time) if event_time is not None else None,
                    "cause": row_cause,
                    "is_cleanup": is_cleanup,
                    "recipient": recipient,
                    "state": str(row["subject_state"] or "unknown"),
                    "subject_kind": row_subject_kind,
                    "delivery_id": str(row["delivery_id"]) if row["delivery_id"] is not None else None,
                    "message_id": (
                        str(row["delivery_message_id"])
                        if row["delivery_message_id"] is not None
                        else None
                    ),
                    "job_id": str(row["job_id"]) if row["job_id"] is not None else None,
                    "job_kind": str(row["job_kind"]) if row["job_kind"] is not None else None,
                },
            ))
        matched.sort(key=lambda item: (item[0], item[1]["dead_letter_id"]), reverse=True)
        current_version = event_set_version([item[1]["dead_letter_id"] for item in matched])
        excluded_payload = {
            "total": excluded_total,
            "by_reason": excluded_by_reason,
        }
        if expected_event_set_version is not None and current_version != expected_event_set_version:
            return {
                "availability": "available",
                "observed_at": format_utc_z(observed_at),
                "window": window_meta,
                "event_set_version": current_version,
                "expected_event_set_version": expected_event_set_version,
                "total": None,
                "rows": [],
                "excluded_cleanup": excluded_payload,
                "coverage": {
                    "complete": False,
                    "reason": "event_set_changed",
                    "owner": "fleet-comms",
                    "undated_excluded": undated_excluded,
                },
            }
        total = len(matched)
        page = [item[1] for item in matched[offset : offset + limit]]
        return {
            "availability": "available",
            "observed_at": format_utc_z(observed_at),
            "window": window_meta,
            "event_set_version": current_version,
            "total": total,
            "rows": page,
            "excluded_cleanup": excluded_payload,
            "coverage": {
                "complete": undated_excluded == 0,
                "reason": (
                    "undated_dead_letters_excluded" if undated_excluded > 0 else "complete"
                ),
                "owner": "fleet-comms" if undated_excluded > 0 else "none",
                "undated_excluded": undated_excluded,
            },
        }


DEAD_LETTER_CAUSES = (
    "recipient_not_registered", "recipient_settled", "attempts_exhausted", "expired_unread",
    "worker_failed", "job_expired", "other",
)
"""Failure causes of a dead letter, in display order (#594); ``other`` keeps every row counted once."""

_DELIVERY_DEAD_LETTER_CAUSES = {
    "recipient_not_registered": "recipient_not_registered",
    "recipient_settled": "recipient_settled",
    "attempts_exhausted": "attempts_exhausted",
    "deadline_expired": "expired_unread",
    "worker_failed": "worker_failed",
}


def dead_letter_cause(reason_code: object, *, is_job: bool) -> str:
    """Map a stored dead-letter ``reason_code`` to its display cause; a job's deadline is ``job_expired``."""
    if is_job:
        return "job_expired" if reason_code == "deadline_expired" else "other"
    return _DELIVERY_DEAD_LETTER_CAUSES.get(str(reason_code), "other")


def delivery_dead_letter_cause(reason_code: object) -> str:
    """Map a delivery dead-letter ``reason_code`` to its closed display cause, preserving cleanup expiry."""
    if str(reason_code) == CLEANUP_EXPIRY_REASON:
        return CLEANUP_EXPIRY_REASON
    return dead_letter_cause(reason_code, is_job=False)


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 lifecycle timestamp as an aware UTC value."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


_MAX_EPIC_DIGITS = 18
_MAX_TASK_FAMILY_CHARS = 128
_MAX_HARD_TIMEOUT_S = 365 * 24 * 3600
# Largest task record read. Measured read-only over every ``*.json`` under
# ``batch_state/tasks`` (hot and archive, 2026-10-20): genuine records reach
# 18,666,561 bytes (~17.8 MiB, review dispatches embedding their prompt), so
# 32 MiB leaves ~1.8x headroom. Anything larger is counted, never parsed.
_MAX_TASK_RECORD_BYTES = 32 * 1024 * 1024


def _valid_stream_epic(value: object) -> str | None:
    """Return a canonical epic number for a bounded non-negative int or ASCII-digit string.

    Digit strings are canonicalised textually, never through ``int()``, so an
    oversized value cannot hit Python's integer-string-conversion limit; anything
    longer than ``_MAX_EPIC_DIGITS`` after stripping leading zeros is invalid.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if 0 <= value < 10**_MAX_EPIC_DIGITS else None
    if isinstance(value, str):
        digits = value.strip()
        if digits.isascii() and digits.isdigit():
            canonical = digits.lstrip("0") or "0"
            return canonical if len(canonical) <= _MAX_EPIC_DIGITS else None
    return None


def _valid_task_family(value: object) -> str | None:
    """Return a stripped task family only when it is a non-empty, bounded string."""
    if isinstance(value, str):
        family = value.strip()
        return family if 0 < len(family) <= _MAX_TASK_FAMILY_CHARS else None
    return None


def _identity(record: dict[str, Any]) -> tuple[str | None, str | None]:
    """Read only explicit lifecycle identity fields; never infer from labels.

    A malformed value (list, dict, float, bool, blank) is treated as absent so it
    can never become a group key.
    """
    return (
        _valid_stream_epic(record.get("stream_epic")),
        _valid_task_family(record.get("task_family")),
    )


def _task_identity(record: dict[str, Any]) -> tuple[str | None, str | None]:
    """Read dispatch identity from the task-lifecycle carrier, then top-level keys.

    Producers write ``task_lifecycle.identity`` (``task-lifecycle-carrier.v1``);
    top-level ``stream_epic``/``task_family`` remain a per-field fallback for older
    records. Each field is validated before precedence, so an invalid carrier value
    falls through to a valid top-level one. The list-valued
    ``dor_preflight.stream_epic`` is ambiguous and is never consulted.
    """
    lifecycle = record.get("task_lifecycle")
    carrier = lifecycle.get("identity") if isinstance(lifecycle, dict) else None
    if isinstance(carrier, dict):
        stream, family = _identity(carrier)
    else:
        stream, family = None, None
    fallback_stream, fallback_family = _identity(record)
    return (stream or fallback_stream, family or fallback_family)


def _percentile(samples: list[float], percentile: float) -> float:
    """Linearly interpolate sorted samples at index ``(n - 1) * percentile``."""
    ordered = sorted(samples)
    index = (len(ordered) - 1) * percentile
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def _span_summary(durations: list[float], backlog_ages: list[float]) -> dict[str, Any]:
    """Summarize one span without emitting individual events or content."""
    summary: dict[str, Any] = {
        "n": len(durations),
        "backlog_age_s": round(max(backlog_ages), 3) if backlog_ages else None,
        "raw": {
            "event_count": len(durations) + len(backlog_ages),
            "duration_count": len(durations),
            "unfinished_count": len(backlog_ages),
        },
        "duration_s": {},
    }
    if durations:
        summary["duration_s"] = {
            "min": round(min(durations), 3),
            "max": round(max(durations), 3),
            "avg": round(sum(durations) / len(durations), 3),
        }
        if len(durations) >= 20:
            summary["duration_s"]["p50"] = round(_percentile(durations, 0.50), 3)
            summary["duration_s"]["p95"] = round(_percentile(durations, 0.95), 3)
    return summary


def _new_buckets() -> dict[str, dict[str, list[float]]]:
    return {
        "dispatch": {"durations": [], "backlog_ages": []},
        "formal_cf_publication": {"durations": [], "backlog_ages": []},
        "gate_to_merge": {"durations": [], "backlog_ages": []},
    }


def _add_event(
    buckets: dict[str, dict[str, dict[str, dict[str, list[float]]]]],
    *,
    dimension: str,
    identity: str | None,
    span: str,
    duration: float | None,
    backlog_age: float | None,
) -> None:
    key = identity or "unclassified"
    group = buckets[dimension].setdefault(key, _new_buckets())
    if duration is not None:
        group[span]["durations"].append(duration)
    if backlog_age is not None:
        group[span]["backlog_ages"].append(backlog_age)


def _default_merge_cache_path() -> Path | None:
    """Shared cache under the configured state root, or ``None`` when unconfigured."""
    override = os.environ.get(_MERGE_CACHE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    try:
        return state_paths.pr_merge_cache_path()
    except MachineryConfigError:
        return None


def _fact_key(repo: str, pr_number: int) -> str:
    return f"{repo}#{pr_number}"


def _load_merge_facts(path: Path | None) -> dict[str, str]:
    """Read cached non-null merge timestamps. Missing or corrupt files are empty."""
    if path is None or not path.is_file():
        return {}
    try:
        raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    facts = raw.get("facts")
    if not isinstance(facts, dict):
        return {}
    loaded: dict[str, str] = {}
    for key, value in facts.items():
        if isinstance(key, str) and isinstance(value, str) and _parse_timestamp(value) is not None:
            loaded[key] = value
    return loaded


def _store_merge_facts(path: Path, facts: dict[str, str]) -> None:
    """Atomically replace the cache. A write failure leaves metrics fail-open."""
    payload = json.dumps(
        {"schema": "pr-merge-facts.v1", "facts": dict(sorted(facts.items()))},
        separators=(",", ":"),
    )
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(payload + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            return


def _graphql_failure_message(payload: object) -> str:
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            message = errors[0].get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()[:300]
    return "graphql response missing data"


def _parse_merge_fact_payload(
    payload: object,
    batch: list[tuple[str, int]],
) -> dict[tuple[str, int], tuple[datetime | None, str | None, str | None]]:
    """Map each PR to ``(merged_at, error, cacheable_raw)``.

    ``cacheable_raw`` is set only for a parsed non-null ``mergedAt``. A JSON
    null is an open or unmerged PR: no error, and nothing to cache.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        message = _graphql_failure_message(payload)
        return {key: (None, message, None) for key in batch}

    data: dict[str, Any] = payload["data"]
    error_paths: set[tuple[str, str]] = set()
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if isinstance(path, list) and len(path) >= 2:
                error_paths.add((str(path[0]), str(path[1])))

    grouped: dict[str, list[int]] = {}
    for repo, number in batch:
        grouped.setdefault(repo, []).append(number)

    parsed: dict[tuple[str, int], tuple[datetime | None, str | None, str | None]] = {}
    for index, (repo, numbers) in enumerate(grouped.items()):
        repo_alias = f"r{index}"
        node = data.get(repo_alias)
        if not isinstance(node, dict):
            for number in numbers:
                parsed[(repo, number)] = (None, "graphql repository missing", None)
            continue
        for number in numbers:
            alias = f"p{number}"
            key = (repo, number)
            had_error = (repo_alias, alias) in error_paths
            if had_error or alias not in node:
                parsed[key] = (None, "graphql pull request lookup failed", None)
                continue
            pr = node[alias]
            if pr is None:
                # Explicit null and no field error: still open, or closed without a merge.
                parsed[key] = (None, None, None)
                continue
            if not isinstance(pr, dict):
                parsed[key] = (None, "graphql pull request lookup failed", None)
                continue
            raw = pr.get("mergedAt")
            if raw is None:
                parsed[key] = (None, None, None)
                continue
            if not isinstance(raw, str):
                parsed[key] = (None, "invalid mergedAt timestamp", None)
                continue
            merged_at = _parse_timestamp(raw)
            if merged_at is None:
                parsed[key] = (None, "invalid mergedAt timestamp", None)
                continue
            parsed[key] = (merged_at, None, raw)
    return parsed


def _fetch_merge_facts(
    missing: list[tuple[str, int]],
) -> dict[tuple[str, int], tuple[datetime | None, str | None, str | None]]:
    """Read merge facts through the shared REST client in bounded batches."""
    fetched: dict[tuple[str, int], tuple[datetime | None, str | None, str | None]] = {}
    valid: list[tuple[str, int]] = []
    for repo, number in missing:
        if number <= 0 or _REPO_RE.fullmatch(repo) is None:
            fetched[(repo, number)] = (None, "invalid repository or pull request", None)
        else:
            valid.append((repo, number))

    for start in range(0, len(valid), _GRAPHQL_BATCH_SIZE):
        batch = valid[start : start + _GRAPHQL_BATCH_SIZE]
        try:
            from lu_machinery.publish.github import read

            proc = read(
                "merge-facts",
                batch=batch,
                timeout=_GH_TIMEOUT_S,
                capture_output=True,
                text=True,
            )
            stdout = proc.stdout or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            stderr = proc.stderr or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            try:
                payload = json_depth.loads(stdout, max_depth=512) if stdout.strip() else {}
            except json.JSONDecodeError as exc:
                for key in batch:
                    fetched[key] = (None, f"json_decode: {exc}", None)
                continue
            # Field errors make ``gh`` exit 1 while successful aliases stay in ``data``.
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                fetched.update(_parse_merge_fact_payload(payload, batch))
                continue
            if proc.returncode != 0:
                message = (stderr or stdout or "gh failed").strip()[:300]
                for key in batch:
                    fetched[key] = (None, message, None)
                continue
            fetched.update(_parse_merge_fact_payload(payload, batch))
        except subprocess.TimeoutExpired:
            for key in batch:
                fetched[key] = (None, f"GitHub merge facts timed out after {_GH_TIMEOUT_S}s", None)
        except Exception as exc:
            message = str(exc)[:300] or "gh failed"
            for key in batch:
                fetched[key] = (None, message, None)
    return fetched


def _resolve_pr_merge_facts(
    keys: list[tuple[str, int]],
    *,
    cache_path: Path | None,
) -> dict[tuple[str, int], tuple[datetime | None, str | None]]:
    """Return merge timestamps for ``keys``. Cache hits do not call ``gh``."""
    unique: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique.append(key)

    facts = _load_merge_facts(cache_path)
    resolved: dict[tuple[str, int], tuple[datetime | None, str | None]] = {}
    missing: list[tuple[str, int]] = []
    for repo, number in unique:
        raw = facts.get(_fact_key(repo, number))
        parsed = _parse_timestamp(raw) if raw else None
        if parsed is not None:
            resolved[(repo, number)] = (parsed, None)
        else:
            missing.append((repo, number))
    if not missing:
        return resolved

    fetched = _fetch_merge_facts(missing)
    updates: dict[str, str] = {}
    for key, (merged_at, error, raw) in fetched.items():
        resolved[key] = (merged_at, error)
        if raw:
            updates[_fact_key(*key)] = raw
    if updates and cache_path is not None:
        _store_merge_facts(cache_path, {**_load_merge_facts(cache_path), **updates})
    return resolved


def _task_record_paths(directory: Path, *, optional: bool) -> list[Path]:
    """Name-sorted ``*.json`` entries of ``directory``, whatever their type.

    Unlike ``iter_task_records`` this filters nothing by file type: a FIFO, a
    symlink loop or a directory named like a record is still an entry the
    collector is responsible for, so the caller can count it. ``optional``
    directories (the archive) may be absent.
    """
    try:
        with os.scandir(directory) as entries:
            # Sort the names, not Path objects: Path ordering is ~20x slower on a
            # ledger of tens of thousands of records, and one directory orders the same.
            names = sorted(entry.name for entry in entries if entry.name.endswith(".json"))
        return [directory / name for name in names]
    except (FileNotFoundError, NotADirectoryError):
        if optional:
            return []
        raise


def _read_task_record(path: Path) -> tuple[object, str | None]:
    """Return ``(parsed, None)`` or ``(None, error_kind)``; never block or raise.

    The path is ``stat``-ed (following symlinks, so a loop or dangling link is
    just an ``OSError``) before it is opened, so a FIFO or device is never
    opened. The open itself is non-blocking and re-checked with ``fstat`` to
    survive a swap between the two. At most ``_MAX_TASK_RECORD_BYTES + 1``
    bytes are read, so an oversized or growing file is never loaded whole.
    """
    try:
        # This collector historically follows valid record symlinks. Its trusted
        # target directory retains that contract; API callers supply their task root.
        record = read_cached_task_record(
            path, tasks_dir=path.resolve().parent, max_bytes=_MAX_TASK_RECORD_BYTES,
        )
        if record is None:
            # Classification is shared; retain this collector's shape-only
            # diagnostics so every scanned source remains accounted for.
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
                with os.fdopen(fd, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        return None, "task_record_not_regular"
                    if info.st_size > _MAX_TASK_RECORD_BYTES:
                        return None, "task_record_too_large"
                    raw = handle.read(_MAX_TASK_RECORD_BYTES + 1)
                if len(raw) > _MAX_TASK_RECORD_BYTES:
                    return None, "task_record_too_large"
                is_object = isinstance(json_depth.loads(raw.decode("utf-8"), max_depth=512), dict)
            except ValueError:
                return None, "task_record_unreadable"
            return None, "not_a_task_record" if is_object else "task_record_not_object"
        return record, None
    except TaskRecordReadRefusal as exc:
        return None, str(exc)
    except (OSError, RuntimeError, ValueError, RecursionError, MemoryError):
        # ValueError covers JSONDecodeError, UnicodeDecodeError and the
        # integer-string-conversion limit; RecursionError covers deep nesting;
        # OSError covers vanished, dangling, looping and permission-denied files.
        return None, "task_record_unreadable"


@dataclass(frozen=True, slots=True)
class _DispatchSample:
    """What one task record contributes to the dispatch span: a few fields, never content."""

    error_kind: str | None = None
    hard_timeout: int | None = None
    identity: tuple[str | None, str | None] | None = None
    started: datetime | None = None
    finished: datetime | None = None


def _dispatch_sample(path: Path) -> _DispatchSample:
    """Read one record and project the dispatch-span fields, or the error kind it reports."""
    record, read_error = _read_task_record(path)
    if read_error is not None:
        return _DispatchSample(error_kind=read_error)
    if record is None:
        return _DispatchSample()
    if not isinstance(record, dict):
        return _DispatchSample(error_kind="task_record_not_object")
    raw_timeout = record.get("hard_timeout")
    hard_timeout = (
        raw_timeout
        if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) and 0 <= raw_timeout <= _MAX_HARD_TIMEOUT_S
        else None
    )
    if "task_id" not in record:
        return _DispatchSample(error_kind="not_a_task_record", hard_timeout=hard_timeout)
    if record.get("started_at") is None:
        return _DispatchSample(error_kind="missing_started_at", hard_timeout=hard_timeout)
    started = _parse_timestamp(record.get("started_at"))
    if started is None:
        return _DispatchSample(error_kind="invalid_started_at", hard_timeout=hard_timeout)
    # An active status is never a settled dispatch, even if an old or
    # partially written record carries a finish timestamp.
    finished_raw = None if record.get("status") in ("running", "spawning") else record.get("finished_at")
    finished = _parse_timestamp(finished_raw)
    if finished_raw not in (None, "") and finished is None:
        return _DispatchSample(error_kind="invalid_finished_at", hard_timeout=hard_timeout)
    if finished is not None and finished < started:
        return _DispatchSample(error_kind="negative_duration", hard_timeout=hard_timeout)
    return _DispatchSample(hard_timeout=hard_timeout, identity=_task_identity(record), started=started, finished=finished)


# Per-process memo of dispatch samples, so a repeat scan parses only records that
# changed (a cold scan json-parses every record: seconds on a large ledger). One map
# per scanned tasks directory, path -> (stat identity, sample); each scan replaces
# its map with exactly the files it saw, so deleted records drop out, and at most
# _DISPATCH_SAMPLE_ROOTS directories are kept (least recently scanned evicted).
_DispatchStatKey = tuple[int, int, int, int, int]
_DISPATCH_SAMPLE_ROOTS = 4
# Git's racy-clean rule: a file modified within this window of the scan is not
# memoized, since a same-size rewrite inside one timestamp tick keeps its stat identity.
_DISPATCH_SAMPLE_RACY_NS = 2_000_000_000
_dispatch_sample_cache: OrderedDict[str, dict[str, tuple[_DispatchStatKey, _DispatchSample]]] = OrderedDict()
_dispatch_sample_lock = threading.Lock()
_wall_clock_ns: Callable[[], int] = time.time_ns


def _dispatch_samples(tasks_dir: Path, paths: list[Path]) -> list[_DispatchSample]:
    """Samples for ``paths`` in order; a record whose stat identity is unchanged is not re-read.

    The identity is (device, inode, size, mtime_ns, ctime_ns): an atomic replace
    changes the inode, an in-place write changes size or the timestamps, and ctime
    cannot be set back by ``utime``. A path that cannot be stat-ed is read uncached
    so it reports its own error kind.
    """
    root = os.fspath(tasks_dir)
    with _dispatch_sample_lock:
        previous = _dispatch_sample_cache.get(root, {})
    current: dict[str, tuple[_DispatchStatKey, _DispatchSample]] = {}
    samples: list[_DispatchSample] = []
    now_ns = _wall_clock_ns()
    for path in paths:
        name = os.fspath(path)
        try:
            info = os.stat(name)
        except OSError:
            samples.append(_dispatch_sample(path))
            continue
        key: _DispatchStatKey = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        entry = previous.get(name)
        sample = entry[1] if entry is not None and entry[0] == key else _dispatch_sample(path)
        if now_ns - max(info.st_mtime_ns, info.st_ctime_ns) > _DISPATCH_SAMPLE_RACY_NS:
            current[name] = (key, sample)
        samples.append(sample)
    with _dispatch_sample_lock:
        _dispatch_sample_cache[root] = current
        _dispatch_sample_cache.move_to_end(root)
        while len(_dispatch_sample_cache) > _DISPATCH_SAMPLE_ROOTS:
            _dispatch_sample_cache.popitem(last=False)
    return samples


def collect_stream_bottleneck_metrics(
    *,
    tasks_dir: Path,
    plane_db: Path,
    now: datetime | None = None,
    github_lookup: Callable[..., tuple[datetime | None, str | None]] | None = None,
    merge_cache_path: Path | None = None,
) -> dict[str, Any]:
    """Collect lifecycle-only per-stream bottlenecks from independent sources.

    Percentiles use linear interpolation of the sorted samples at ``(n - 1) * p``
    and are intentionally omitted until a span has at least twenty durations.
    Each source is fail-open: its errors are reported while other sources continue.
    Dispatch history includes records archived into ``tasks_dir/archive/`` (#8625).
    """
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    buckets: dict[str, dict[str, dict[str, dict[str, list[float]]]]] = {
        "by_stream_epic": {},
        "by_task_family": {},
    }
    errors: list[dict[str, Any]] = []
    dispatch_hard_timeouts: list[int] = []
    tasks_store = batch_tasks_store(reachable=tasks_dir.is_dir())
    plane_store = comms_plane_store(reachable=plane_db.is_file())

    def _dispatch_error(error_kind: str) -> dict[str, Any]:
        return {"source": "dispatch", "error_kind": error_kind, "store": tasks_store}

    def _plane_error(error_kind: str, *, source: str = "formal_cf") -> dict[str, Any]:
        return {"source": source, "error_kind": error_kind, "store": plane_store}

    def _github_error(error_kind: str, *, pr_number: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": "github",
            "error_kind": error_kind,
            "store": plane_store,
        }
        if pr_number is not None:
            payload["pr_number"] = pr_number
        return payload

    def add(
        identity: tuple[str | None, str | None],
        span: str,
        duration: float | None,
        backlog_age: float | None,
    ) -> None:
        _add_event(
            buckets,
            dimension="by_stream_epic",
            identity=identity[0],
            span=span,
            duration=duration,
            backlog_age=backlog_age,
        )
        _add_event(
            buckets,
            dimension="by_task_family",
            identity=identity[1],
            span=span,
            duration=duration,
            backlog_age=backlog_age,
        )

    try:
        if not tasks_dir.is_dir():
            raise FileNotFoundError("tasks_dir_missing")
        task_paths: list[Path] = []
        for directory, optional in ((tasks_dir, False), (tasks_dir / ARCHIVE_DIR_NAME, True)):
            try:
                task_paths.extend(_task_record_paths(directory, optional=optional))
            except OSError:
                errors.append(_dispatch_error("tasks_dir_unreadable"))
        for sample in _dispatch_samples(tasks_dir, task_paths):
            if sample.hard_timeout is not None:
                dispatch_hard_timeouts.append(sample.hard_timeout)
            if sample.error_kind is not None:
                errors.append(_dispatch_error(sample.error_kind))
                continue
            if sample.identity is None or sample.started is None:
                continue
            started, finished = sample.started, sample.finished
            add(
                sample.identity,
                "dispatch",
                (finished - started).total_seconds() if finished else None,
                max(0.0, (clock - started).total_seconds()) if finished is None else None,
            )
    except FileNotFoundError:
        errors.append(_dispatch_error("tasks_dir_missing"))
    except OSError:
        errors.append(_dispatch_error("tasks_dir_unreadable"))

    lookups: dict[tuple[str, int], tuple[datetime | None, str | None]] = {}
    try:
        if _authority_file_missing(plane_db):
            raise FileNotFoundError("plane_db_missing")
        with _connect_ro(plane_db) as conn:
            plane_store = comms_plane_store(reachable=True)
            if not (_table_exists(conn, "formal_review_jobs") and _table_exists(conn, "github_publications")):
                raise sqlite3.DatabaseError("required formal_review_jobs/github_publications tables missing")
            columns = _column_names(conn, "formal_review_jobs")
            publication_columns = _column_names(conn, "github_publications")
            optional_identity = [name for name in ("stream_epic", "task_family") if name in columns]
            publication_join = "p.review_id = j.review_id"
            if "status_context" in publication_columns:
                publication_join += " AND p.status_context = 'fleet/cross-family-review'"
            rows = conn.execute(
                "SELECT j.review_id, j.repository, j.pr_number, j.created_at, "
                "p.published_at"
                + "".join(f", j.{name}" for name in optional_identity)
                + f" FROM formal_review_jobs j LEFT JOIN github_publications p ON {publication_join}"
            ).fetchall()
            pending_merges: list[tuple[tuple[str | None, str | None], datetime, tuple[str, int]]] = []
            for row in rows:
                record = dict(row)
                identity = _identity(record)
                created = _parse_timestamp(record.get("created_at"))
                if created is None:
                    errors.append(_plane_error("invalid_formal_review_created_at"))
                    continue
                published_raw = record.get("published_at")
                published = _parse_timestamp(published_raw)
                if published_raw not in (None, "") and published is None:
                    errors.append(_plane_error("invalid_github_publication_published_at"))
                    continue
                if published is not None and published < created:
                    errors.append(_plane_error("negative_publication_duration"))
                    continue
                add(
                    identity,
                    "formal_cf_publication",
                    (published - created).total_seconds() if published else None,
                    max(0.0, (clock - created).total_seconds()) if published is None else None,
                )
                if published is None:
                    continue
                repo = str(record.get("repository") or "")
                try:
                    pr_number = int(record["pr_number"])
                except (KeyError, TypeError, ValueError):
                    errors.append(_github_error("invalid_pr_number"))
                    continue
                if not repo:
                    errors.append(_github_error("missing_repository"))
                    continue
                pending_merges.append((identity, published, (repo, pr_number)))

            if github_lookup is None:
                cache_path = merge_cache_path if merge_cache_path is not None else _default_merge_cache_path()
                try:
                    lookups = _resolve_pr_merge_facts(
                        [item[2] for item in pending_merges],
                        cache_path=cache_path,
                    )
                except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
                    lookups = {item[2]: (None, str(exc)[:300]) for item in pending_merges}
            else:
                for _row_identity, _published, cache_key in pending_merges:
                    if cache_key in lookups:
                        continue
                    repo, pr_number = cache_key
                    try:
                        lookups[cache_key] = github_lookup(repo=repo, pr_number=pr_number)
                    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
                        lookups[cache_key] = (None, str(exc))

            for identity, published, cache_key in pending_merges:
                merged, lookup_error = lookups.get(cache_key, (None, "pr_lookup_missing"))
                pr_number = cache_key[1]
                if lookup_error:
                    errors.append(_github_error("pr_lookup_failed", pr_number=pr_number))
                    continue
                if merged is not None and merged < published:
                    errors.append(_github_error("negative_merge_duration", pr_number=pr_number))
                    continue
                add(
                    identity,
                    "gate_to_merge",
                    (merged - published).total_seconds() if merged else None,
                    max(0.0, (clock - published).total_seconds()) if merged is None else None,
                )
    except FileNotFoundError:
        errors.append(_plane_error("plane_db_missing"))
    except (OSError, sqlite3.Error, ControlPlaneError):
        errors.append(_plane_error("plane_db_unreadable"))

    def summarize(groups: dict[str, dict[str, dict[str, list[float]]]]) -> dict[str, Any]:
        return {
            name: {span: _span_summary(**samples) for span, samples in spans.items()}
            for name, spans in sorted(groups.items())
        }

    by_stream = summarize(buckets["by_stream_epic"])
    by_family = summarize(buckets["by_task_family"])
    empty_spans = {span: _span_summary(**samples) for span, samples in _new_buckets().items()}
    return {
        "content_included": False,
        "threshold_seconds": {
            "dispatch": max([DISPATCH_BOTTLENECK_THRESHOLD_S, *dispatch_hard_timeouts]),
            "formal_cf_publication": FORMAL_CF_PUBLICATION_THRESHOLD_S,
            "gate_to_merge": GATE_TO_MERGE_THRESHOLD_S,
        },
        "percentile_method": "linear interpolation at sorted index (n - 1) * p; emitted only when n >= 20",
        "by_stream_epic": {key: value for key, value in by_stream.items() if key != "unclassified"},
        "by_task_family": {key: value for key, value in by_family.items() if key != "unclassified"},
        "unclassified": {
            "by_stream_epic": by_stream.get("unclassified", empty_spans),
            "by_task_family": by_family.get("unclassified", empty_spans),
        },
        "source_errors": errors,
    }
