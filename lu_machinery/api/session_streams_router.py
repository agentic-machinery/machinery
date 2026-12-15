"""Sol PR-K: read-only Monitor surfaces for session streams.

Exposes stream health, status and digest without any cutover mutation. The
markdown-handoff mirror (dual-write status and projection drift) was retired in
#512: a lane's handoff content is its DB note.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.control_plane.cto_report import _CONTEXT_MAX_AGE_S
from lu_machinery.dispatcher import store as task_store
from lu_machinery.fleet_comms.artifacts import ArtifactStore, ArtifactStoreError
from lu_machinery.fleet_comms.efficiency_metrics import load_fleet_seat_roster
from lu_machinery.lib.session_record import read_record as read_session_record
from lu_machinery.orchestration.dispatch_admission import orchestrator_stream
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES
from lu_machinery.secret_redactor import redact_text
from lu_machinery.session_streams.handoff import diagnose_handoff
from lu_machinery.session_streams.model import entry_as_dict, validate_stream_id
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS, NotFoundError, SessionStreamStore

from . import panel_values
from .delegate_router import active_snapshot
from .epics_router import _response_token, _safe_entry
from .fleet_router import _plane_root, _read_connection, _seat_streams
from .git_hygiene_router import confirmed_public_by_key, registry_public, stored_pull_requests
from .monitor_context import MonitorContext, get_ctx
from .opsec_scan import scan_text
from .repository_authority import build_repository_identity
from .runtime_router import local_body_read_access_refusal

router = APIRouter(tags=["session-streams"])

_REPORT_FIELDS = {"landed", "moving", "stuck", "need"}
_TEXT_LINK_OR_PATH = re.compile(r"[/\\%@]|\b[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}\b")
_CONTROL_ID = re.compile(r"\b(?:[a-f0-9]{32,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b", re.IGNORECASE)
_ACTIVE_STATES = {"spawning", "running"}
_COORDINATOR_STALE_AFTER_S = 60.0


def _report_text(value: object) -> str | None:
    # Report authors supply display copy, never links, host details or private references.
    if not isinstance(value, str) or len(value) > 320 or (value and not value.isprintable()):
        return None
    if _TEXT_LINK_OR_PATH.search(value) or _CONTROL_ID.search(value) or scan_text(value) or redact_text(value) != value:
        return None
    return value.strip()


def _coordinator_roster() -> dict[str, dict[str, Any]] | None:
    try:
        roster = {}
        for repository in ("public", "machinery"):
            for name, epics in load_registry(repo=repository).items():
                if not epics:
                    continue
                display = name.replace("-", " ").capitalize()
                if name == "epics":
                    display = "Machinery epics" if repository == "machinery" else "Curriculum epics"
                roster[f"epic:{epics[0]}"] = {
                    "name": display, "milestone": display, "repository": repository,
                    "stream_ids": [f"epic:{epic}" for epic in epics],
                }
        return roster
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return None


def _expected_coordinators(roster: dict[str, dict[str, Any]]) -> bool:
    """Overlay the reporting policy without manufacturing streams from config."""
    anchors = {stream: anchor for anchor, spec in roster.items() for stream in spec["stream_ids"]}
    try:
        overrides = {}
        for row in load_config_data("coordinator_reporting.yaml")["streams"]:
            stream = f"epic:{row['epic']}"
            anchor = anchors[stream]
            name, milestone = _report_text(row["name"]), _report_text(row["milestone"])
            if not name or not milestone or anchor in overrides:
                return False
            overrides[anchor] = {"name": name, "milestone": milestone, "milestone_stream": stream,
                                 "silence_minutes": row.get("silence_minutes", 60)}
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return False
    for anchor, override in overrides.items():
        roster[anchor] = {**roster[anchor], **override}
    return True


def _last_report(ctx: MonitorContext, turn: dict[str, Any], now: datetime) -> tuple[str | None, dict[str, str] | None]:
    started = panel_values.parse_iso_datetime(turn.get("started_at"))
    finished = panel_values.parse_iso_datetime(turn.get("finished_at"))
    if started is None or started > now:
        return "unknown", None
    try:
        with _read_connection(ctx) as (conn, _availability):
            if conn is None:
                return "unknown", None
            candidates = conn.execute(
                """SELECT m.body_artifact_id, m.created_at FROM comms_messages m
                   JOIN authority_deliveries d ON d.message_id = m.message_id
                   JOIN artifacts a ON a.artifact_id = m.body_artifact_id
                   WHERE m.sender = ? AND m.kind = 'status' AND d.recipient = 'claude-cto'
                     AND a.bytes <= 4096 AND julianday(m.created_at) BETWEEN julianday(?) AND julianday(?)
                   ORDER BY m.created_at DESC, m.message_id DESC""",
                (turn["task_id"], started.isoformat(), min(now, finished or now).isoformat()),
            ).fetchall()
        if not candidates:
            return None, None
        with ArtifactStore.open_readonly(_plane_root(ctx)) as artifacts:
            for candidate in candidates:
                at = panel_values.parse_iso_datetime(candidate["created_at"])
                if at is None or not started <= at <= min(now, finished or now):
                    continue
                raw = artifacts.read_bytes(candidate["body_artifact_id"])
                try:
                    report = json_depth.loads(raw, max_depth=2, object_pairs_hook=_unique_report_keys)
                except (ValueError, RecursionError):
                    continue
                if (not isinstance(report, dict) or set(report) != _REPORT_FIELDS | {"schema"}
                        or report["schema"] != "coordinator-report.v1"):
                    continue
                fields = {key: _report_text(report[key]) for key in _REPORT_FIELDS}
                if all(value is not None for value in fields.values()):
                    return panel_values.isoformat_z(at), {key: value for key, value in fields.items() if value is not None}
    except (OSError, ValueError, RuntimeError, sqlite3.Error, ArtifactStoreError):
        return "unknown", None
    return None, None


def _unique_report_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate report field")
    return result


def _coordinator_tasks(ctx: MonitorContext) -> tuple[dict[str, dict[str, Any]] | None, float | None]:
    reading = active_snapshot(ctx).read_stored()
    if reading is None or reading[0].get("live_by_repository") is None:
        return None, None
    snapshot, age = reading
    if age > _COORDINATOR_STALE_AFTER_S:
        return None, age
    tasks = {}
    try:
        for row in snapshot["tasks"]:
            record = task_store.read(row["task_id"], row["run_nonce"], tasks_root=ctx.roots.resolved_tasks_dir)
            if record and record.get("status") in _ACTIVE_STATES and record.get("task_id") == row["task_id"]:
                tasks[row["task_id"]] = record
    except (OSError, ValueError, KeyError):
        return None, None
    return tasks, age


def _turn_for_lease(ctx: MonitorContext, stream: str, lease: dict[str, Any]) -> dict[str, Any] | None:
    task_id, nonce = lease.get("holder_task_id"), lease.get("holder_instance_id")
    if not isinstance(task_id, str) or not isinstance(nonce, str):
        return None
    try:
        turn = task_store.read(task_id, nonce, tasks_root=ctx.roots.resolved_tasks_dir)
        return turn if (turn and turn.get("task_id") == task_id and turn.get("run_nonce") == nonce
                        and isinstance(turn.get("status"), str) and orchestrator_stream(turn) == stream) else None
    except (OSError, ValueError):
        return None


def _coordinator_links(ctx: MonitorContext) -> tuple[dict[str, str], list[tuple[dict[str, Any], dict[str, str]]], bool]:
    confirmed = dict(confirmed_public_by_key(ctx))
    reading = stored_pull_requests(ctx, schedule_refresh=False)
    if reading is None or not confirmed:
        return confirmed, [], False
    try:
        expected = {key for key, repo in load_fleet_repos().items() if registry_public(repo)}
    except FleetRepoError:
        return confirmed, [], False
    payload, _ = reading
    repositories = payload.get("repositories")
    if payload.get("status") != "ok" or not isinstance(repositories, list):
        return confirmed, [], False
    prs = []
    seen = set()
    complete = True
    for repo in repositories:
        if not isinstance(repo, dict) or not isinstance(repo.get("key"), str):
            complete = False
            continue
        key = repo["key"]
        if key not in expected:
            continue
        slug = repo.get("repository")
        pull_requests = repo.get("pull_requests")
        if (repo.get("status") != "ok" or repo.get("private") is not False
                or not isinstance(slug, str) or confirmed.get(key) != slug.lower()
                or not isinstance(pull_requests, list)):
            complete = False
            continue
        seen.add(key)
        for pr in pull_requests:
            if not isinstance(pr, dict):
                complete = False
                continue
            task_id = pr.get("task_reference")
            if not task_id:
                continue
            if not isinstance(task_id, str) or not pr.get("url") or type(pr.get("number")) is not int:
                complete = False
                continue
            try:
                task = task_store.read(task_id, missing_ok=True, tasks_root=ctx.roots.resolved_tasks_dir)
            except (OSError, ValueError):
                complete = False
                continue
            if task and task.get("task_id") == task_id:
                prs.append((task, {"name": f"PR #{pr['number']}", "url": pr["url"]}))
    return confirmed, prs, complete and seen == expected


def _live_lease(lease: dict[str, Any], now: datetime) -> bool:
    expires = panel_values.parse_iso_datetime(lease.get("expires_at"))
    return lease.get("state") == "active" and expires is not None and expires > now


def _belongs_to_coordinator(task: dict[str, Any], turn: dict[str, Any] | None, stream: str | None, *, cto: bool) -> bool:
    if cto:
        return task.get("initiator") == "claude-cto" and not task.get("parent_task_id") and "orchestrator" not in task
    return bool(turn and task.get("parent_task_id") == turn["task_id"]
                and task.get("parent_run_nonce") == turn["run_nonce"] and task.get("parent_stream") == stream)


def _context_for_session(ctx: MonitorContext, session: object, now: datetime) -> tuple[str | None, float | None]:
    if not isinstance(session, str):
        return None, None
    try:
        record = read_session_record(session, state_root=ctx.roots.state_root)
        if record is None:
            return None, None
        model = panel_values.model(record.get("observed_model_id"))
        used = record.get("observed_context_used_tokens")
        limit = record.get("actual_context_window_tokens")
        observed_at = record.get("observed_context_used_at_epoch")
        if (record.get("model_mismatch") is not False or record.get("window_mismatch") is not False
                or type(used) is not int or type(limit) is not int or not 0 < used <= limit
                or type(observed_at) is not int or not -60 <= int(now.timestamp()) - observed_at <= _CONTEXT_MAX_AGE_S):
            return model, None
        return model, round(100 * used / limit, 1)
    except (OSError, ValueError, RuntimeError):
        return None, None


@router.get("/v1/coordinators")
def coordinator_status(request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Project coordinator observations without serving task identities or Fleet message bodies."""
    now = datetime.now(UTC)
    roster = _coordinator_roster()
    tasks, snapshot_age = _coordinator_tasks(ctx)
    repos, open_prs, pr_read_complete = _coordinator_links(ctx)
    owner_view = local_body_read_access_refusal(request) is None
    seats, _, _ = load_fleet_seat_roster()
    cto_stream = _seat_streams([seat for seat in seats if seat.kind == "cto"], ctx).get("cto")
    try:
        leases = {row["stream_id"]: row for row in _store(ctx).list_remote_projections()}
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        leases = None

    streams = dict(roster or {})
    policy_available = roster is not None and _expected_coordinators(streams)
    registered_ids = {stream for spec in streams.values() for stream in spec["stream_ids"]}
    for stream, lease in (leases or {}).items():
        if stream not in registered_ids and lease.get("holder_harness") == TURN_HOLDER_HARNESS and lease.get("state") == "active":
            streams.setdefault(stream, {"name": "Coordination stream", "stream_ids": [stream]})
    cto_milestone = (roster or {}).get(cto_stream or "", {})
    cto_spec = {**cto_milestone, "name": "CTO", "stream_ids": [cto_stream], "milestone_stream": cto_stream}
    rows = []
    for anchor, spec in [(None, cto_spec), *streams.items()]:
        cto = anchor is None
        choices = [(stream_id, (leases or {}).get(stream_id, {})) for stream_id in spec["stream_ids"]]
        stream, lease = max(choices, key=lambda pair: (
            _live_lease(pair[1], now), pair[1].get("heartbeat_at") or "",
        ))
        live = _live_lease(lease, now)
        is_turn = lease.get("holder_harness") == TURN_HOLDER_HARNESS
        turn = _turn_for_lease(ctx, stream, lease) if stream and is_turn and not cto else None
        status = turn.get("status") if turn else None
        expected = cto or "silence_minutes" in spec
        registered = cto or anchor in (roster or {})
        state = "unknown"
        if cto and cto_stream is not None and leases is not None:
            state = "running" if live and not is_turn else "missing"
        elif status in RELEASED_TASK_STATUSES:
            state = "finished" if status == "done" else "missing"
        elif live and not is_turn:
            state = "running"
        elif live and turn and status in _ACTIVE_STATES and tasks is not None:
            active_turn = tasks.get(turn["task_id"], {})
            if active_turn.get("run_nonce") == turn["run_nonce"]:
                state = "running"
        elif registered and leases is not None and not live and (
            lease.get("state") in {None, "released", "expired"}
            or panel_values.parse_iso_datetime(lease.get("expires_at")) is not None
        ):
            state = "missing"
        if not registered and state != "running":
            continue
        at, report = _last_report(ctx, turn, now) if turn else (None if state == "missing" else "unknown", None)
        age_anchor = panel_values.parse_iso_datetime(at if at != "unknown" else None)
        if age_anchor is None and turn is not None:
            if state == "finished":
                age_anchor = panel_values.parse_iso_datetime(turn.get("finished_at"))
            elif at is None:
                age_anchor = panel_values.parse_iso_datetime(turn.get("started_at"))
        overdue = bool(expected and state in {"running", "finished"} and age_anchor
                       and now - age_anchor >= timedelta(minutes=spec.get("silence_minutes", 60)))
        if state == "running" and report and re.match(r"^waiting\b", report["moving"], re.IGNORECASE):
            state = "waiting"
        matching = [task for task in (tasks or {}).values() if _belongs_to_coordinator(task, turn, stream, cto=cto)]
        pr_links = [link for task, link in open_prs if _belongs_to_coordinator(task, turn, stream, cto=cto)]
        repository = spec.get("repository")
        public_repo = repos.get(repository) if isinstance(repository, str) else None
        milestone_stream = spec.get("milestone_stream", anchor)
        context_session = turn.get("provider_session_id") if turn else lease.get("session_id") if state == "running" else None
        session_model, context_percent = _context_for_session(ctx, context_session, now)
        rows.append({
            "name": spec["name"],
            "coordinator": panel_values.choice(lease.get("holder_agent"), panel_values.AGENTS) if live or turn else None,
            "model": panel_values.model(turn.get("resolved_model") or turn.get("model")) if turn else session_model,
            "state": state,
            "attention": expected and (state == "missing" or overdue),
            "milestone": {"name": spec["milestone"], "url": f"https://github.com/{public_repo}/issues/{milestone_stream[5:]}" if public_repo and milestone_stream else None} if "milestone" in spec else None,
            "task": report["moving"] if report and owner_view else None,
            "blocker": (report["stuck"] or "None reported") if report and owner_view else None,
            "landed": report.get("landed") if report and owner_view else None,
            "need": report.get("need") if report and owner_view else None,
            "workers": [{"agent": panel_values.choice(task.get("agent"), panel_values.AGENTS), "state": task["status"]} for task in matching] if tasks is not None and (turn or cto) else None,
            "report_state": "not_applicable" if cto else "overdue" if overdue else "unknown" if at == "unknown" else "none" if at is None else "reported",
            "last_report_at": at if at != "unknown" else None,
            "context_percent": context_percent,
            "pull_requests": pr_links if pr_links or (pr_read_complete and (turn or cto)) else None,
            "pull_requests_complete": pr_read_complete and bool(turn or cto),
        })
    rows.sort(key=lambda row: (not row["attention"], row["name"].casefold()))
    return JSONResponse(
        {"schema_version": "coordinator-status.v1", "registry_available": roster is not None,
         "reporting_policy_available": policy_available, "coordinators": rows},
        headers=panel_values.snapshot_headers(
            snapshot_age, _COORDINATOR_STALE_AFTER_S, unavailable=not policy_available or leases is None,
        ),
    )


def _store(ctx: MonitorContext) -> SessionStreamStore:
    db_path = ctx.roots.session_streams_db_path
    if db_path is None or not db_path.is_file():
        raise FileNotFoundError("session-stream database is unavailable")
    store = ctx.stores.session_streams_store
    if store is None:
        raise FileNotFoundError("session-stream database is unavailable")
    return store


def _valid_stream_id(stream_id: str) -> str:
    try:
        return validate_stream_id(stream_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# A holder's identity in its lease envelope. Monitor never serves the envelope's random lease_id; these are
# withheld too, as defense in depth, like the epics lease projection (machinery-infra#1659).
_HOLDER_IDENTITY_FIELDS = ("session_id", "holder_instance_id", "holder_process_id")
# The holder labels that stay public pass the epics API's token rule.
_HOLDER_LABEL_FIELDS = ("holder_agent", "holder_harness")


def _public_status(status: dict[str, Any]) -> dict[str, Any]:
    """Withhold the holder's identity and project its labels through the epics token rule.

    ``reason`` quotes the holder's labels, so it is withheld whenever a label is.
    """
    public = {key: value for key, value in status.items() if key not in _HOLDER_IDENTITY_FIELDS}
    for field in _HOLDER_LABEL_FIELDS:
        if public[field] is not None:
            public[field] = _response_token(public[field])
    if any(public[field] != status[field] for field in _HOLDER_LABEL_FIELDS):
        public["reason"] = "[redacted]"
    return public


def _public_entry(entry: Any) -> dict[str, Any]:
    """The epics API's safe entry projection, without the writer's session id."""
    return {**_safe_entry(entry_as_dict(entry)), "session_id": "[redacted]"}


def _store_health(ctx: MonitorContext) -> dict[str, Any]:
    """Return store reachability and migration versions without its path."""
    connection = None
    try:
        if (
            ctx.stores.session_streams_database is None
            or ctx.roots.session_streams_db_path is None
            or not ctx.roots.session_streams_db_path.is_file()
        ):
            return {"reachable": False, "schema_versions": []}
        connection = ctx.stores.session_streams_database.connect(read_only=True)
        versions = [
            int(row[0])
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        return {"reachable": True, "schema_versions": versions}
    except Exception:
        # The probe failed, so reachability is unknown, not disproven.
        return {"reachable": None, "schema_versions": []}
    finally:
        if connection is not None:
            connection.close()


@router.get("/v1/health")
def session_streams_health(ctx: MonitorContext = Depends(get_ctx)) -> dict[str, Any]:
    """Liveness for the session-streams monitor surface (no cutover)."""
    root = ctx.roots.live_repo_root
    store = _store_health(ctx)
    return {
        # A store probe that failed leaves health unknown rather than healthy.
        "ok": None if store["reachable"] is None else True,
        "repo": build_repository_identity(root),
        "store": store,
        "cutover": "operator-gated",
    }


@router.get("/v1/status/{stream_id:path}")
def session_stream_status(
    stream_id: str,
    ctx: MonitorContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Handoff/lease diagnosis for one stream (read-only; no claim)."""
    stream_id = _valid_stream_id(stream_id)
    try:
        status = diagnose_handoff(_store(ctx), stream_id)
    except (NotFoundError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover - defensive API boundary
        raise HTTPException(status_code=500, detail="status_failed") from exc
    return _public_status(status.as_dict())


@router.get("/v1/digest/{stream_id:path}")
def session_stream_digest(
    stream_id: str,
    limit: int = Query(default=20, ge=0, le=500),
    ctx: MonitorContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Pinned entries plus last N non-pinned entries (bounded), through the epics API's safe entry projection."""
    stream_id = _valid_stream_id(stream_id)
    try:
        digest = _store(ctx).load_digest(stream_id, limit=limit)
    except (NotFoundError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=500, detail="digest_failed") from exc
    return {
        "stream_id": stream_id,
        "limit": limit,
        "pinned": [_public_entry(e) for e in digest.pinned],
        "recent": [_public_entry(e) for e in digest.recent],
        "pinned_count": len(digest.pinned),
        "recent_count": len(digest.recent),
    }


@router.get("/v1/plane-continuity")
def plane_continuity_bundle(ctx: MonitorContext = Depends(get_ctx)) -> dict[str, Any]:
    """One-shot continuity board: health plus the plane-status pointer.

    Does not mutate streams or flip message-plane defaults.
    """
    health = session_streams_health(ctx=ctx)
    return {
        "session_streams": health,
        "message_plane": {
            "status_path": "/api/comms/v1/plane-status",
            "default_cutover": "off — operator-gated",
        },
        "cutover": "operator-gated",
    }
