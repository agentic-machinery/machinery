"""Fleet-comms CLI: plane status, formal-job get (RO), efficiency and authority tools.

Usage::

    .venv/bin/python -m scripts.fleet_comms plane-status
    .venv/bin/python -m scripts.fleet_comms formal-job get <review_id>
    .venv/bin/python -m scripts.fleet_comms metrics
    .venv/bin/python -m scripts.fleet_comms backlog
    .venv/bin/python -m scripts.fleet_comms dead-letters
    .venv/bin/python -m scripts.fleet_comms fleet status
    .venv/bin/python -m scripts.fleet_comms github-metrics
    .venv/bin/python -m scripts.fleet_comms authority-import --legacy-db /path/to/messages.db --source legacy-broker
    .venv/bin/python -m scripts.fleet_comms retention [--older-than-days 30] [--apply]

``formal-job get`` is read-only historical inspection of retired sealed-review rows.

``metrics`` / ``backlog`` / ``dead-letters`` are Sol PR-M efficiency surfaces
(metadata only; never message content). They read the Fleet Comms authority
tables; the legacy broker source is removed (#515).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from time import monotonic, sleep
from typing import Any

if __package__ in (None, ""):  # run as a file: put the repository root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines as split_jsonl_lines
from lu_machinery.common.repo_root import MachineryConfigError
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.control_plane.health import authority_collector_payload
from lu_machinery.control_plane.storage import StoreId, assert_component_supported
from lu_machinery.control_plane.storage import connect as cp_connect
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.fleet_comms.efficiency_metrics import (
    collect_dead_letters_authority,
    collect_delivery_backlog_authority,
    collect_efficiency_metrics_authority,
)
from lu_machinery.fleet_comms.opsec_store import (
    COMMS_RESPONSE_SCHEMA_VERSION,
    batch_tasks_store,
    comms_plane_store,
)
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root
from lu_machinery.lib.readonly_sqlite import SQLiteConnection

# This package's import name, as ``python -m`` runs it: from this module's unresolved location
# (design-v1 amendment 1), never __package__.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.fleet_comms"

_OMITTED = object()
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_FOUND = 1
EXIT_ERROR = 3


class FleetCommsCliError(RuntimeError):
    """CLI refused an operation."""


@contextmanager
def _active_acpx_transport() -> Iterator[None]:
    """Authorize ACPX active mode only for the explicit ``acp-discuss`` call."""
    variable = "LU_ACPX_TRANSPORT"
    previous = os.environ.get(variable)
    os.environ[variable] = "active"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = previous


def _json_dump(payload: Any, *, indent: int | None = 2) -> str:
    return json.dumps(payload, indent=indent, sort_keys=True, default=str) + "\n"


def cmd_plane_status(args: argparse.Namespace) -> int:
    """Dump ``read_plane_status`` JSON (same surface as Monitor API)."""
    from lu_machinery.fleet_comms.message_plane import read_plane_status

    root = Path(args.root).expanduser() if args.root else None
    repo_root = Path(args.repo_root).expanduser() if args.repo_root else None
    telemetry = Path(args.telemetry).expanduser() if args.telemetry else None
    status = read_plane_status(
        repo_root=repo_root,
        root=root,
        telemetry_path=telemetry,
        recent_limit=args.recent_limit,
    )
    sys.stdout.write(_json_dump(status))
    return EXIT_OK


def fleet_status_payload(
    status: dict[str, Any],
    repo_root: Path | None = None,
    epics_store: Any = _OMITTED,
    overview: dict[str, Any] | None = None,
    monitor_url: str | None = None,
) -> dict[str, Any]:
    """Return the shared facade status payload for CLI and Monitor callers."""
    if overview is None:
        from lu_machinery.fleet_comms.fleet_overview import OMITTED, build_fleet_overview

        overview = build_fleet_overview(
            repo_root=repo_root,
            epics_store=OMITTED if epics_store is _OMITTED else epics_store,
            monitor_url=monitor_url,
        )
    return {
        "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
        "plane_status": status,
        "health": _short_plane_health(status),
        "overview": overview,
    }


def _short_plane_health(status: dict[str, Any]) -> dict[str, Any]:
    """Return a compact health projection without creating a second authority."""
    schema = status.get("schema") or {}
    enabled = status.get("enabled") is True
    read_only = status.get("read_only") is True
    db_exists = schema.get("db_exists")
    return {
        "healthy": (
            enabled and read_only and db_exists is True
            and (status.get("store") or {}).get("reachable") is True
            and not schema.get("db_error")
            and schema.get("applied_version") is not None
        ),
        "authority": schema.get("authority"),
        "db_error": schema.get("db_error"),
        "enabled": enabled,
        "mode": status.get("mode"),
        "read_only": read_only,
        "db_exists": db_exists,
        "schema_version": schema.get("applied_version"),
    }


def cmd_fleet_status(args: argparse.Namespace) -> int:
    """Facade status: existing plane-status data plus a short health summary."""
    from lu_machinery.fleet_comms.message_plane import read_plane_status

    root = Path(args.root).expanduser() if args.root else None
    repo_root = Path(args.repo_root).expanduser() if args.repo_root else None
    telemetry = Path(args.telemetry).expanduser() if args.telemetry else None
    monitor_url = getattr(args, "monitor_url", None)
    status = read_plane_status(
        repo_root=repo_root,
        root=root,
        telemetry_path=telemetry,
        recent_limit=args.recent_limit,
    )
    sys.stdout.write(
        _json_dump(
            fleet_status_payload(
                status,
                repo_root=repo_root,
                monitor_url=monitor_url,
            )
        )
    )
    return EXIT_OK


def _monitor_base_url(monitor_url: str | None) -> str:
    """Normalize a Monitor base URL for sibling API paths (fail-open friendly)."""
    raw = (monitor_url or os.environ.get("AB_MONITOR_URL") or "http://127.0.0.1:8765").strip()
    raw = raw.rstrip("/")
    if raw.endswith("/api/state/summary"):
        raw = raw[: -len("/api/state/summary")].rstrip("/")
    if raw.endswith("/api"):
        raw = raw[: -len("/api")].rstrip("/")
    return raw


def _fetch_json_fail_open(url: str, *, timeout_seconds: float = 2.0) -> dict[str, Any]:
    """GET JSON; on any transport/parse failure return available=False (no secrets)."""
    import urllib.error
    import urllib.request

    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            snapshot = resp.headers.get("X-Snapshot-State")
            body = resp.read().decode("utf-8")
        payload = json_depth.loads(body, max_depth=512)
        if isinstance(payload, dict):
            if snapshot != "fresh":
                reason = snapshot if snapshot in {"stale", "unavailable"} else "unknown_snapshot"
                return {"available": False, "reason": reason, "payload": payload}
            return {"available": True, "payload": payload}
        return {"available": False, "reason": "non_object_json"}
    except (urllib.error.URLError, TimeoutError, ValueError, RecursionError, OSError) as exc:
        return {"available": False, "reason": type(exc).__name__}


# Active tasks older than this are exception-worthy (stale / hung).
_STALE_ACTIVE_AGE_S = 3600.0


def _delegate_tasks(source: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """A bounded page can still identify exceptions even when coverage is incomplete."""
    reason = source.get("reason")
    if not source.get("available"):
        reason = reason or "unavailable"
    payload = source.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        return [], reason or "missing_tasks"
    tasks = payload["tasks"]
    total = payload.get("total")
    if type(total) is not int or total < len(tasks):
        reason = reason or "invalid_total"
    elif total > len(tasks):
        reason = reason or "truncated"
    rows = [t for t in tasks if isinstance(t, dict) and isinstance(t.get("task_id"), str) and t["task_id"]]
    if len(rows) != len(tasks):
        reason = reason or "invalid_task"
    return rows, reason


def fleet_progress_payload(
    *,
    repo_root: Path | None = None,
    monitor_url: str | None = None,
    idle_store: Path | None = None,
    idle_events: list[dict[str, Any]] | None = None,
    delegate_active: dict[str, Any] | None = None,
    delegate_failed: dict[str, Any] | None = None,
    stale_active_age_s: float = _STALE_ACTIVE_AGE_S,
) -> dict[str, Any]:
    """Report idle-settle and delegate exceptions, including incomplete sources.

    Private #670 AC-PROGRESS: surfaces actionable exceptions only — never invents
    a second controller. Injected kwargs support unit tests without live HTTP.

    Delegate supervision uses the real Monitor contracts:
    - ``GET /api/delegate/tasks?status=failed`` for terminal failures
    - ``GET /api/delegate/active`` for stale running/spawning tasks (by age_s)
    """
    import urllib.parse

    from lu_machinery.fleet import idle_settle

    root = repo_root or Path.cwd()
    store_path = idle_store if idle_store is not None else idle_settle.default_store_path(root)
    idle_reason = None
    if idle_events is None:
        idle_events, idle_reason = idle_settle.load_events_with_reason(store_path)
    idle_report = idle_settle.build_report(idle_events)

    base = _monitor_base_url(monitor_url)
    if delegate_active is None:
        delegate_active = _fetch_json_fail_open(f"{base}/api/delegate/active")
    if delegate_failed is None:
        failed_query = urllib.parse.urlencode({"status": "failed", "limit": 20})
        delegate_failed = _fetch_json_fail_open(f"{base}/api/delegate/tasks?{failed_query}")

    failed, failed_reason = _delegate_tasks(delegate_failed)
    failed_tasks = [
        {"task_id": task["task_id"], "agent": task.get("agent"), "status": task.get("status") or "failed"}
        for task in failed
    ]
    active, active_reason = _delegate_tasks(delegate_active)
    stale_active: list[dict[str, Any]] = []
    for task in active:
        try:
            raw_age = task.get("age_s")
            age = float(raw_age) if raw_age is not None and not isinstance(raw_age, bool) else math.nan
        except (TypeError, ValueError, OverflowError):
            active_reason = active_reason or "invalid_age"
            continue
        if not math.isfinite(age) or age < 0:
            active_reason = active_reason or "invalid_age"
        elif age >= stale_active_age_s:
            stale_active.append({
                "task_id": task["task_id"],
                "agent": task.get("agent"),
                "status": task.get("status"),
                "age_s": age,
            })

    missing = int(idle_report.get("settle_events_missing_action") or 0)
    dishonest = int(idle_report.get("settle_events_dishonest") or 0)
    invalid = int(idle_report.get("settle_events_invalid_disposition") or 0)

    exceptions: list[dict[str, Any]] = []
    if missing:
        exceptions.append({"kind": "idle_settle_missing_action", "count": missing})
    if dishonest:
        exceptions.append({"kind": "idle_settle_dishonest", "count": dishonest})
    if invalid:
        exceptions.append({"kind": "idle_settle_invalid_disposition", "count": invalid})
    for source, reason in (
        ("idle_settle", idle_reason), ("delegate_active", active_reason), ("delegate_failed", failed_reason),
    ):
        if reason is not None:
            exceptions.append({"kind": f"{source}_unavailable", "reason": reason})
    for task in failed_tasks:
        exceptions.append({"kind": "delegate_failed", **task})
    for task in stale_active:
        exceptions.append({"kind": "delegate_stale_active", **task})

    return {
        "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
        "ac": "AC-PROGRESS",
        "idle_settle": {
            "store_exists": store_path.exists(),
            "available": idle_reason is None,
            "reason": idle_reason,
            "event_count": idle_report.get("event_count"),
            "missing_action": missing,
            "invalid_disposition": invalid,
            "dishonest": dishonest,
            "eligible_idle_opportunity_seconds": idle_report.get(
                "eligible_idle_opportunity_seconds"
            ),
        },
        "delegate": {
            "active_available": active_reason is None,
            "active_reason": active_reason,
            "failed_available": failed_reason is None,
            "failed_reason": failed_reason,
            "failed_tasks": failed_tasks,
            "stale_active": stale_active,
            "stale_active_age_s": stale_active_age_s,
        },
        "exceptions": exceptions,
        "exception_count": len(exceptions),
    }


def cmd_fleet_progress(args: argparse.Namespace) -> int:
    """Seat-facing AC-PROGRESS exception supervision over existing surfaces."""
    repo_root = Path(args.repo_root).expanduser() if args.repo_root else None
    idle_store = Path(args.idle_store).expanduser() if args.idle_store else None
    sys.stdout.write(
        _json_dump(
            fleet_progress_payload(
                repo_root=repo_root,
                monitor_url=getattr(args, "monitor_url", None),
                idle_store=idle_store,
            )
        )
    )
    return EXIT_OK


def cmd_broker_report(_args: argparse.Namespace) -> int:
    """Refuse the retired legacy Broker Ops report: its stores are removed (#515)."""
    sys.stderr.write(
        "fleet broker-report is retired: the legacy broker store and its telemetry are removed (#515); "
        f"use `{shlex.quote(sys.executable)} -I -m {_PACKAGE} fleet metrics` for the authority plane\n"
    )
    return 2


def fleet_help_payload() -> dict[str, Any]:
    """Map the seat-facing facade to the existing Truth and Eyes surfaces."""
    return {
        "truth": {
            "status": "fleet status (plane-status plus compact health)",
            "metrics": "fleet metrics (durable authority metrics)",
        },
        "eyes": {
            "board": "fleet board (cold-start driver board)",
            "backlog": "fleet backlog (pending deliveries)",
            "dead": "fleet dead (dead-letter inventory)",
            "progress": (
                "fleet progress (AC-PROGRESS exception supervision; CLI-only — "
                "no /api/fleet/facade/progress HTTP route yet)"
            ),
        },
        "note": "Thin facade only; Fleet Comms remains the authoritative message plane.",
    }


def cmd_fleet_help(_args: argparse.Namespace) -> int:
    """Map the facade to existing Truth and Eyes surfaces."""
    sys.stdout.write(
        _json_dump(fleet_help_payload())
    )
    return EXIT_OK


def cmd_fleet_exchange(args: argparse.Namespace) -> int:
    """Read body-free delivery and reply rows for one recipient since a UTC timestamp."""
    from lu_machinery.fleet_comms.exchange_rows import (
        ExchangeRowsError,
        dump_exchange_json,
        exchange_error_payload,
        read_exchange_rows,
    )

    raw_root = args.root
    if raw_root is not None and not str(raw_root).strip():
        sys.stdout.write(dump_exchange_json(exchange_error_payload("plane_root_unresolvable")))
        return EXIT_ERROR
    try:
        payload = read_exchange_rows(
            args.recipient,
            args.since,
            root=Path(raw_root) if raw_root is not None else None,
        )
    except ExchangeRowsError as exc:
        sys.stdout.write(dump_exchange_json(exchange_error_payload(exc.code)))
        return EXIT_ERROR
    sys.stdout.write(dump_exchange_json(payload))
    return EXIT_OK


def _resolve_plane_db(args: argparse.Namespace) -> Path:
    root = Path(args.root).expanduser() if getattr(args, "root", None) else default_plane_root()
    return validate_plane_root(root) / "comms.sqlite3"


def cmd_metrics(args: argparse.Namespace) -> int:
    """Efficiency metrics from durable authority timestamps (no content)."""
    payload = authority_collector_payload(
        collect_efficiency_metrics_authority, _resolve_plane_db(args),
    )
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def cmd_bottleneck_metrics(args: argparse.Namespace) -> int:
    """Per-stream lifecycle bottlenecks from task, plane, and GitHub metadata."""
    from lu_machinery.fleet_comms.efficiency_metrics import collect_stream_bottleneck_metrics

    tasks_dir = Path(args.tasks_dir).expanduser() if args.tasks_dir else default_tasks_dir()
    plane_db = _resolve_plane_db(args)
    # Always call the collector: it is fail-open per source and refuses to
    # sqlite3.connect-create a missing plane DB (is_file guard inside). Skipping
    # here would drop valid dispatch metrics when plane is uninit (Claude CF r4).
    payload = collect_stream_bottleneck_metrics(
        tasks_dir=tasks_dir,
        plane_db=plane_db,
    )
    payload["response_schema_version"] = COMMS_RESPONSE_SCHEMA_VERSION
    payload["tasks_store"] = batch_tasks_store(reachable=tasks_dir.is_dir())
    payload["plane_store"] = comms_plane_store(reachable=plane_db.is_file())
    if not plane_db.is_file():
        payload["db_missing"] = True
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def cmd_backlog(args: argparse.Namespace) -> int:
    """Pending delivery backlog excluding retired endpoints by default."""
    payload = authority_collector_payload(
        collect_delivery_backlog_authority, _resolve_plane_db(args),
        empty_fields={"total": 0, "by_agent": {}, "by_status": {}, "rows": []},
        limit=args.limit, exclude_retired=not args.include_retired,
    )
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def cmd_dead_letters(args: argparse.Namespace) -> int:
    """Dead-letter inventory (metadata only)."""
    payload = authority_collector_payload(
        collect_dead_letters_authority, _resolve_plane_db(args),
        empty_fields={"total": 0, "by_reason": {}, "rows": []},
        limit=args.limit,
    )
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def _open_plane_db_ro(root: Path) -> SQLiteConnection:
    db_path = validate_plane_root(root) / "comms.sqlite3"
    if not db_path.is_file():
        raise FleetCommsCliError(f"plane DB not found: {db_path}")
    assert_component_supported(StoreId.FLEET_COMMS, "comms_cli")  # #7482
    conn = cp_connect(StoreId.FLEET_COMMS, path=db_path, read_only=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: SQLiteConnection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def get_formal_review_job(
    review_id: str,
    *,
    root: Path | None = None,
    repo_root: Path | None = None,
    include_attempts: bool = True,
) -> dict[str, Any]:
    """Read-only formal-job dump from the plane SQLite (no PR-F service required).

    Tables are created by fleet-comms migrations (schema v1). This helper does
    **not** call writers, migrations, or GitHub.
    """
    rid = (review_id or "").strip()
    if not rid:
        raise FleetCommsCliError("review_id is required")

    plane_root = Path(root) if root is not None else default_plane_root(repo_root=repo_root)
    conn = _open_plane_db_ro(plane_root)
    try:
        if not _table_exists(conn, "formal_review_jobs"):
            raise FleetCommsCliError(
                f"formal_review_jobs table missing under {plane_root} "
                "(run fleet-comms migrations first)"
            )
        row = conn.execute(
            "SELECT * FROM formal_review_jobs WHERE review_id = ?",
            (rid,),
        ).fetchone()
        if row is None:
            raise FleetCommsCliError(f"formal review job not found: {rid}")

        payload = _row_to_dict(row)
        payload["attempts"] = []
        if include_attempts and _table_exists(conn, "formal_review_attempts"):
            attempts = conn.execute(
                """SELECT * FROM formal_review_attempts
                   WHERE review_id = ?
                   ORDER BY attempt_number ASC""",
                (rid,),
            ).fetchall()
            payload["attempts"] = [_row_to_dict(a) for a in attempts]
        return payload
    finally:
        conn.close()


def cmd_formal_job_get(args: argparse.Namespace) -> int:
    """Dump one formal review job (+ attempts) as JSON."""
    root = Path(args.root).expanduser() if args.root else None
    repo_root = Path(args.repo_root).expanduser() if args.repo_root else None
    try:
        payload = get_formal_review_job(
            args.review_id,
            root=root,
            repo_root=repo_root,
            include_attempts=not args.no_attempts,
        )
    except FleetCommsCliError as exc:
        message = str(exc)
        sys.stderr.write(message + "\n")
        if message.startswith("formal review job not found:"):
            return EXIT_NOT_FOUND
        return EXIT_ERROR
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def cmd_authority_import(args: argparse.Namespace) -> int:
    """Run an explicit, idempotent historical import into a chosen plane root.

    The command has no default source database and never contacts a live bridge;
    callers must name the legacy SQLite file or a JSONL record file explicitly.
    JSON output deliberately contains metadata/counts, never imported bodies.
    """
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    root = Path(args.root).expanduser() if args.root else None
    try:
        with AuthorityService(root=root) as service:
            if args.legacy_db:
                result = service.import_legacy_sqlite(
                    Path(args.legacy_db).expanduser(),
                    source=args.source,
                )
            else:
                record_path = Path(args.records_jsonl).expanduser()
                try:
                    lines = split_jsonl_lines(record_path.read_text(encoding="utf-8"))
                    records = [json_depth.loads(line, max_depth=512) for line in lines if line.strip()]
                except (OSError, json.JSONDecodeError) as exc:
                    raise FleetCommsCliError("authority_import_records_unreadable") from exc
                if not all(isinstance(record, dict) for record in records):
                    raise FleetCommsCliError("authority_import_records_must_be_objects")
                result = service.import_records(records, source=args.source)
    except AuthorityServiceError as exc:
        # Authority errors intentionally contain only stable codes; message
        # bodies and imported metadata are never printed by this command.
        sys.stderr.write(str(exc) + "\n")
        return EXIT_ERROR
    except FleetCommsCliError as exc:
        sys.stderr.write(str(exc) + "\n")
        return EXIT_ERROR
    sys.stdout.write(_json_dump(result.to_dict()))
    return EXIT_OK


def _authority_root(args: argparse.Namespace) -> Path | None:
    return Path(args.root).expanduser() if args.root else None


def _refuse_kimi_recipients(recipients: list[str] | tuple[str, ...]) -> None:
    """Kimi is not a bridge recipient: refuse from the arguments alone, before the authority DB is opened."""
    from lu_machinery.agent_runtime.retired_seat_admission import BRIDGE_MODE, KimiAdmissionRefused
    from lu_machinery.agent_runtime.target_admission import resolve_and_admit

    try:
        resolve_and_admit(tuple(recipients), mode=BRIDGE_MODE)
    except KimiAdmissionRefused as exc:
        raise FleetCommsCliError(str(exc)) from exc


def _refuse_unreadable_recipient(args: argparse.Namespace) -> int | None:
    """Refuse claim or receive when ``deliveries pending`` classifies the recipient as not drained.

    A live task is readable regardless of roster or alias membership. For
    every other name defer to the full pending classifier. Only proven
    ``recipient_not_registered`` and ``recipient_settled`` refuse; unknown standing
    (``recipient_standing_unverified``) and store/probe errors admit so doubt never
    hides mail. Never opens, initializes or writes the store on refusal.
    """
    from lu_machinery.fleet_comms.authority import (
        RECIPIENT_NOT_REGISTERED_REASON,
        RECIPIENT_SETTLED_REASON,
        _task_standing,
        pending_delivery_snapshot,
    )

    if _task_standing(args.recipient, include_queue=False) == "live":
        return None
    snapshot = pending_delivery_snapshot(args.recipient, root=_authority_root(args), limit=1)
    reason = snapshot.get("reason")
    if reason not in {RECIPIENT_NOT_REGISTERED_REASON, RECIPIENT_SETTLED_REASON}:
        return None
    name = " ".join(str(args.recipient or "").split())
    detail = (
        f"no drain reads {name}; check recipient standing with "
        + f"deliveries pending --recipient {shlex.quote(name)}. "
        + "A dispatched task's recipient is its bare task id."
    )
    sys.stdout.write(_json_dump({
        "error": reason,
        "recipient": name,
        "detail": detail,
        "content_included": False,
    }))
    return EXIT_ERROR


def _through_broker(verb: str, payload: dict[str, Any]) -> int:
    from lu_machinery.dispatcher.write_boundary import broker_call

    try:
        reply = broker_call(verb, payload)
    except OSError as exc:
        raise FleetCommsCliError("the Fleet relay is unavailable") from exc
    sys.stdout.write(reply["stdout"])
    sys.stderr.write(reply["stderr"])
    return EXIT_OK if reply["returncode"] == 0 else EXIT_ERROR


def _wait_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("timeout must be finite and non-negative")
    return seconds


def _wait_for_delivery(recipient: str, root: Path | None, timeout: float) -> dict[str, Any]:
    """Check durable state even at startup and on the final deadline probe."""
    from lu_machinery.fleet_comms.authority import pending_delivery_snapshot

    deadline = monotonic() + timeout
    while True:
        snapshot = pending_delivery_snapshot(recipient, root=root)
        if snapshot["probe"] != "ok":
            return {**snapshot, "result": "unknown"}
        if snapshot["count"]:
            return {**snapshot, "result": "pending"}
        remaining = deadline - monotonic()
        if remaining <= 0:
            return {**snapshot, "result": "timeout"}
        sleep(min(1.0, remaining))


def cmd_seat_wait(args: argparse.Namespace) -> int:
    """Wait for seat-waking mail, watched workers (including adopted ones), and their open PRs."""
    from lu_machinery.fleet_comms.seat_wait import resolve_cli_options, run_seat_wait

    if os.environ.get("LU_WRITE_BOUNDARY_BROKER"):
        raise FleetCommsCliError("read-only workers may only receive and ack their own deliveries without --root")
    try:
        opts = resolve_cli_options(args)
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_USAGE
    tasks_dir = Path(args.tasks_dir).expanduser() if args.tasks_dir else None
    payload, ok = run_seat_wait(
        recipient=opts["recipient"],
        extra_recipients=opts["extra_recipients"],
        timeout=opts["timeout"],
        watch_cto_tasks=opts["watch_cto_tasks"],
        watch_initiator=opts["watch_initiator"],
        watch_parent_task_id=opts["watch_parent_task_id"],
        deliver_mail=opts["deliver_mail"],
        prs=opts["prs"],
        root=_authority_root(args),
        tasks_dir=tasks_dir,
        worker_id=opts["worker_id"],
    )
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK if ok else EXIT_ERROR


def _bounded_turn_wait_timeout(value: str) -> float:
    seconds = _wait_timeout(value)
    if seconds > peer_relay.TURN_WAIT_MAX_TIMEOUT_S:
        raise argparse.ArgumentTypeError(
            f"timeout must be at most {peer_relay.TURN_WAIT_MAX_TIMEOUT_S} seconds per call"
        )
    return seconds


def cmd_coordinator_relay(args: argparse.Namespace) -> int:
    """Forward one bounded coordinator operation from a placed peer to main's SSH relay."""
    if os.environ.get("LU_WRITE_BOUNDARY_BROKER"):
        raise FleetCommsCliError("coordinator-relay is unavailable inside a read-only write boundary")
    verb = args.relay_verb
    task, nonce = args.task, args.nonce
    if verb == "turn-dispatch":
        body = _body_argument(args.prompt)
        fields: dict[str, Any] = {
            "idempotency_key": args.idempotency_key,
            "agent": args.agent,
            "model": args.model,
            "mode": args.mode,
        }
        for key in (
            "task_id", "effort", "job_kind", "repo", "base", "branch", "pinned_head", "expected_head", "pr",
            "hard_timeout", "silence_timeout", "initial_response_timeout",
            "claude_account", "codex_account", "agy_account", "account_reason", "pace_override", "provider", "data_class",
            "max_budget_usd", "max_tokens", "research_role", "research_task_family", "research_track",
            "language_lane", "review_profile", "risk", "review_author_model", "review_mode",
            "task_card", "advisory_task", "advisory_role", "advisory_binding",
            "trial_role", "trial_qualified_task", "advisor", "contributor_mode", "server", "rules",
            "app_shows",
        ):
            if (value := getattr(args, key, None)) is not None:
                fields[key] = value
        for key in (
            "owned_path", "research_owned_path", "sparse_include", "subject_seat",
            "subject_family", "allow_open_dependency", "input_from_task", "read_path",
        ):
            if value := getattr(args, key, None):
                fields[key] = list(value)
        for key in ("full_checkout", "refuse_on_overlap", "require_review_verdict", "dry_run"):
            if getattr(args, key, False):
                fields[key] = True
        return peer_relay.coordinator_forward("turn-dispatch", fields, body, task=task, nonce=nonce)
    if verb == "turn-wait":
        fields = {"child_task": args.child_task, "timeout": args.timeout}
        if args.run_nonce is not None:
            fields["child_nonce"] = args.run_nonce
        if args.reply:
            fields["reply"] = True
        return peer_relay.coordinator_forward("turn-wait", fields, task=task, nonce=nonce)
    if verb in {"turn-status", "turn-cancel"}:
        fields = {"child_task": args.child_task}
        if args.run_nonce is not None:
            fields["child_nonce"] = args.run_nonce
        return peer_relay.coordinator_forward(verb, fields, task=task, nonce=nonce)
    if verb == "stage-result":
        fields = {
            "child_task": args.child_task,
            "child_nonce": args.run_nonce,
            "target_task": args.target_task_id,
        }
        return peer_relay.coordinator_forward("stage-result", fields, task=task, nonce=nonce)
    if verb == "turn-context":
        fields = {}
        if args.unknown:
            fields["unknown"] = True
        else:
            fields["context_tokens"] = args.tokens
        if args.reason is not None:
            fields["reason"] = args.reason
        if args.observed_at is not None:
            fields["observed_at"] = args.observed_at
        if args.window_tokens is not None:
            fields["window_tokens"] = args.window_tokens
        return peer_relay.coordinator_forward("turn-context", fields, task=task, nonce=nonce)
    if verb == "handoff-receipt":
        fields = {
            "stream": args.stream,
            "handoff_ref": args.handoff_ref,
            "outcome": args.outcome,
        }
        return peer_relay.coordinator_forward("handoff-receipt", fields, task=task, nonce=nonce)
    if verb == "driver-state":
        if args.driver_state_verb == "show":
            return peer_relay.coordinator_forward(
                "driver-state-show", {"item_id": args.item_id}, task=task, nonce=nonce,
            )
        if args.driver_state_verb == "render":
            fields = {}
            if args.lane is not None:
                fields["lane"] = args.lane
            if args.all:
                fields["all"] = True
            if args.verbose:
                fields["verbose"] = True
            return peer_relay.coordinator_forward("driver-state-render", fields, task=task, nonce=nonce)
        if args.driver_state_verb == "handoff-note":
            body = _body_argument(args.statement)
            fields = {}
            if args.lane is not None:
                fields["lane"] = args.lane
            if args.done_when is not None:
                fields["done_when"] = args.done_when
            if args.alias is not None:
                fields["alias"] = args.alias
            if args.source is not None:
                fields["source"] = args.source
            return peer_relay.coordinator_forward("driver-state-handoff", fields, body, task=task, nonce=nonce)
        body = _body_argument(args.text)
        return peer_relay.coordinator_forward(
            "driver-state-note", {"item_id": args.item_id}, body, task=task, nonce=nonce,
        )
    if verb == "seat-receive":
        fields = {}
        if args.recipient is not None:
            fields["recipient"] = args.recipient
        return peer_relay.coordinator_forward("seat-receive", fields, task=task, nonce=nonce)
    if verb == "seat-ack":
        fields = {"delivery_id": args.delivery_id, "fence_token": args.fence_token}
        if args.recipient is not None:
            fields["recipient"] = args.recipient
        return peer_relay.coordinator_forward("seat-ack", fields, task=task, nonce=nonce)
    raise FleetCommsCliError(f"unsupported coordinator-relay verb: {verb}")


def _add_coordinator_relay_parser(sub: Any) -> None:
    relay = sub.add_parser(
        "coordinator-relay",
        help="Bounded coordinator actions forwarded from a placed peer to main over SSH (#2960)",
        description=(
            "Forward bounded coordinator verbs from a placed coordinator turn to main's peer relay.\n"
            "Main binds every request to the active placed coordinator task, run nonce, and peer server."
        ),
        epilog=(
            "Examples:\n"
            f"  <project python> -I -m {_PACKAGE} coordinator-relay turn-status child-1 --run-nonce <nonce>\n"
            f"  <project python> -I -m {_PACKAGE} coordinator-relay turn-wait child-1 --timeout 15\n"
            f"  <project python> -I -m {_PACKAGE} coordinator-relay turn-context --tokens 120000\n"
            "Outputs: JSON from main's relay on stdout.\n"
            "Exit codes: 0 success, 1 terminal child failure, 2 usage error, 3 refused/unreachable, 124 wait timeout.\n"
            f"Related: {_PACKAGE}.peer_relay; deliveries receive."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    relay.add_argument("--task", default=None, help="Coordinator task ID (default: LEARN_UKRAINIAN_DISPATCH_TASK_ID)")
    relay.add_argument("--nonce", default=None, help="Coordinator run nonce (default: LU_INBOX_WORKER or relay scope)")
    ops = relay.add_subparsers(dest="relay_verb", required=True)

    td = ops.add_parser(
        "turn-dispatch",
        help="Idempotently dispatch a child worker on main under main's strict allowlist",
    )
    td.add_argument("--idempotency-key", required=True, help="Caller-supplied idempotency key for safe SSH retries")
    td.add_argument("--agent", required=True, help="Worker agent, e.g. claude or agy")
    td.add_argument("--model", required=True, help="Exact provider model ID")
    td.add_argument("--mode", required=True, choices=("read-only", "workspace-write"), help="Child worker mode")
    td.add_argument("--prompt", default="-", help="Prompt text or '-' to read stdin (default: '-')")
    td.add_argument("--task-id", default=None, help="Optional child task ID")
    for flag in (
        "effort", "job-kind", "repo", "base", "branch", "pinned-head", "expected-head",
        "claude-account", "codex-account", "agy-account", "account-reason", "pace-override", "provider",
        "research-role", "research-task-family", "research-track", "language-lane",
        "review-author-model", "review-mode", "task-card",
        "advisory-task", "advisory-role", "advisory-binding", "trial-role", "trial-qualified-task",
        "server",
    ):
        td.add_argument(f"--{flag}", default=None)
    td.add_argument("--pr", type=int, default=None)
    td.add_argument("--hard-timeout", type=_wait_timeout, default=None)
    td.add_argument("--silence-timeout", type=int, default=None)
    td.add_argument("--initial-response-timeout", type=int, default=None)
    td.add_argument("--max-budget-usd", type=_wait_timeout, default=None)
    td.add_argument("--max-tokens", type=int, default=None)
    td.add_argument("--data-class", choices=("public-code", "public-docs", "private-code", "private-docs"), default=None)
    td.add_argument("--review-profile", choices=("code", "infra", "ukrainian"), default=None)
    td.add_argument("--risk", choices=("low", "medium", "high", "critical"), default=None)
    td.add_argument("--advisor", choices=("opus",), default=None)
    td.add_argument("--contributor-mode", choices=("on", "off"), default=None)
    td.add_argument("--rules", choices=("short",), default=None)
    td.add_argument("--app-shows", choices=("state",), default=None,
                    help="Let the owner's app show only the state of this run (default: main decides)")
    for flag in (
        "owned-path", "research-owned-path", "sparse-include", "subject-seat",
        "subject-family", "allow-open-dependency", "input-from-task", "read-path",
    ):
        td.add_argument(f"--{flag}", action="append", default=[])
    for flag in ("full-checkout", "refuse-on-overlap", "require-review-verdict", "dry-run"):
        td.add_argument(f"--{flag}", action="store_true")
    td.set_defaults(func=cmd_coordinator_relay)

    tw = ops.add_parser("turn-wait", help="Poll one own child for at most 15 seconds per call")
    tw.add_argument("child_task", help="Own child task ID")
    tw.add_argument("--run-nonce", default=None, help="Expected child run nonce")
    tw.add_argument(
        "--timeout", type=_bounded_turn_wait_timeout, default=0.0,
        help="Bounded wait in seconds (0..15, default: 0)",
    )
    tw.add_argument("--reply", action="store_true", help="Include sealed review reply (requires --run-nonce)")
    tw.set_defaults(func=cmd_coordinator_relay)

    for name, summary in (
        ("turn-status", "Read status summary of one own child task"),
        ("turn-cancel", "Cancel one own running child task"),
    ):
        sub_op = ops.add_parser(name, help=summary)
        sub_op.add_argument("child_task", help="Own child task ID")
        sub_op.add_argument("--run-nonce", default=None, help="Expected child run nonce")
        sub_op.set_defaults(func=cmd_coordinator_relay)

    sr = ops.add_parser("stage-result", help="Stage one own finished child's sealed result into another own child")
    sr.add_argument("child_task", help="Finished own child source task ID")
    sr.add_argument("--run-nonce", required=True, help="Exact run nonce of the finished child")
    sr.add_argument("--to", dest="target_task_id", required=True, help="Running own child target task ID")
    sr.set_defaults(func=cmd_coordinator_relay)

    tc = ops.add_parser("turn-context", help="Report measured context tokens (or explicit unknown) for main handoff evaluation")
    tc_group = tc.add_mutually_exclusive_group(required=True)
    tc_group.add_argument("--tokens", type=int, default=None, help="Measured current context tokens (positive integer)")
    tc_group.add_argument("--unknown", action="store_true", help="Report explicitly unknown context telemetry")
    tc.add_argument("--reason", default=None, help="Typed snake_case reason when --unknown is set")
    tc.add_argument("--observed-at", type=_wait_timeout, default=None, help="UTC epoch seconds of the measurement")
    tc.add_argument("--window-tokens", type=int, default=None, help="Session context window tokens if reported")
    tc.set_defaults(func=cmd_coordinator_relay)

    hr = ops.add_parser("handoff-receipt", help="Record this coordinator turn's verified handoff receipt on main")
    hr.add_argument("--stream", required=True, help="Canonical stream ID, e.g. epic:1122")
    hr.add_argument("--handoff-ref", required=True, help="Verified driver-state handoff_note ID")
    hr.add_argument("--outcome", choices=("done", "blocked", "handoff"), default="done")
    hr.set_defaults(func=cmd_coordinator_relay)

    ds = ops.add_parser("driver-state", help="Bounded driver-state render/show/note/handoff-note forwarded to main's CLI")
    ds_ops = ds.add_subparsers(dest="driver_state_verb", required=True)
    ds_render = ds_ops.add_parser("render", help="Render this coordinator's own lane startup context")
    ds_render.add_argument("--lane", default=None, help="Expected lane (must match this turn's stream lane)")
    ds_render_view = ds_render.add_mutually_exclusive_group()
    ds_render_view.add_argument("--all", action="store_true", help="Use the full open-item view")
    ds_render_view.add_argument("--verbose", action="store_true", help="Use the detailed startup view")
    ds_render.set_defaults(func=cmd_coordinator_relay)
    ds_show = ds_ops.add_parser("show", help="Show one driver-state item by ID or alias")
    ds_show.add_argument("item_id", help="Item ID or alias, e.g. C-0001")
    ds_show.set_defaults(func=cmd_coordinator_relay)
    ds_note = ds_ops.add_parser("note", help="Append a history note to one driver-state item")
    ds_note.add_argument("item_id", help="Item ID or alias, e.g. C-0001")
    ds_note.add_argument("text", help="Note text or '-' to read stdin")
    ds_note.set_defaults(func=cmd_coordinator_relay)
    ds_handoff = ds_ops.add_parser("handoff-note", help="Create a handoff_note item on this coordinator's own lane")
    ds_handoff.add_argument("--lane", default=None, help="Expected lane (must match this turn's stream lane)")
    ds_handoff.add_argument("--done-when", default=None, help="Acceptance condition for the handoff note")
    ds_handoff.add_argument("--alias", default=None, help="Optional unique alias for the handoff note")
    ds_handoff.add_argument("--source", default=None, help="Optional source reference, e.g. epic:4431")
    ds_handoff.add_argument("statement", help="Handoff body text or '-' to read stdin")
    ds_handoff.set_defaults(func=cmd_coordinator_relay)

    srec = ops.add_parser("seat-receive", help="Receive the next delivery from this coordinator's own seat inbox")
    srec.add_argument("--recipient", default=None, help="Optional expected seat slot (must match main's resolved slot)")
    srec.set_defaults(func=cmd_coordinator_relay)

    sack = ops.add_parser("seat-ack", help="Acknowledge one delivery from this coordinator's own seat inbox")
    sack.add_argument("delivery_id", help="Delivery ID returned by seat-receive")
    sack.add_argument("--fence-token", type=int, required=True, help="Positive fence token from seat-receive")
    sack.add_argument("--recipient", default=None, help="Optional expected seat slot (must match main's resolved slot)")
    sack.set_defaults(func=cmd_coordinator_relay)


def cmd_coordinator_watch(args: argparse.Namespace) -> int:
    """Run one deterministic coordinator reporting, routine-mail, and PR/CI watch cycle."""
    from lu_machinery.fleet_comms.coordinator_watch import run_coordinator_watch_cycle

    if os.environ.get("LU_WRITE_BOUNDARY_BROKER"):
        raise FleetCommsCliError("read-only workers may only receive and ack their own deliveries without --root")
    tasks_dir = Path(args.tasks_dir).expanduser() if args.tasks_dir else None
    session_streams_db = Path(args.session_streams_db).expanduser() if args.session_streams_db else None
    payload, ok = run_coordinator_watch_cycle(
        root=_authority_root(args),
        tasks_dir=tasks_dir,
        session_streams_db=session_streams_db,
        monitor_url=args.monitor_url,
        fallback_recipient=args.fallback_recipient,
        extra_mail_recipients=tuple(args.recipient or ()),
        apply=bool(args.apply),
        publish_reports=not bool(args.no_reports),
        emit_wakes=not bool(args.no_wakes),
        file_routine_mail=not bool(args.no_mail_filing),
        cadence_seconds=args.cadence_seconds,
        stale_after_seconds=args.stale_after_seconds,
        seat_worker_id=args.worker_id,
    )
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK if ok else EXIT_ERROR


def _settle_item(value: str) -> tuple[str, int]:
    delivery_id, _, fence = value.rpartition(":")
    if not delivery_id or not re.fullmatch(r"[1-9][0-9]{0,15}", fence):
        raise argparse.ArgumentTypeError("each item is DELIVERY_ID:FENCE_TOKEN, both from receive-all")
    return delivery_id, int(fence)


def _received_delivery(service: Any, lease: Any, worker_id: str, *, body: bool) -> dict[str, Any]:
    """The metadata of one claimed delivery and, with ``body``, its text, sender and kind."""
    delivery = lease.delivery
    payload = {**asdict(delivery), "body_artifact_id": lease.body_artifact_id, "content_sha256": lease.content_sha256}
    if delivery.recipient == "claude-cto":
        effect = service.cto_effect(delivery.delivery_id, worker_id=worker_id, fence_token=lease.fence_token)
        if effect is not None:
            payload["effect_sha256"] = effect
    if body:
        text = service.read_delivery_body(delivery.delivery_id, worker_id=worker_id, fence_token=lease.fence_token)
        message = service.get_message(delivery.message_id)
        payload.update(body=text, sender=message.sender, kind=message.kind)
    return payload


def _receive_all(service: Any, args: argparse.Namespace) -> int:
    """Claim and print the waiting deliveries; an unreadable one is named and takes no other's place."""
    from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
    from lu_machinery.fleet_comms.authority import AuthorityServiceError

    rows: dict[str, dict[str, Any]] = {}
    errors = 0
    remaining = args.limit
    while True:
        leases = service.claim_deliveries(
            args.recipient, args.worker_id, limit=remaining, exclude_ids=rows,
            lease_seconds=args.lease_seconds, max_attempts=args.max_attempts,
        )
        for lease in leases:
            delivery_id = lease.delivery.delivery_id
            try:
                rows[delivery_id] = _received_delivery(service, lease, args.worker_id, body=True)
                if remaining is not None:
                    remaining -= 1
            except (AuthorityServiceError, ArtifactStoreError, OSError) as exc:
                # No fence token: a message nobody could read must not reach a settle list.
                errors += 1
                reason = str(exc) if isinstance(exc, AuthorityServiceError) else "delivery_body_unavailable"
                rows[delivery_id] = {"delivery_id": delivery_id, "error": reason}
        if remaining is None or not remaining or not leases:
            break
    sys.stdout.write(_json_dump({
        "deliveries": list(rows.values()), "count": len(rows), "errors": errors, "content_included": bool(rows),
    }))
    return EXIT_ERROR if errors else EXIT_OK


def _settle(service: Any, args: argparse.Namespace) -> int:
    """Acknowledge each listed delivery under its own fence; a refused one stops no other."""
    from lu_machinery.fleet_comms.authority import AuthorityServiceError

    rows: list[dict[str, Any]] = []
    errors = 0
    for delivery_id, fence in args.items:
        lease = {"worker_id": args.worker_id, "fence_token": fence}
        row: dict[str, Any] = {"delivery_id": delivery_id}
        try:
            delivery = service.get_delivery(delivery_id)
            if args.sha256 is not None and delivery.state == "running":
                # An outcome an earlier session recorded stands; this call never replaces it.
                row["effect_sha256"] = (service.cto_effect(delivery_id, **lease)
                                        or service.cto_effect(delivery_id, **lease, digest=args.sha256))
            row["state"] = service.acknowledge_delivery(delivery_id, **lease).state
        except AuthorityServiceError as exc:
            errors += 1
            row["error"] = str(exc)
        rows.append(row)
    sys.stdout.write(_json_dump({
        "settled": rows, "count": len(rows) - errors, "errors": errors, "content_included": False,
    }))
    return EXIT_ERROR if errors else EXIT_OK


def cmd_deliveries(args: argparse.Namespace) -> int:
    """Expose fenced delivery operations; read and receive return bodies to the lease holder."""
    from lu_machinery.control_plane.storage import ControlPlaneError
    from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    broker = os.environ.get("LU_WRITE_BOUNDARY_BROKER")
    if broker and (args.root is not None or args.deliveries_command not in {"receive", "ack"}):
        raise FleetCommsCliError("read-only workers may only receive and ack their own deliveries without --root")
    if args.deliveries_command in {"receive-all", "settle"} and _peer_relay(args) is not None:
        raise FleetCommsCliError("receive-all and settle run on the main server; here use receive and ack")
    if args.deliveries_command == "wait":
        payload = _wait_for_delivery(args.recipient, _authority_root(args), args.timeout)
        sys.stdout.write(_json_dump(payload))
        return EXIT_OK if payload["probe"] == "ok" else EXIT_ERROR
    if args.deliveries_command == "pending":
        from lu_machinery.fleet_comms.authority import pending_delivery_snapshot

        payload = pending_delivery_snapshot(args.recipient, root=_authority_root(args), limit=args.limit)
        sys.stdout.write(_json_dump(payload))
        return EXIT_OK if payload["probe"] == "ok" else EXIT_ERROR
    if args.deliveries_command in {"receive", "ack"} and ((alias := _peer_relay(args)) is not None or broker):
        coord_task = os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "").strip()
        coord_nonce = (
            peer_relay.extract_coordinator_worker_nonce(coord_task, args.worker_id)
            if alias is not None and not broker and coord_task
            else None
        )
        env_coord_nonce = (
            peer_relay.extract_coordinator_worker_nonce(coord_task, os.environ.get("LU_INBOX_WORKER", "").strip())
            if alias is not None and not broker and coord_task
            else None
        )
        if args.deliveries_command == "receive":
            if alias is not None and coord_nonce is not None and args.recipient != args.worker_id:
                if (args.lease_seconds, args.max_attempts) != (300, 3):
                    raise FleetCommsCliError("a relayed coordinator receives with the default lease and attempts")
                request = {"verb": "seat-receive", "task": coord_task, "nonce": coord_nonce,
                           "recipient": args.recipient}
                return peer_relay.forward(alias, request)
            if args.recipient != args.worker_id or (args.lease_seconds, args.max_attempts) != (300, 3):
                raise FleetCommsCliError("a relayed worker receives as its task id (--recipient and --worker-id "
                                         "match), with the default lease and attempts")
            request = {"verb": "receive", "task": args.recipient}
            if env_coord_nonce is not None and args.recipient == coord_task:
                request["nonce"] = env_coord_nonce
        else:
            if args.acknowledgment_artifact_id is not None:
                raise FleetCommsCliError("a relayed ack takes no --acknowledgment-artifact-id")
            if alias is not None and coord_nonce is not None:
                request = {"verb": "seat-ack", "task": coord_task, "nonce": coord_nonce,
                           "delivery_id": args.delivery_id, "fence_token": args.fence_token}
                return peer_relay.forward(alias, request)
            request = {"verb": "ack", "task": args.worker_id, "delivery_id": args.delivery_id,
                       "fence_token": args.fence_token}
            if env_coord_nonce is not None and args.worker_id == coord_task:
                request["nonce"] = env_coord_nonce
        if alias is not None and not broker:
            return peer_relay.forward(alias, request)
        return _through_broker("fleet-deliveries", request)
    if args.deliveries_command in {"claim", "receive", "receive-all"}:
        _refuse_kimi_recipients((args.recipient,))
        refused = _refuse_unreadable_recipient(args)
        if refused is not None:
            return refused
    try:
        with AuthorityService(root=_authority_root(args)) as service:
            if args.deliveries_command in {"claim", "receive"}:
                lease = service.claim_next_delivery(
                    args.recipient, args.worker_id,
                    lease_seconds=args.lease_seconds, max_attempts=args.max_attempts,
                    resume_owned=args.deliveries_command == "receive",
                )
                if lease is None:
                    sys.stdout.write(_json_dump({"delivery": None, "content_included": False}))
                    return EXIT_OK
                with_body = args.deliveries_command == "receive"
                payload = _received_delivery(service, lease, args.worker_id, body=with_body)
                if with_body:
                    sys.stdout.write(_json_dump({
                        "delivery": payload, "waiting": lease.waiting, "content_included": True,
                    }))
                    return EXIT_OK
            elif args.deliveries_command == "receive-all":
                return _receive_all(service, args)
            elif args.deliveries_command == "settle":
                return _settle(service, args)
            elif args.deliveries_command == "effect":
                payload = {"delivery_id": args.delivery_id, "effect_sha256": service.cto_effect(
                    args.delivery_id, worker_id=args.worker_id, fence_token=args.fence_token, digest=args.sha256,
                )}
            elif args.deliveries_command == "consume":
                payload = service.record_supervisory_consumption(
                    args.delivery_id, worker_id=args.worker_id,
                    fence_token=args.fence_token, driver_generation=args.driver_generation,
                )
            elif args.deliveries_command == "read":
                body = service.read_delivery_body(
                    args.delivery_id, worker_id=args.worker_id, fence_token=args.fence_token,
                )
                delivery = service.get_delivery(args.delivery_id)
                effect = service.cto_effect(delivery.delivery_id, worker_id=args.worker_id,
                                            fence_token=args.fence_token) if delivery.recipient == "claude-cto" else None
                sys.stdout.write(_json_dump({
                    "delivery_id": delivery.delivery_id,
                    "message_id": delivery.message_id,
                    "body": body,
                    **({"effect_sha256": effect} if effect is not None else {}),
                    "content_included": True,
                }))
                return EXIT_OK
            elif args.deliveries_command == "ack":
                payload = asdict(service.acknowledge_delivery(
                    args.delivery_id, worker_id=args.worker_id,
                    fence_token=args.fence_token,
                    acknowledgment_artifact_id=args.acknowledgment_artifact_id,
                ))
            elif args.deliveries_command == "expire-stale":
                matched = service.count_undelivered(older_than_days=args.older_than_days)
                unreadable = service.count_unreadable()
                expired = 0
                unreadable_expired = None
                if args.apply:
                    # Unread mail for nobody first, by cause; then the age cutoff on what is left (#594).
                    unreadable_expired = service.expire_unreadable()
                    expired = service.expire_undelivered(older_than_days=args.older_than_days)
                payload = {
                    "matched": matched,
                    "expired": expired,
                    "applied": bool(args.apply),
                    "older_than_days": args.older_than_days,
                    "unreadable": unreadable,
                    "unreadable_expired": unreadable_expired,
                }
            else:
                payload = asdict(service.get_delivery(args.delivery_id))
    except AuthorityServiceError as exc:
        sys.stdout.write(_json_dump({"error": str(exc), "content_included": False}))
        return EXIT_NOT_FOUND if str(exc) == "delivery_not_found" else EXIT_ERROR
    except (OSError, sqlite3.Error, PlaneRootAnchorError, ControlPlaneError, ArtifactStoreError):
        # Storage exceptions may contain private paths or SQL; never echo them.
        sys.stdout.write(_json_dump({"error": "delivery_store_unavailable", "content_included": False}))
        return EXIT_ERROR
    payload["content_included"] = False
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def _add_deliveries_parser(sub: Any) -> None:
    description = (
        "Wait for, claim, receive, inspect, read, consume, and acknowledge durable authority deliveries.\n"
        "Use for seat delivery processing; legacy inbox/wake receipts are not authority proof."
    )
    epilog = (
        "Examples:\n"
        f"  <project python> -I -m {_PACKAGE} deliveries claim --recipient claude-cto --worker-id seat-1\n"
        f"  <project python> -I -m {_PACKAGE} deliveries receive --recipient <task-id> --worker-id <task-id>\n"
        f"  <project python> -I -m {_PACKAGE} deliveries receive-all --recipient claude-cto --worker-id seat-1 --lease-seconds 900\n"
        f"  <project python> -I -m {_PACKAGE} deliveries settle DELIVERY:1 DELIVERY:2 --worker-id seat-1 --sha256 DIGEST\n"
        f"  <project python> -I -m {_PACKAGE} deliveries consume DELIVERY --worker-id seat-1 --fence-token 1 --driver-generation gen-1\n"
        f"  <project python> -I -m {_PACKAGE} deliveries ack DELIVERY --worker-id seat-1 --fence-token 1\n"
        f"  <project python> -I -m {_PACKAGE} deliveries read DELIVERY --worker-id seat-1 --fence-token 1\n"
        "Outputs: JSON on stdout; message bodies only from read, receive and receive-all.\n"
        "  Receive returns waiting (remaining letters). Stops come first, then questions.\n"
        "  Read and ack a stop under the same fence before starting children, recording review or landing.\n"
        "  Receive-all claims and reads all waiting mail:\n"
        "  {deliveries: [...], count, errors}. Each keeps its own lease and fence. An entry with error could\n"
        "  not be read and has no fence. Mail you do not settle comes back when its lease ends.\n"
        "  Settle acknowledges each DELIVERY:FENCE by itself and answers {settled: [...], count, errors}.\n"
        "  Name only mail whose body you read and applied. For CTO mail, --sha256 first records the\n"
        "  digest of the one record that holds these outcomes; an outcome recorded earlier stays.\n"
        "  Receive claims and reads in one call: {delivery: {delivery_id, fence_token, sender, body, ...},\n"
        "  content_included: true}.\n"
        "  It reuses your current lease after lost output. Apply the body, then ack delivery.delivery_id\n"
        "  with delivery.fence_token. It never extends a replayed lease or acknowledges automatically.\n"
        "  Nothing to collect is a normal answer: claim and receive exit 0 with\n"
        "  {delivery: null, content_included: false}. Claim success is flat metadata with delivery_id\n"
        "  and no delivery key. Exit 0 alone does not mean a delivery was leased: read the JSON\n"
        "  (claim: delivery_id is present; receive: delivery is not null).\n"
        "  Read prints the body of a delivery you hold a current lease on; it refuses a stale lease.\n"
        "  Claim leases one delivery and reclaims expired leases (defaults: 300 seconds, 3 attempts).\n"
        "  For ordinary CTO mail, reconcile effect_sha256 on receive before repeating work. Record the\n"
        "  verified outcome with effect DELIVERY --worker-id ID --fence-token N --sha256 DIGEST before ack.\n"
        "  Consume records supervisory intent before any side effect. On replay/reconciliation,\n"
        "  inspect the external outcome before repeating an action. Ack records its verified outcome;\n"
        "  supervisory requests require consumption for the current fence. Status reads metadata.\n"
        "  Unreadable or dead-lettered coordinator replies emit a typed delivery-error to both parties.\n"
        "  expire-stale counts queued or running deliveries older than 7 days, and (as unreadable)\n"
        "  open deliveries and channel subscriptions whose recipient no drain reads: neither a\n"
        "  registered slot nor a live task id (retired seats included), or a task that has settled.\n"
        "  Without --apply it writes nothing. With --apply it first expires the unreadable rows, as\n"
        "  recipient_not_registered or recipient_settled dead letters, and ends those subscriptions,\n"
        "  then expires the old rows left as expired_by_cleanup, which recent-failure windows do not\n"
        "  count. Rows stay, and an unread body stays ineligible for retention deletion. Each batch\n"
        "  sends one summary notification. Claims also expire deliveries to a settled task.\n"
        "  Pending and wait are read-only. Other commands can initialize or migrate the store.\n"
        "  Inside a write boundary only receive and ack run, through the launcher's broker, for the\n"
        "  task's own deliveries (recipient and worker id are the task id).\n"
        "Exit codes: 0 = success, including an empty claim or receive,\n"
        "  1 = status, read, ack or consume named a delivery that does not exist,\n"
        "  2 = usage error, 3 = operation refused or storage error. Claim and receive refuse with 3\n"
        "  any recipient deliveries pending classifies as not drained (recipient_not_registered or\n"
        "  recipient_settled) without opening the store or claiming, reclaiming or expiring rows.\n"
        f"Related: {_PACKAGE}.authority.AuthorityService; channel publish; plane-status."
    )
    deliveries = sub.add_parser(
        "deliveries", help="Process fenced authority deliveries (read/receive include bodies)",
        description=description, epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    operations = deliveries.add_subparsers(dest="deliveries_command", required=True)
    pending = operations.add_parser(
        "pending", help="Read body-free pending counts and IDs without writes or claims",
        description="Read the Fleet inbox without opening the retired broker or initializing storage.",
        epilog="Outputs: JSON count, ids and probe, and notice_digests when a digest waits; unknown storage exits 3. "
        "Related: deliveries receive.",
    )
    pending.add_argument("--root", default=None, help="Authority storage directory")
    pending.add_argument("--recipient", required=True, help="Exact recipient identity")
    pending.add_argument("--limit", type=int, default=5, help="Maximum IDs to return (1-500, default: 5)")
    pending.set_defaults(func=cmd_deliveries)
    wait = operations.add_parser(
        "wait", help="Wait for pending mail or a timeout without claiming deliveries",
        description=(
            "Check the durable inbox immediately, then once per second until mail is pending or time runs out.\n"
            "Use after draining or on restart. Use receive to read a body."
        ),
        epilog=(
            "Examples:\n"
            f"  <project python> -I -m {_PACKAGE} deliveries wait --recipient claude-cto --timeout 60\n"
            "Outputs: read-only JSON with result, pending count and up to five message IDs.\n"
            "Exit codes: 0 pending or timeout, 2 usage error, 3 unknown with reason or operation refused.\n"
            "Related: deliveries pending, deliveries receive."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    wait.add_argument("--root", help="Absolute authority directory (default: configured Fleet store)")
    wait.add_argument("--recipient", required=True, help="Exact recipient identity, e.g. claude-cto")
    wait.add_argument("--timeout", type=_wait_timeout, required=True, help="Seconds to wait, e.g. 60 (0 probes once)")
    wait.set_defaults(func=cmd_deliveries)
    for name, summary in (
        ("claim", "Lease the next eligible delivery for a recipient"),
        ("receive", "Claim and read a reply, recovering your existing lease if present"),
        ("receive-all", "Claim and read all waiting mail of a recipient, stops then questions first"),
        ("settle", "Acknowledge a list of deliveries, each under its own fence"),
        ("status", "Read one delivery's current metadata"),
        ("read", "Read the body of a delivery you hold a lease on"),
        ("effect", "Bind an ordinary CTO outcome digest to its delivery before acknowledgment"),
        ("consume", "Record supervisory consumption before acting"),
        ("ack", "Acknowledge a delivery after verifying its outcome"),
    ):
        operation = operations.add_parser(
            name, help=summary, description=f"{summary}.\n{description}", epilog=epilog,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        if name == "effect":
            # Like the other CTO operations, bind only to the configured Fleet store.
            operation.set_defaults(root=None)
        else:
            operation.add_argument(
                "--root", default=None,
                help="Authority storage directory (default: FLEET_COMMS_ROOT or shared plane root; e.g. /tmp/test-plane)",
            )
        if name in {"claim", "receive", "receive-all"}:
            operation.add_argument(
                "--recipient", required=True,
                help="Exact recipient: a registered slot (e.g. claude-cto) or a live task id",
            )
            operation.add_argument("--lease-seconds", type=int, default=300, help="Positive lease duration in seconds (default: 300)")
            operation.add_argument("--max-attempts", type=int, default=3, help="Positive delivery attempt limit (default: 3)")
            if name == "receive-all":
                operation.add_argument("--limit", type=int, default=None,
                                       help="Maximum readable deliveries. Errors are reported separately (default: all)")
        elif name == "settle":
            operation.add_argument("items", nargs="+", type=_settle_item, metavar="DELIVERY:FENCE",
                                   help="delivery_id and fence_token of one received delivery, joined by a colon")
            operation.add_argument("--sha256", default=None,
                                   help="For CTO mail: SHA-256 of the record that holds these outcomes (default: none)")
        else:
            operation.add_argument("delivery_id", help="Exact delivery_id returned by claim")
        if name != "status":
            operation.add_argument("--worker-id", required=True, help="Lease owner identity; reuse the claim value, e.g. seat-1")
        if name in {"read", "consume", "ack", "effect"}:
            operation.add_argument("--fence-token", type=int, required=True, help="Positive fence_token returned by the current claim, e.g. 1")
        if name == "effect":
            operation.add_argument("--sha256", required=True, help="SHA-256 of the verified durable outcome.")
        if name == "consume":
            operation.add_argument("--driver-generation", required=True, help="Driver generation consuming the request, e.g. gen-1")
        if name == "ack":
            operation.add_argument(
                "--acknowledgment-artifact-id", default=None,
                help="Existing sealed outcome artifact ID (default: no artifact); reuse on idempotent ack",
            )
        operation.set_defaults(func=cmd_deliveries)
    expire = operations.add_parser(
        "expire-stale",
        help="Count old or unreadable undelivered deliveries; expire them only with --apply",
        description="Count undelivered deliveries older than 7 days or addressed to no reader.\n" + description,
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    expire.add_argument("--root", default=None, help="Authority storage directory")
    expire.add_argument("--older-than-days", type=int, default=7, help="Age cutoff in days (default: 7)")
    expire.add_argument(
        "--apply", action="store_true",
        help="Expire matched rows as cause-named dead letters and end unreadable subscriptions (default: count only)",
    )
    expire.set_defaults(func=cmd_deliveries)


def _peer_relay(args: argparse.Namespace) -> str | None:
    """The ssh host alias of main's Fleet relay on a peer (``LU_FLEET_COMMS_RELAY``), unless ``--root`` names a store."""
    alias = os.environ.get(peer_relay.RELAY_ENV, "").strip()
    return alias if alias and args.root is None else None


def _body_argument(value: str) -> str:
    """Resolve a message body argument ("-" reads stdin); an empty or whitespace-only body is refused."""
    body = sys.stdin.read() if value == "-" else value
    if not body.strip():
        raise FleetCommsCliError("message_body_empty: put the content in the message body")
    return body


def _json_object(value: str | None) -> dict[str, Any]:
    if value is None:
        return {}
    try:
        parsed = json_depth.loads(value, max_depth=512)
    except json.JSONDecodeError as exc:
        raise FleetCommsCliError("metadata_json_invalid") from exc
    if not isinstance(parsed, dict):
        raise FleetCommsCliError("metadata_json_must_be_object")
    return parsed


def cmd_channel_create(args: argparse.Namespace) -> int:
    """Create or exactly replay one authority-owned asynchronous channel."""
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    _refuse_kimi_recipients(args.subscriber)
    try:
        with AuthorityService(root=_authority_root(args)) as service:
            channel = service.create_channel(
                args.name,
                subscribers=args.subscriber,
                metadata=_json_object(args.metadata_json),
            )
    except AuthorityServiceError as exc:
        raise FleetCommsCliError(str(exc)) from exc
    sys.stdout.write(_json_dump(asdict(channel)))
    return EXIT_OK


def cmd_channel_subscribe(args: argparse.Namespace) -> int:
    """Add durable future fan-out recipients to an authority channel."""
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    _refuse_kimi_recipients(args.recipient)
    try:
        with AuthorityService(root=_authority_root(args)) as service:
            channel = service.subscribe(
                args.name,
                args.recipient,
                metadata=_json_object(args.metadata_json),
            )
    except AuthorityServiceError as exc:
        raise FleetCommsCliError(str(exc)) from exc
    sys.stdout.write(_json_dump(asdict(channel)))
    return EXIT_OK


def cmd_channel_unsubscribe(args: argparse.Namespace) -> int:
    """Remove existing future fan-out recipients, including retired identities."""
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    try:
        with AuthorityService(root=_authority_root(args)) as service:
            channel = service.unsubscribe(args.name, args.recipient, idempotency_key=args.idempotency_key)
    except AuthorityServiceError as exc:
        raise FleetCommsCliError(str(exc)) from exc
    sys.stdout.write(_json_dump(asdict(channel)))
    return EXIT_OK


def cmd_channel_context(args: argparse.Namespace) -> int:
    """Seal a context revision and atomically make it current for the channel."""
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    body = _body_argument(args.body)
    try:
        with AuthorityService(root=_authority_root(args)) as service:
            revision = service.set_channel_context(
                args.name,
                body,
                producer=args.producer,
            )
    except AuthorityServiceError as exc:
        raise FleetCommsCliError(str(exc)) from exc
    sys.stdout.write(_json_dump(asdict(revision)))
    return EXIT_OK


def _message_page(args: argparse.Namespace) -> str | None:
    """The page a message belongs to: ``--page``, else the sending task's own (its environment, then its record)."""
    from lu_machinery.dispatcher import store
    from lu_machinery.telemetry.emit import page_reference

    if args.page is not None:
        if (page := page_reference(args.page)) is None:
            raise FleetCommsCliError("page_invalid: use <kind>/<slug>, e.g. bio/oleksa-dovbush")
        return page
    return page_reference(os.environ.get(store.PAGE_ENV)) or store.task_page(args.sender)


def cmd_channel_publish(args: argparse.Namespace) -> int:
    """Append one immutable message and atomically create its fan-out deliveries."""
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    _refuse_kimi_recipients(args.recipient)
    body = _body_argument(args.body)
    if os.environ.get("LU_WRITE_BOUNDARY_BROKER"):
        if (args.kind not in {"message", "question"} or len(args.recipient) != 1
                or any(value is not None for value in (
                    args.conversation_id, args.in_reply_to, args.correlation_id, args.deadline_at, args.root,
                    args.page,
                ))):
            raise FleetCommsCliError("a read-only worker may send its dispatcher one question and one final result")
        # Both spellings use the same one-question allowance and a plain message on the authority.
        if args.kind == "question" and not body.lstrip().startswith("question:"):
            body = f"question: {body}"
        return _through_broker("fleet-publish", {
            "channel": args.name, "body": body, "sender": args.sender, "recipient": args.recipient[0],
        })
    if (alias := _peer_relay(args)) is not None:
        if args.deadline_at is not None:
            raise FleetCommsCliError("a placed worker's relayed message takes no --deadline-at")
        if args.page is not None:
            raise FleetCommsCliError("a placed worker's message takes no --page: it gets the page of its task")
        request = {"verb": "publish", "task": args.sender, "channel": args.name, "recipients": args.recipient,
                   "idempotency_key": args.idempotency_key, "source": args.source, "kind": args.kind}
        if args.kind == "status":
            coord_nonce = peer_relay.extract_coordinator_worker_nonce(
                args.sender, os.environ.get("LU_INBOX_WORKER", "").strip(),
            )
            if coord_nonce is None:
                raise FleetCommsCliError("a relayed status publish requires the coordinator's bound LU_INBOX_WORKER")
            request["nonce"] = coord_nonce
        request.update({name: value for name in ("conversation_id", "in_reply_to", "correlation_id")
                        if (value := getattr(args, name)) is not None})
        return peer_relay.forward(alias, request, body)

    page = _message_page(args)
    try:
        with AuthorityService(root=_authority_root(args)) as service:
            message = service.publish_message(
                sender=args.sender,
                body=body,
                channel=args.name,
                recipients=args.recipient or None,
                kind=args.kind,
                conversation_id=args.conversation_id,
                in_reply_to=args.in_reply_to,
                correlation_id=args.correlation_id,
                provenance={"Source": args.source, "Agent": args.sender, "Via": "fleet-comms",
                            **({"Page": page} if page else {})},
                deadline_at=args.deadline_at,
                idempotency_key=args.idempotency_key,
            )
    except AuthorityServiceError as exc:
        raise FleetCommsCliError(str(exc)) from exc
    payload = asdict(message)
    payload["content_included"] = False
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def cmd_github_metrics(args: argparse.Namespace) -> int:
    """PR open→merge latency from GitHub (metadata only; Sol PR-M residual)."""
    # Loading it takes most of a second, which no other command needs to spend.
    from lu_machinery.fleet_comms.github_pr_metrics import collect_github_pr_metrics

    payload = collect_github_pr_metrics(
        repo=args.repo,
        search=args.search,
        limit=args.limit,
    )
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK if payload.get("ok", True) else EXIT_ERROR


def cmd_acp_discuss(args: argparse.Namespace) -> int:
    """Run the explicitly authorized bounded ACPX discussion (stdin-only prompt)."""
    from lu_machinery.agent_runtime.acpx_discuss import (
        AcpxDiscussionBusyError,
        AcpxDiscussionError,
        run_discussion,
    )
    from lu_machinery.agent_runtime.attribution import resolve_invocation_attribution

    prompt = sys.stdin.read()
    # Each leg refuses an unknown Source; a shell without agent identity is the operator, as in `ab discuss`.
    caller = resolve_invocation_attribution().initiator
    try:
        with _active_acpx_transport():
            payload = run_discussion(
                prompt=prompt,
                cwd=Path(args.cwd),
                task_id=args.task_id,
                correlation_id=args.correlation_id,
                idempotency_key=args.idempotency_key,
                rounds=args.rounds,
                initiator="operator" if caller == "unknown" else caller,
                **({"participants": tuple(args.with_agents.split(","))} if args.with_agents else {}),
                root=Path(args.root).expanduser() if args.root else None,
            )
    except AcpxDiscussionBusyError:
        sys.stdout.write(
            _json_dump(
                {
                    "classification": "busy",
                    "state": "BUSY",
                    "queued": False,
                    "retryable": False,
                },
                indent=None,
            )
        )
        return EXIT_ERROR
    except AcpxDiscussionError as exc:
        sys.stderr.write(str(exc) + "\n")
        return EXIT_ERROR
    sys.stdout.write(_json_dump(payload, indent=None if args.json else 2))
    return EXIT_OK if payload["state"] == "COMPLETE" else EXIT_ERROR


def cmd_acp_verify(args: argparse.Namespace) -> int:
    """Verify one body-free durable ACP conversation receipt."""
    from lu_machinery.agent_runtime.acpx_discuss import (
        AcpxDiscussionError,
        AcpxDiscussionNotFoundError,
        verify_discussion_receipt,
    )

    root = Path(args.root).expanduser() if args.root else default_plane_root()
    try:
        payload = verify_discussion_receipt(
            root=root,
            conversation_id=args.conversation_id,
            require_replay=args.require_replay,
        )
    except AcpxDiscussionNotFoundError as exc:
        sys.stderr.write(str(exc) + "\n")
        return EXIT_NOT_FOUND
    except AcpxDiscussionError as exc:
        sys.stderr.write(str(exc) + "\n")
        return EXIT_ERROR
    sys.stdout.write(_json_dump(payload, indent=None if args.json else 2))
    return EXIT_OK if payload["verified"] else EXIT_ERROR


def cmd_requests_requeue_stale(args: argparse.Namespace) -> int:
    """Reconcile crashed executors: requeue stale running requests (#7485)."""
    from lu_machinery.fleet_comms.request_executor import RequestExecutor

    root = Path(args.root).expanduser() if args.root else None
    with RequestExecutor(root=root) as executor:
        requeued = executor.requeue_stale_running(
            stale_after_seconds=args.stale_after_seconds
        )
    sys.stdout.write(
        _json_dump(
            {
                "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
                "requeued": requeued,
                "count": len(requeued),
                "stale_after_seconds": args.stale_after_seconds,
            }
        )
    )
    return EXIT_OK


def cmd_external_wake(args: argparse.Namespace) -> int:
    from lu_machinery.fleet_comms.external_wake import run

    try:
        run()
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        # Configuration, filesystem and gateway diagnostics can contain private data.
        raise FleetCommsCliError("external-wake unavailable: check settings, lock and authority store") from None
    return EXIT_OK


def cmd_retention(args: argparse.Namespace) -> int:
    """Blob retention (#12530, #12574): dry run unless ``--apply``."""
    from lu_machinery.fleet_comms.artifacts import (
        UNREFERENCED_DEFAULT_DAYS,
        UNREFERENCED_MIN_DAYS,
        ArtifactStore,
        ArtifactStoreError,
        CitationSources,
    )

    root = Path(args.root).expanduser() if args.root else None
    backup_dir = Path(args.backup_dir) if args.backup_dir else None
    if backup_dir is not None and not args.apply:
        raise FleetCommsCliError("retention refused: --backup-dir requires --apply")
    # Validate every argument before anything is opened, scanned or removed.
    if args.older_than_days < 1:
        raise FleetCommsCliError("retention refused: --older-than-days must be at least 1")
    if args.unreferenced_days is not None and args.unreferenced_days < UNREFERENCED_MIN_DAYS:
        raise FleetCommsCliError(
            f"retention refused: --unreferenced-days must be at least {UNREFERENCED_MIN_DAYS}"
        )
    declared = (
        args.cited_from_tasks, args.cited_from_docs, args.cited_from_github,
        args.cited_from_export, args.cited_from_batch_state,
    )
    unreferenced = all(declared)
    if (any(declared) or args.unreferenced_days is not None) and not unreferenced:
        raise FleetCommsCliError(
            "retention refused: the unreferenced rule needs all of --cited-from-tasks, "
            "--cited-from-docs, --cited-from-github, --cited-from-export and --cited-from-batch-state"
        )
    if unreferenced and args.apply and backup_dir is None:
        raise FleetCommsCliError("retention refused: the unreferenced rule needs --backup-dir with --apply")
    accept_truncated = frozenset(args.accept_truncated_sha256 or ())
    if accept_truncated and not unreferenced:
        raise FleetCommsCliError("retention refused: --accept-truncated-sha256 needs the unreferenced rule")
    malformed = sorted(d for d in accept_truncated if not re.fullmatch(r"[0-9a-f]{64}", d))
    if malformed:
        raise FleetCommsCliError(
            f"retention refused: --accept-truncated-sha256 needs a full lowercase sha256: {', '.join(malformed)}"
        )
    try:
        # A dry run opens read-only: it never migrates or writes the store.
        store = ArtifactStore(root=root) if args.apply else ArtifactStore.open_readonly(root=root)
        with store:
            # Verify every citation source BEFORE either rule computes a
            # candidate; a failed source raises here and nothing is removed.
            citations = (
                store.scan_citations(
                    CitationSources(
                        tasks_dir=Path(args.cited_from_tasks).expanduser(),
                        docs_dir=Path(args.cited_from_docs).expanduser(),
                        github_dump=Path(args.cited_from_github).expanduser(),
                        citation_export=Path(args.cited_from_export).expanduser(),
                        batch_state_dir=Path(args.cited_from_batch_state).expanduser(),
                    ),
                    accept_truncated=accept_truncated,
                )
                if unreferenced
                else None
            )
            # An acknowledged cut-short blob is kept by both rules in this run.
            acknowledged = frozenset(
                str(entry["sha256"]) for entry in (citations.acknowledged_truncated if citations else ())
            )
            report = store.expire_message_blobs(
                older_than_days=args.older_than_days,
                grace_seconds=args.grace_seconds,
                apply=args.apply,
                backup_dir=backup_dir,
                held_sha=acknowledged,
            )
            unreferenced_report = (
                store.expire_unreferenced_blobs(
                    citations=citations,
                    older_than_days=(
                        UNREFERENCED_DEFAULT_DAYS
                        if args.unreferenced_days is None
                        else args.unreferenced_days
                    ),
                    grace_seconds=args.grace_seconds,
                    apply=args.apply,
                    backup_dir=backup_dir,
                ).to_dict()
                if citations is not None
                else {"skipped": "no citation sources declared"}
            )
    except (ArtifactStoreError, sqlite3.Error, OSError) as exc:
        raise FleetCommsCliError(f"retention refused: {exc}") from exc
    payload = report.to_dict()
    payload["unreferenced"] = unreferenced_report
    payload["response_schema_version"] = COMMS_RESPONSE_SCHEMA_VERSION
    payload["content_included"] = False
    sys.stdout.write(_json_dump(payload))
    return EXIT_OK


def build_parser(*, deliveries_only: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"python -m {_PACKAGE}",
        description=(
            "Inspect Fleet Comms status, requests, metrics, and review jobs.\n"
            "Use read commands for diagnostics; delivery processing and explicit accept/import commands perform writes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_PACKAGE} plane-status\n"
            f"  .venv/bin/python -m {_PACKAGE} fleet status\n"
            f"  .venv/bin/python -m {_PACKAGE} metrics\n"
            "Outputs: JSON on stdout. Plane-status/metrics reads do not initialize stores.\n"
            "Exit codes: 0 = report produced (inspect health/error fields), "
            "1 = not found/no delivery, 2 = usage error, 3 = operation error.\n"
            f"Related: {_PACKAGE}.message_plane; fleet help."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_deliveries_parser(sub)
    if deliveries_only:
        return parser
    _add_coordinator_relay_parser(sub)

    seat_wait = sub.add_parser(
        "seat-wait",
        help="Wait for seat-waking mail, watched workers (including adopted ones), and their open PRs",
        description=(
            "Watch durable inbox mail, live workers (including transitively adopted workers), and their open PRs.\n"
            "In a lead's turn, run with no flags: identity, worker ID, scope, --deliver, and harness timeout\n"
            "come from the environment. Files configured routine mail (from fleet_communications.yaml) to the\n"
            "project journal and wakes on the first real mail, ended worker, PR event, or timeout."
        ),
        epilog=(
            "Examples:\n"
            f"  <project python> -I -m {_PACKAGE} seat-wait\n"
            f"  <project python> -I -m {_PACKAGE} seat-wait --pr OWNER/NAME#3909\n"
            f"  <project python> -I -m {_PACKAGE} seat-wait --recipient claude-cto --watch-cto-tasks --timeout 2700\n"
            "Outputs: JSON with event (mail, workers, pr, timeout, or unknown), filed_count, summary, and one line\n"
            "  per watched worker and PR (status; head, checks, verdict, queue, merge commit).\n"
            "Exit codes: 0 mail/workers/pr/timeout, 2 usage error, 3 unknown store/config or operation refused.\n"
            f"Related: {_PACKAGE}.seat_wait; lu_machinery.orchestration.pr_wait; deliveries wait; deliveries receive."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    seat_wait.add_argument(
        "--recipient",
        default=None,
        help="Exact recipient identity (default: LEARN_UKRAINIAN_DISPATCH_TASK_ID or SESSION_HANDOFF_AGENT)",
    )
    seat_wait_watch = seat_wait.add_mutually_exclusive_group()
    seat_wait_watch.add_argument(
        "--watch-cto-tasks",
        action="store_true",
        help="Also discover and watch live CTO workers in the task store, including those started later",
    )
    seat_wait_watch.add_argument(
        "--watch-initiator",
        default=None,
        help="Also watch direct tasks launched by this lead seat initiator",
    )
    seat_wait_watch.add_argument(
        "--watch-parent",
        default=None,
        help="Also watch child tasks of this orchestrator turn task ID (including adopted predecessors)",
    )
    seat_wait.add_argument(
        "--deliver",
        action="store_true",
        help="Claim and return real (non-routine) mail with body and fence token (default: true when --recipient is omitted)",
    )
    seat_wait.add_argument(
        "--pr",
        action="append",
        default=None,
        help="Watch an extra pull request OWNER/NAME#N without a worker (repeatable)",
    )
    seat_wait.add_argument(
        "--timeout",
        type=_wait_timeout,
        default=None,
        help="Seconds to wait (default: harness ceiling, 0 probes once)",
    )
    seat_wait.add_argument(
        "--worker-id",
        default=None,
        help="Current seat consumer identity (default: LU_INBOX_WORKER or recipient in lead mode)",
    )
    seat_wait.add_argument(
        "--root",
        default=None,
        help="Absolute authority directory (default: configured Fleet store)",
    )
    seat_wait.add_argument(
        "--tasks-dir",
        default=None,
        help="Delegate task-state directory (default: configured batch_state/tasks)",
    )
    seat_wait.set_defaults(func=cmd_seat_wait)

    coord_watch = sub.add_parser(
        "coordinator-watch",
        help="Deterministic hourly coordinator reporting, routine mail filing, and owned PR/CI watching (#2953)",
        description=(
            "Run one deterministic coordinator supervision cycle with zero model calls and no\n"
            "approval or merge mutations. Synthesizes coordinator-report.v1 status from authoritative\n"
            "turn and child evidence for every registered stream, files configured routine mail via\n"
            "lu-driver-state, and emits at most one deduplicated wake to the current eligible\n"
            "coordinator on a genuine blocking exception, gate change, or telemetry outage."
        ),
        epilog=(
            "Examples:\n"
            f"  <project python> -I -m {_PACKAGE} coordinator-watch\n"
            f"  <project python> -I -m {_PACKAGE} coordinator-watch --apply --monitor-url http://127.0.0.1:8765\n"
            "Outputs: body-free coordinator-watch.v1 JSON with per-stream reports, telemetry state,\n"
            "  mail filing summaries, and emitted wakes (model_calls is always 0). Dry run unless --apply.\n"
            "Exit codes: 0 cycle completed (inspect ok/telemetry/errors), 2 usage error, 3 refused or unreadable store.\n"
            f"Related: {_PACKAGE}.coordinator_watch; seat-wait; deliveries receive."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    coord_watch.add_argument(
        "--apply",
        action="store_true",
        help="Publish reports, file routine mail, emit wakes, and persist watcher state (default: read-only dry run)",
    )
    coord_watch.add_argument("--root", default=None, help="Absolute authority directory (default: configured Fleet store)")
    coord_watch.add_argument("--tasks-dir", default=None, help="Delegate task-state directory (default: configured batch_state/tasks)")
    coord_watch.add_argument("--session-streams-db", default=None, help="Session-streams SQLite DB path for authoritative stream leases")
    coord_watch.add_argument("--monitor-url", default=None, help="Monitor API base URL for /api/git/pull-requests (default: AB_MONITOR_URL or loopback :8765)")
    coord_watch.add_argument("--fallback-recipient", default="claude-cto", help="Supervisory recipient for reports and owner-unavailable escalations (default: claude-cto)")
    coord_watch.add_argument("--recipient", action="append", default=[], help="Additional inbox recipient to sweep for routine mail (repeatable)")
    coord_watch.add_argument("--cadence-seconds", type=_wait_timeout, default=None, help="Override hourly report cadence in seconds (default: coordinator_reporting.yaml silence_minutes)")
    coord_watch.add_argument("--stale-after-seconds", type=_wait_timeout, default=180.0, help="Max PR telemetry age in seconds before labeling stale (default: 180)")
    coord_watch.add_argument("--worker-id", default=None, help="Optional caller worker ID for journal attribution")
    coord_watch.add_argument("--no-reports", action="store_true", help="Skip publishing coordinator-report.v1 status messages")
    coord_watch.add_argument("--no-wakes", action="store_true", help="Skip emitting coordinator wake deliveries")
    coord_watch.add_argument("--no-mail-filing", action="store_true", help="Skip routine mail sweeping and filing")
    coord_watch.set_defaults(func=cmd_coordinator_watch)

    plane = sub.add_parser(
        "plane-status",
        help="Dump message-plane mode/schema/parity telemetry as JSON",
    )
    plane.add_argument(
        "--root",
        default=None,
        help="Plane storage root (default: FLEET_COMMS_ROOT or batch_state/fleet-comms/v1)",
    )
    plane.add_argument(
        "--repo-root",
        default=None,
        help="Repo root used to resolve default plane path (default: cwd)",
    )
    plane.add_argument(
        "--telemetry",
        default=None,
        help="Parity telemetry JSONL path (default: FLEET_COMMS_PLANE_TELEMETRY or under plane root)",
    )
    plane.add_argument(
        "--recent-limit",
        type=int,
        default=50,
        help="Max recent parity events to include (default: 50)",
    )
    plane.set_defaults(func=cmd_plane_status)

    requests_parser = sub.add_parser(
        "requests",
        help="Durable request lifecycle maintenance (#7485)",
    )
    requests_sub = requests_parser.add_subparsers(dest="requests_command", required=True)
    requeue = requests_sub.add_parser(
        "requeue-stale",
        help="Atomically requeue running requests whose claim went stale (crashed executor)",
    )
    requeue.add_argument("--root", default=None, help="Plane root override")
    requeue.add_argument(
        "--stale-after-seconds",
        type=int,
        default=7200,
        help="Staleness floor; default sits at the adapter hard-timeout ceiling",
    )
    requeue.set_defaults(func=cmd_requests_requeue_stale)

    wake = sub.add_parser(
        "external-wake",
        help="Wake configured external bots about queued Fleet deliveries (off by default)",
        description=(
            "Run one foreground sender for the bots in LU_FLEET_EXTERNAL_WAKE.\n"
            "Use only with the wake gateway configured. An empty map exits without opening Fleet."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Example: .venv/bin/python -m {_PACKAGE} external-wake\n"
            "Outputs: JSON status lines. Records terminal wake replies without settling mail.\n"
            "Exit codes: 0 when switched off, 3 on settings, lock or store failure.\n"
            "Related: docs/runbooks/fleet-external-wake.md."
        ),
    )
    wake.set_defaults(func=cmd_external_wake)

    retention = sub.add_parser(
        "retention",
        help="Remove blobs of finished messages and of old uncited unreferenced artifacts (dry run unless --apply)",
        description=(
            "Message rule (#12530): remove the blob files of artifacts linked only to messages "
            "older than the cutoff with no open delivery, pending request or open ACP discussion. "
            "Artifacts named by jobs, receipts, channel context or formal reviews, and every "
            "retention class other than message-body, historical-message, acpx-discussion and "
            "default, are kept.\n"
            "Unreferenced rule (#12574, #12611): runs only when all five --cited-from-* sources are "
            "given. It removes the blob of an artifact that no row names, in an expiring class, "
            "older than --unreferenced-days and cited by none of: message text and linked blobs, "
            "the tasks directory, the docs tree, a fresh GitHub dump, a citation export file "
            "and the batch_state tree (only this store's root is excluded and reported). Any missing, empty, "
            "stale, truncated or unreadable source refuses the whole run before any candidate, "
            "as does compressed content cut short; --accept-truncated-sha256 waives that only for a "
            "named message-linked blob cut at its end, reported in the receipt and kept by both rules. "
            "Message rows and artifact rows (sha256, bytes) are never deleted.\n"
            "With --apply it works in short batches and starts no new batch after 15 minutes; "
            "the report then says stopped_at_limit, and the next run continues.\n"
            "GitHub dump (.jsonl): line 1 {\"kind\": \"header\", \"fetched_at\": \"<UTC ISO-Z>\"}, "
            "then one object per line with kind issue, pull_request, issue_comment or "
            "pr_review_comment (each kind at least once), then a last line "
            "{\"kind\": \"footer\", \"records\": <count>}; fetched_at must be under 24 h old."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_PACKAGE} retention\n"
            f"  .venv/bin/python -m {_PACKAGE} retention "
            "--cited-from-tasks batch_state/tasks --cited-from-docs docs "
            "--cited-from-github github.jsonl --cited-from-export citations.txt "
            "--cited-from-batch-state batch_state\n"
            "Outputs: JSON report with per-source coverage; dry runs write nothing. "
            "With --apply, blob files are backed up and removed; rows remain.\n"
            "Exit codes: 0 on success; nonzero on invalid arguments or an incomplete scan.\n"
            "Related: docs/design/control-plane-storage-seam.md; #12574, #12611."
        ),
    )
    retention.add_argument("--root", default=None, help="Plane root override")
    retention.add_argument(
        "--older-than-days",
        type=int,
        default=30,
        help="Age floor for every message linking the blob (default: 30)",
    )
    retention.add_argument(
        "--grace-seconds",
        type=int,
        default=3600,
        help="Skip blobs reused within this window (default: 3600)",
    )
    retention.add_argument(
        "--unreferenced-days",
        type=int,
        default=None,
        help="Age floor for unreferenced artifacts (default and minimum: 90; needs all --cited-from-*)",
    )
    retention.add_argument(
        "--cited-from-tasks",
        default=None,
        help="Tasks directory (batch_state/tasks) scanned for cited artifact ids and sha256",
    )
    retention.add_argument(
        "--cited-from-docs",
        default=None,
        help="Repository docs tree (pass the docs directory); every file and subtree is scanned, none is skipped",
    )
    retention.add_argument(
        "--cited-from-github",
        default=None,
        help="Fresh GitHub dump (.jsonl, format above) of issues, PRs and their comments",
    )
    retention.add_argument(
        "--cited-from-export",
        default=None,
        help="Citation export file (text or JSON, e.g. citations.txt); required for the unreferenced rule, no default",
    )
    retention.add_argument(
        "--cited-from-batch-state",
        default=None,
        help=(
            "Batch_state directory, e.g. batch_state; only this store's root is excluded "
            "and reported; a root inside the store refuses; required with no default"
        ),
    )
    retention.add_argument(
        "--accept-truncated-sha256",
        action="append",
        default=None,
        metavar="SHA256",
        help=(
            "Acknowledge one message-linked blob (full sha256, repeatable) whose compressed content "
            "ends early: scanned up to the cut, listed in the receipt, never removed; an unused "
            "or mismatched digest refuses the run"
        ),
    )
    retention.add_argument(
        "--apply",
        action="store_true",
        help="Remove the candidates (default: report only, read-only open)",
    )
    retention.add_argument(
        "--backup-dir",
        default=None,
        help=(
            "With --apply: copy each blob here (sha256-verified, with manifest.jsonl) "
            "before the lock that marks it for removal; a blob without a copy is kept; must be outside the plane root; "
            "required for the unreferenced rule"
        ),
    )
    retention.set_defaults(func=cmd_retention)

    fleet = sub.add_parser(
        "fleet",
        help="Seat-facing facade over existing Fleet Comms read-only surfaces",
    )
    fleet_sub = fleet.add_subparsers(dest="fleet_command", required=True)

    fleet_status = fleet_sub.add_parser("status", help="plane-status plus compact health")
    fleet_status.add_argument("--root", default=None, help="Plane storage root")
    fleet_status.add_argument("--repo-root", default=None, help="Repo root for plane resolution")
    fleet_status.add_argument("--telemetry", default=None, help="Parity telemetry JSONL path")
    fleet_status.add_argument("--recent-limit", type=int, default=50, help="Max recent parity events")
    fleet_status.add_argument("--monitor-url", default=None, help="Monitor API base URL for epic authority")
    fleet_status.set_defaults(func=cmd_fleet_status)

    fleet_progress = fleet_sub.add_parser(
        "progress",
        help="AC-PROGRESS exception supervision (idle_settle + delegate)",
        description="Report dispatch and idle-settle exceptions as JSON. Check availability and reasons "
                    "before interpreting counts. Incomplete sources can still contribute exceptions.",
    )
    fleet_progress.add_argument("--repo-root", default=None, help="Repo root for idle_settle store")
    fleet_progress.add_argument(
        "--idle-store",
        default=None,
        help="idle_settle events JSONL (default: batch_state/idle_settle/events.jsonl)",
    )
    fleet_progress.add_argument(
        "--monitor-url",
        default=None,
        help="Monitor API base URL (default: AB_MONITOR_URL or loopback :8765)",
    )
    fleet_progress.set_defaults(func=cmd_fleet_progress)

    fleet_board = fleet_sub.add_parser("board", help="Delegate to cold-start-board")
    fleet_board.add_argument("--format", choices=["json", "markdown"], default="json")
    fleet_board.add_argument("--stream-id", default=None)
    fleet_board.add_argument("--agent", default=None)
    fleet_board.add_argument("--needle", default=None)
    fleet_board.add_argument("--root", default=None)
    fleet_board.add_argument("--repo-root", default=None)
    fleet_board.set_defaults(func=cmd_cold_start_board)

    fleet_metrics = fleet_sub.add_parser("metrics", help="Delegate to metrics")
    fleet_metrics.add_argument("--root", default=None, help="Plane storage root")
    fleet_metrics.set_defaults(func=cmd_metrics)

    fleet_backlog = fleet_sub.add_parser("backlog", help="Delegate to backlog")
    fleet_backlog.add_argument("--root", default=None, help="Plane storage root")
    fleet_backlog.add_argument("--limit", type=int, default=100, help="Max rows")
    fleet_backlog.add_argument("--include-retired", action="store_true")
    fleet_backlog.set_defaults(func=cmd_backlog)

    fleet_dead = fleet_sub.add_parser("dead", help="Delegate to dead-letters")
    fleet_dead.add_argument("--root", default=None, help="Plane storage root")
    fleet_dead.add_argument("--limit", type=int, default=100, help="Max rows")
    fleet_dead.set_defaults(func=cmd_dead_letters)

    # Retired with the legacy broker store (#515): every argument is accepted and refused.
    fleet_broker = fleet_sub.add_parser("broker-report", help=argparse.SUPPRESS, add_help=False, prefix_chars="\x00")
    fleet_broker.add_argument("retired_args", nargs=argparse.REMAINDER)
    fleet_broker.set_defaults(func=cmd_broker_report)

    fleet_help = fleet_sub.add_parser("help", help="Map Truth and Eyes")
    fleet_help.set_defaults(func=cmd_fleet_help)

    fleet_exchange = fleet_sub.add_parser(
        "exchange",
        help="Read body-free delivery and reply rows for one recipient since a UTC timestamp",
        description=(
            "Return typed delivery and reply rows for one recipient since a UTC timestamp,\n"
            "normalized through AuthorityService without writes, claims, or message bodies.\n"
            "Use for host checks and read-only delivery/reply inspection; never to claim or ack."
        ),
        epilog=(
            "Examples:\n"
            f"  <project python> -I -m {_PACKAGE} fleet exchange --recipient claude-cto --since 2026-11-28T00:00:00Z\n"
            f"  <project python> -I -m {_PACKAGE} fleet exchange --recipient bot-slot --since 2026-11-28T00:00:00Z --root /path/to/plane\n"
            "Outputs: JSON on stdout with deliveries, replies, counts, and per-row ok/error codes;\n"
            "  content_included is always false. Opens the authority store read-only via\n"
            "  ArtifactStore.open_readonly (mode=ro + PRAGMA query_only=ON), matching the other\n"
            "  Fleet Comms read commands: no database writes, migrations, claims, or lease changes.\n"
            "  SQLite may create standard WAL coordination files (-shm/-wal) beside the store;\n"
            "  a store directory the caller cannot write fails closed with a typed error.\n"
            "Exit codes: 0 = report produced (inspect per-row ok/error and error_count),\n"
            "  2 = usage error, 3 = invalid --recipient/--since or store/schema unavailable.\n"
            f"Related: {_PACKAGE}.exchange_rows; {_PACKAGE}.authority.AuthorityService; deliveries pending."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fleet_exchange.add_argument(
        "--recipient",
        required=True,
        help="Exact recipient identity whose deliveries and replies to read, e.g. claude-cto",
    )
    fleet_exchange.add_argument(
        "--since",
        required=True,
        help="Inclusive UTC ISO-8601 lower bound for delivery created_at, e.g. 2026-11-28T00:00:00Z",
    )
    fleet_exchange.add_argument(
        "--root",
        default=None,
        help="Authority plane storage root (default: FLEET_COMMS_ROOT or shared plane root)",
    )
    fleet_exchange.set_defaults(func=cmd_fleet_exchange, _exchange_json_errors=True)

    formal = sub.add_parser(
        "formal-job",
        help="Formal review job get (RO, historical history)",
    )
    formal_sub = formal.add_subparsers(dest="formal_command", required=True)

    formal_get = formal_sub.add_parser(
        "get",
        help="Dump one formal_review_jobs row (+ attempts) by review_id",
    )
    formal_get.add_argument("review_id", help="Primary key of formal_review_jobs")
    formal_get.add_argument(
        "--root",
        default=None,
        help="Plane storage root (default: FLEET_COMMS_ROOT or batch_state/fleet-comms/v1)",
    )
    formal_get.add_argument(
        "--repo-root",
        default=None,
        help="Repo root used to resolve default plane path (default: cwd)",
    )
    formal_get.add_argument(
        "--no-attempts",
        action="store_true",
        help="Omit formal_review_attempts rows",
    )
    formal_get.set_defaults(func=cmd_formal_job_get)

    authority_import = sub.add_parser(
        "authority-import",
        help="Explicit idempotent import of legacy bridge/channel metadata into Fleet Comms",
    )
    authority_import.add_argument(
        "--source",
        required=True,
        help="Stable source namespace used for idempotent import receipts",
    )
    authority_import.add_argument(
        "--root",
        default=None,
        help="Authority plane root (never defaults to a legacy database)",
    )
    authority_input = authority_import.add_mutually_exclusive_group(required=True)
    authority_input.add_argument(
        "--legacy-db",
        help="Read-only legacy bridge/channel SQLite source; not modified",
    )
    authority_input.add_argument(
        "--records-jsonl",
        help="JSONL source records for import; bodies are never echoed",
    )
    authority_import.set_defaults(func=cmd_authority_import)

    channel = sub.add_parser(
        "channel",
        help="Authority-owned asynchronous channel operations",
    )
    channel_sub = channel.add_subparsers(dest="channel_command", required=True)

    channel_create = channel_sub.add_parser("create", help="Create an authority channel")
    channel_create.add_argument("name")
    channel_create.add_argument("--subscriber", action="append", default=[])
    channel_create.add_argument("--metadata-json")
    channel_create.add_argument("--root")
    channel_create.set_defaults(func=cmd_channel_create)

    channel_subscribe = channel_sub.add_parser(
        "subscribe", help="Add durable future fan-out recipients"
    )
    channel_subscribe.add_argument("name")
    channel_subscribe.add_argument("recipient", nargs="+")
    channel_subscribe.add_argument("--metadata-json")
    channel_subscribe.add_argument("--root")
    channel_subscribe.set_defaults(func=cmd_channel_subscribe)

    channel_unsubscribe = channel_sub.add_parser(
        "unsubscribe", help="Remove existing future fan-out recipients; retain existing deliveries",
        description="Remove subscribers atomically with a durable retry receipt.\nUse for retired subscribers, never to consume or delete delivery history.",
        epilog="Example: .venv/bin/python -m lu_machinery.fleet_comms channel unsubscribe cto old-seat --idempotency-key cleanup-1\nOutputs: channel JSON; subscription deletion and durable receipt. Exit codes: 0 success, 3 unknown channel/subscriber or key conflict. Related: channel subscribe.",
    )
    channel_unsubscribe.add_argument("name", help="Existing channel name, e.g. cto")
    channel_unsubscribe.add_argument("recipient", nargs="+", help="Exact existing subscriber names, e.g. kimi")
    channel_unsubscribe.add_argument("--idempotency-key", required=True, help="Unique removal key; reuse for retries, use a new key after re-subscription")
    channel_unsubscribe.add_argument("--root", help="Plane storage root; default: canonical Fleet Comms root")
    channel_unsubscribe.set_defaults(func=cmd_channel_unsubscribe)

    channel_context = channel_sub.add_parser(
        "context", help="Seal and select the current channel context revision"
    )
    channel_context.add_argument("name")
    channel_context.add_argument("body", help="Context text or '-' for stdin")
    channel_context.add_argument("--producer", default="fleet-comms-cli")
    channel_context.add_argument("--root")
    channel_context.set_defaults(func=cmd_channel_context)

    channel_publish = channel_sub.add_parser(
        "publish", help="Append an immutable message and create fan-out deliveries"
    )
    channel_publish.add_argument("name")
    channel_publish.add_argument("body", help="Message text or '-' for stdin. Native read-only workers may prefix "
                                 "one question with 'question:' or use --kind question before their final result.")
    channel_publish.add_argument("--sender", required=True)
    channel_publish.add_argument("--source", default="operator")
    channel_publish.add_argument("--recipient", action="append", default=[])
    channel_publish.add_argument("--kind", default="message",
                                 help="Use --kind stop to block the worker's dispatch, review recording and landing "
                                      "until read and acknowledged. Stops stay readable past the delivery deadline. "
                                      "Use a PR hold to stop other callers, including the queue keeper. "
                                      "Stops precede questions and ordinary mail (default: message)")
    channel_publish.add_argument("--conversation-id")
    channel_publish.add_argument("--in-reply-to")
    channel_publish.add_argument("--correlation-id")
    channel_publish.add_argument("--deadline-at")
    channel_publish.add_argument(
        "--page", help="Content page the message belongs to, <kind>/<slug>, e.g. bio/oleksa-dovbush "
                       "(default: the page of the sending task; a placed or read-only worker cannot set it)",
    )
    channel_publish.add_argument(
        "--idempotency-key", required=True,
        help="Retry key: resending the same message under it returns the original receipt, even after the "
             "channel context or subscribers changed; a different message under it exits 3",
    )
    channel_publish.add_argument("--root")
    channel_publish.set_defaults(func=cmd_channel_publish)

    metrics = sub.add_parser(
        "metrics",
        help="Efficiency metrics from durable timestamps (no content; Sol PR-M)",
    )
    metrics.add_argument(
        "--root",
        default=None,
        help="Plane storage root for authority reads (default: FLEET_COMMS_ROOT or batch_state/fleet-comms/v1)",
    )
    metrics.set_defaults(func=cmd_metrics)

    bottlenecks = sub.add_parser(
        "bottleneck-metrics",
        help="Per-stream dispatch/review/merge bottlenecks (metadata only)",
    )
    bottlenecks.add_argument(
        "--tasks-dir",
        default=None,
        help="Delegate task-state directory (default: configured batch_state/tasks)",
    )
    bottlenecks.add_argument(
        "--root",
        default=None,
        help="Plane storage root (default: FLEET_COMMS_ROOT or batch_state/fleet-comms/v1)",
    )
    bottlenecks.set_defaults(func=cmd_bottleneck_metrics)

    backlog = sub.add_parser(
        "backlog",
        help="Pending/dispatched delivery backlog without bodies (Sol PR-M)",
    )
    backlog.add_argument(
        "--root",
        default=None,
        help="Plane storage root for authority reads (default: FLEET_COMMS_ROOT or batch_state/fleet-comms/v1)",
    )
    backlog.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Max backlog rows (default: 100)",
    )
    backlog.add_argument(
        "--include-retired",
        action="store_true",
        help="Include retired endpoints such as gemini (default: exclude)",
    )
    backlog.set_defaults(func=cmd_backlog)

    dead = sub.add_parser(
        "dead-letters",
        help="Dead-letter inventory metadata only (Sol PR-M)",
    )
    dead.add_argument(
        "--root",
        default=None,
        help="Plane storage root for authority reads (default: FLEET_COMMS_ROOT or batch_state/fleet-comms/v1)",
    )
    dead.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Max dead-letter rows (default: 100)",
    )
    dead.set_defaults(func=cmd_dead_letters)


    gh_metrics = sub.add_parser(
        "github-metrics",
        help="PR open→merge latency from GitHub (metadata only; Sol PR-M residual)",
    )
    gh_metrics.add_argument(
        "--repo",
        default=None,
        help="owner/repo (default: the default row of fleet_repos.yaml)",
    )
    gh_metrics.add_argument(
        "--search",
        default="fleet-comms",
        help="GitHub PR search filter (default: fleet-comms)",
    )
    gh_metrics.add_argument("--limit", type=int, default=30, help="Max merged PRs")
    gh_metrics.set_defaults(func=cmd_github_metrics)

    acp = sub.add_parser(
        "acp-discuss",
        help="Bounded active ACPX discussion between two to four seats; prompt is accepted only on stdin",
    )
    acp.add_argument("--cwd", required=True, help="Registered worktree for the enabled participant pair")
    acp.add_argument("--with", dest="with_agents", help="Two to four seats, e.g. claude,deepseek (the default codex,claude is refused)")
    acp.add_argument("--task-id", required=True)
    acp.add_argument("--correlation-id", required=True)
    acp.add_argument("--idempotency-key", required=True)
    acp.add_argument("--rounds", type=int, default=2, help="Discussion rounds (1-3; default 2)")
    acp.add_argument("--root", default=None, help="Fleet-comms storage root")
    acp.add_argument("--json", action="store_true", help="Emit compact JSON")
    acp.set_defaults(func=cmd_acp_discuss)

    verify = sub.add_parser(
        "acp-verify",
        help="Read-only verification of one durable, body-free ACP receipt",
    )
    verify.add_argument("--conversation-id", required=True)
    verify.add_argument("--root", default=None, help="Fleet-comms storage root")
    verify.add_argument(
        "--require-replay",
        action="store_true",
        help="Require an observed idempotent replay receipt",
    )
    verify.add_argument("--json", action="store_true", help="Emit compact JSON")
    verify.set_defaults(func=cmd_acp_verify)

    board = sub.add_parser(
        "cold-start-board",
        help="Emit fail-open driver cold start board (Sol PR-2)",
    )
    board.add_argument(
        "--format",
        choices=["json", "markdown"],
        default="json",
        help="Output format (default: json)",
    )
    board.add_argument(
        "--stream-id",
        default=None,
        help="Optional session stream ID (default: SESSION_STREAM_ID env var)",
    )
    board.add_argument(
        "--agent",
        default=None,
        help="Optional agent/harness identifier (default: SESSION_HANDOFF_AGENT or AGENT env var)",
    )
    board.add_argument(
        "--needle",
        default=None,
        help="Optional single-token search needle across status",
    )
    board.add_argument(
        "--root",
        default=None,
        help="Plane storage root",
    )
    board.add_argument(
        "--repo-root",
        default=None,
        help="Repo root",
    )
    board.set_defaults(func=cmd_cold_start_board)

    return parser


def cmd_cold_start_board(args: argparse.Namespace) -> int:
    """Emit fail-open driver cold start board as JSON or Markdown (PR-2)."""
    from lu_machinery.fleet_comms.cold_start_board import (
        build_cold_start_board,
        render_markdown_board,
    )

    root = Path(args.root).expanduser() if args.root else None
    repo_root = Path(args.repo_root).expanduser() if args.repo_root else None

    board_data = build_cold_start_board(
        stream_id=args.stream_id,
        agent=args.agent,
        needle=args.needle,
        root=root,
        repo_root=repo_root,
    )

    output = (
        render_markdown_board(board_data)
        if args.format == "markdown"
        else _json_dump(board_data)
    )

    sys.stdout.write(output)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = build_parser(deliveries_only=(sys.argv[1:] if argv is None else argv)[:1] == ["deliveries"])
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    exchange_json_errors = bool(getattr(args, "_exchange_json_errors", False))
    try:
        if getattr(args, "root", None):
            validate_plane_root(Path(args.root))
        return int(func(args))
    except (PlaneRootAnchorError, MachineryConfigError, ValueError) as exc:
        if exchange_json_errors:
            from lu_machinery.fleet_comms.exchange_rows import (
                dump_exchange_json,
                exchange_error_payload,
                plane_root_error_code,
            )

            sys.stdout.write(dump_exchange_json(exchange_error_payload(plane_root_error_code(exc))))
            return EXIT_ERROR
        if isinstance(exc, MachineryConfigError):
            sys.stderr.write(str(exc) + "\n")
            return EXIT_USAGE
        if isinstance(exc, PlaneRootAnchorError):
            # #7172: notebook plane-status must fail closed with the retire message,
            # not a raw traceback (cli-help-standard).
            sys.stderr.write(str(exc) + "\n")
            return EXIT_ERROR
        raise
    except FleetCommsCliError as exc:
        if exchange_json_errors:
            from lu_machinery.fleet_comms.exchange_rows import (
                dump_exchange_json,
                exchange_error_payload,
            )

            sys.stdout.write(dump_exchange_json(exchange_error_payload(str(exc) or "exchange_store_unavailable")))
            return EXIT_ERROR
        sys.stderr.write(str(exc) + "\n")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
