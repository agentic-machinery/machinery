"""Sol PR-K: read-only Monitor surfaces for session streams.

Exposes stream health, status and digest without any cutover mutation. The
markdown-handoff mirror (dual-write status and projection drift) was retired in
#512: a lane's handoff content is its DB note.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS
from lu_machinery.agent_runtime.codex_accounts import CODEX_ACCOUNT_ALIASES, CODEX_ACCOUNT_LABELS
from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.control_plane.cto_report import _CONTEXT_MAX_AGE_S
from lu_machinery.dispatcher import store as task_store
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.fleet_comms.artifacts import ArtifactStore, ArtifactStoreError
from lu_machinery.fleet_comms.efficiency_metrics import load_fleet_seat_roster
from lu_machinery.lib.session_record import read_record as read_session_record
from lu_machinery.orchestration.dispatch_admission import WRITE_CAPABLE_MODES, orchestrator_stream
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES
from lu_machinery.secret_redactor import redact_text
from lu_machinery.session_streams.handoff import diagnose_handoff
from lu_machinery.session_streams.model import entry_as_dict, validate_stream_id
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS, NotFoundError, SessionStreamStore
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import reader as telemetry_reader

from . import config as api_config
from . import panel_values
from .delegate_router import _authoritative_task_repository, active_snapshot, recent_snapshot
from .epics_router import _response_token, _safe_entry
from .fleet_router import _plane_root, _read_connection, _seat_streams
from .git_hygiene_router import confirmed_public_by_key, registry_public, stored_pull_requests
from .journal_router import stored_owner_waits
from .model_stats_rows import tokens as _usage_tokens
from .monitor_context import MonitorContext, get_ctx
from .opsec_scan import scan_text
from .repository_authority import build_repository_identity
from .runtime_router import _routing_work_description, local_body_read_access_refusal

router = APIRouter(tags=["session-streams"])

_REPORT_FIELDS = {"landed", "moving", "stuck", "need"}
_TEXT_LINK_OR_PATH = re.compile(r"[/\\%@]|\b[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}\b")
_CONTROL_ID = re.compile(r"\b(?:[a-f0-9]{32,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b", re.IGNORECASE)
_SHA40, _PR_REF = re.compile(r"^[0-9a-f]{40}$"), re.compile(r"^(?:([\w.-]+/[\w.-]+))?#([1-9][0-9]*)$", re.ASCII)
_ACTIVE_STATES, _FAILED_JOB_STATUSES = {"spawning", "running"}, RELEASED_TASK_STATUSES - {"done", "dry_run"}
_WORKER_ROLES = frozenset({"implementer", "reviewer", "quality", "researcher", "orchestrator", "author", "driver", "recon"})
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
    if isinstance(stored := snapshot.get("coordinator_active"), list):
        return {r["task_id"]: r for r in stored if isinstance(r, dict) and isinstance(r.get("task_id"), str) and r.get("status") in _ACTIVE_STATES}, age
    tasks = {}
    try:
        for row in snapshot["tasks"]:
            record = task_store.read(row["task_id"], row["run_nonce"], tasks_root=ctx.roots.resolved_tasks_dir)
            if record and record.get("status") in _ACTIVE_STATES and record.get("task_id") == row["task_id"]:
                tasks[row["task_id"]] = record
    except (OSError, ValueError, KeyError):
        return None, None
    return tasks, age


def _stored_inventory(ctx: MonitorContext, *, wake: bool = False) -> tuple[list[dict[str, Any]] | None, bool, int, list[dict[str, Any]], bool]:
    reading = recent_snapshot(ctx).read_stored(wake=wake)
    inv = reading[0].get("coordinator_inventory") if reading and reading[1] <= 180.0 and isinstance(reading[0], dict) else None
    return ([r for r in inv["records"] if isinstance(r, dict)], not bool(inv.get("incomplete")), int(inv.get("unreadable") or 0), [e for e in inv.get("landed_prs") or () if isinstance(e, dict)], bool(inv.get("landed_coverage_ok"))) if isinstance(inv, dict) and isinstance(inv.get("records"), list) else (None, False, 0, [], False)


def _stored_task_lookup(ctx: MonitorContext, task_id: str, nonce: str | None = None) -> dict[str, Any] | None:
    act = active_snapshot(ctx).read_stored()
    active_recs: list[dict[str, Any]] = act[0]["coordinator_active"] if act and isinstance(act[0], dict) and isinstance(act[0].get("coordinator_active"), list) else []
    return next((r for s in (active_recs, _stored_inventory(ctx)[0] or []) for r in s if r.get("task_id") == task_id and (nonce is None or r.get("run_nonce") == nonce)), None)


def _turn_for_lease(ctx: MonitorContext, stream: str, lease: dict[str, Any]) -> dict[str, Any] | None:
    task_id, nonce = lease.get("holder_task_id"), lease.get("holder_instance_id")
    if not isinstance(task_id, str) or not isinstance(nonce, str):
        return None
    try:
        turn = _stored_task_lookup(ctx, task_id, nonce) or task_store.read(task_id, nonce, tasks_root=ctx.roots.resolved_tasks_dir)
        return turn if (turn and turn.get("task_id") == task_id and turn.get("run_nonce") == nonce
                        and isinstance(turn.get("status"), str) and orchestrator_stream(turn) == stream) else None
    except (OSError, ValueError):
        return None


def _coordinator_links(ctx: MonitorContext) -> tuple[dict[str, str], list[tuple[dict[str, Any], dict[str, Any]]], bool]:
    pairs = telemetry_reader.confirmed_public_pairs()
    confirmed = dict(pairs) if pairs is not None else dict(confirmed_public_by_key(ctx))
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
            if not task_id or pr.get("state") not in (None, "open", "OPEN"):
                continue
            if not isinstance(task_id, str) or not pr.get("url") or type(pr.get("number")) is not int:
                complete = False
                continue
            task = _stored_task_lookup(ctx, task_id)
            if task is None:
                try:
                    task = task_store.read(task_id, missing_ok=True, tasks_root=ctx.roots.resolved_tasks_dir)
                except (OSError, ValueError):
                    complete = False
                    continue
            if task and task.get("task_id") == task_id:
                prs.append((task, {
                    "name": f"PR #{pr['number']}", "url": pr["url"], "ci": pr.get("ci"), "review": pr.get("review"),
                    "queue": pr.get("queue"), "created_at": panel_values.timestamp(pr.get("created_at")),
                    "head_branch": pr.get("head_branch") or pr.get("headRefName") or pr.get("_head_branch"), "_dedupe": (slug.lower(), pr["number"]),
                }))
    return confirmed, prs, complete and seen == expected


def _live_lease(lease: dict[str, Any], now: datetime) -> bool:
    expires = panel_values.parse_iso_datetime(lease.get("expires_at"))
    return lease.get("state") == "active" and expires is not None and expires > now


def _account_label(rec: Mapping[str, Any] | None) -> str | None:
    a = rec.get("agent") if isinstance(rec, Mapping) else None
    return (panel_values.choice(CODEX_ACCOUNT_ALIASES.get(r, r) if isinstance(r := rec.get("codex_account"), str) else None, CODEX_ACCOUNT_LABELS) if a == "codex" and isinstance(rec, Mapping)
            else panel_values.choice(rec.get("claude_account"), {"a", "b"}) if a == "claude" and isinstance(rec, Mapping) else panel_values.choice(rec.get("agy_account"), AGY_ACCOUNT_LABELS) if a in {"agy", "gemini"} and isinstance(rec, Mapping) else None)


def _public_check(rec: Mapping[str, Any], slugs: set[str]) -> tuple[bool, str | None]:
    opts, t = (raw_o if isinstance(raw_o := rec.get("options"), Mapping) else {}), telemetry_emit.ticket_reference(rec.get("ticket"))
    t_pub = t if t and t != "none" and t.partition("#")[0].lower() in slugs else None
    pub = rec.get("record_visibility") != telemetry_emit.PRIVATE and rec.get("data_class") is None and opts.get("data_class") is None and rec.get("ticket_source_private") is not True and (t in (None, "none") or t_pub is not None) and bool((c := _authoritative_task_repository(dict(rec))) and c.lower() in slugs)
    return pub, t_pub if pub else None


def _job_summary(rec: Mapping[str, Any], slugs: set[str], monitor: api_config.MonitorProjects | None) -> dict[str, Any]:
    pub, ticket = _public_check(rec, slugs)
    is_rev, mode, r_role = review_typed(dict(rec)), rec.get("mode"), panel_values.choice(rec.get("research_role"), _WORKER_ROLES)
    write, proj = mode in WRITE_CAPABLE_MODES, (monitor.named[rk].name if pub and monitor and monitor.reason is None and isinstance(rk := rec.get("repo"), str) and rk not in monitor.hidden and rk in monitor.named else None)
    return {"agent": panel_values.choice(rec.get("agent"), panel_values.AGENTS), "state": rec.get("status"),
            "job": _routing_work_description(kind="review" if is_rev else "write" if write else "read_only", role=r_role, project_name=proj, ticket=ticket,
                                             profile=panel_values.choice(rec.get("review_profile"), {"code", "infra", "ukrainian", "docs", "curriculum", "security"}) if is_rev else None,
                                             risk=panel_values.choice(rec.get("review_risk"), {"low", "medium", "high", "critical"}) if is_rev else None),
            "model": panel_values.model(rec.get("resolved_model") or rec.get("observed_model") or rec.get("model")), "account": _account_label(rec),
            "ticket": ticket, "role": "reviewer" if is_rev else r_role or ("worker" if write else "read_only" if mode == "read-only" else "unknown")}


def _resolve_owner(task: Mapping[str, Any], by_id: dict[tuple[str, str], dict[str, Any]], *, ctx: MonitorContext | None = None) -> tuple[str, str | None, tuple[str, str] | None, int]:
    if "orchestrator" in task:
        return "none", None, None, 0
    if not task.get("parent_task_id"):
        return ("unknown" if (task.get("parent_run_nonce") is not None or task.get("parent_stream") is not None or task.get("initiator") == "claude-cto") else "none"), None, None, 0
    curr: Mapping[str, Any] = task
    visited = {(tid, tn)} if isinstance(tid := task.get("task_id"), str) and isinstance(tn := task.get("run_nonce"), str) else set()
    seen_streams: set[str] = set()
    for depth in range(1, 9):
        cid, cnonce, cstream = curr.get("parent_task_id"), curr.get("parent_run_nonce"), curr.get("parent_stream")
        if not isinstance(cid, str) or not cid or not isinstance(cnonce, str) or not cnonce or (cid, cnonce) in visited or (cstream is not None and (not isinstance(cstream, str) or not cstream)):
            return "unknown", None, None, 0
        seen_streams.update((cstream,) if isinstance(cstream, str) else ())
        key = (cid, cnonce)
        visited.add(key)
        if (parent := by_id.get(key)) is None and ctx is not None:
            try:
                loaded = task_store.read(cid, cnonce, missing_ok=True, tasks_root=ctx.roots.resolved_tasks_dir)
                parent = by_id.setdefault(key, loaded) if loaded and loaded.get("task_id") == cid and loaded.get("run_nonce") == cnonce else None
            except (OSError, ValueError):
                parent = None
        if parent is None:
            return "unknown", None, None, 0
        if "orchestrator" in parent:
            try:
                ts = orchestrator_stream(parent)
            except ValueError:
                return "unknown", None, None, 0
            return ("stream", ts, key, depth) if ts and curr.get("parent_stream") == ts and seen_streams == {ts} else ("unknown", None, None, 0)
        if not parent.get("parent_task_id"):
            return ("unknown" if (parent.get("parent_run_nonce") is not None or parent.get("parent_stream") is not None or seen_streams or parent.get("initiator") == "claude-cto") else "none"), None, None, 0
        curr = parent
    return "unknown", None, None, 0


def _task_pr_keys(task: Mapping[str, Any]) -> list[tuple[tuple[str, int], str]]:
    raw_refs, fallback = task.get("delivery_prs"), _authoritative_task_repository(dict(task))
    refs: list[Any] = raw_refs if isinstance(raw_refs, list) and raw_refs else ([task["delivery_pr"]] if task.get("delivery_pr") else [])
    out = [((slug.lower(), int(m.group(2))), slug) for raw in refs if isinstance(raw, str) and (m := _PR_REF.fullmatch(raw.strip())) and isinstance(slug := m.group(1) or fallback, str) and slug]
    return out or ([((fallback.lower(), pr_n), fallback)] if type(pr_n := task.get("pr")) is int and pr_n > 0 and isinstance(fallback, str) and fallback else [])


def _coordinator_waits(*, owner_view: bool, cto: bool, stream_ids: list[str], at: str | None, report: dict[str, str] | None, pr_items: list[dict[str, Any]], pr_complete: bool, owner_waits: dict[str, Any] | None) -> tuple[list[dict[str, Any]], str]:
    waits: list[dict[str, Any]] = []
    complete = pr_complete and (cto or at != "unknown")
    if owner_view:
        if owner_waits is None or owner_waits.get("availability") != "available":
            complete = False
        else:
            epics = {int(s[5:]) for s in stream_ids if s.startswith("epic:") and s[5:].isdigit()}
            waits.extend({"on": "owner", "since": panel_values.timestamp(i.get("since")), "source": "owner_wait", "summary": i.get("what"), "ref": None, "url": None} for i in owner_waits.get("items") or ()
                         if isinstance(i, Mapping) and ((cto and i.get("lane") in {"cto", "claude-cto"}) or any(isinstance(b, Mapping) and b.get("number") in epics for b in ((i.get("blocks") or {}).get("public") if isinstance(i.get("blocks"), Mapping) else ()) or ())))
    if report and (wt := report.get("need") or report.get("stuck") or (report["moving"] if re.match(r"^waiting\b", report.get("moving") or "", re.IGNORECASE) else "")):
        low = wt.casefold()
        on = "cto" if re.search(r"\bcto\b", low) else "owner" if re.search(r"\b(owner|operator|user|human|approval|decision)\b", low) else "check" if re.search(r"\b(ci|check|checks|test|tests|review|queue|merge)\b", low) else "other_work" if re.search(r"\b(worker|stream|pr|build|dependency|task|upstream|other)\b", low) else "unknown"
        waits.append({"on": on, "since": at if at and at != "unknown" else None, "source": "report", "summary": wt if owner_view else None, "ref": None, "url": None})
    waits.extend({"on": "check", "since": pr.get("created_at"), "source": "pull_request", "summary": None, "ref": pr["name"], "url": pr["url"]} for pr in pr_items if pr.get("ci") in {"pending", "expected", "failure", "error"} or pr.get("review") in {"pending", "expected", "failure", "error"} or pr.get("queue") is not None)
    return (waits, "waiting" if complete else "partial") if waits else ([], "none" if complete else "unknown")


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


def _build_coordinators_bundle(request: Request, ctx: MonitorContext) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
    now = datetime.now(UTC)
    epoch_min, cutoff_24h = datetime.min.replace(tzinfo=UTC), now - timedelta(hours=24)
    roster = _coordinator_roster()
    tasks, snapshot_age = _coordinator_tasks(ctx)
    repos, open_prs, pr_read_complete = _coordinator_links(ctx)
    owner_view = local_body_read_access_refusal(request) is None
    act_raw = (active_snapshot(ctx).read_stored() or (None,))[0]
    act_inc, act_unr = bool(isinstance(act_raw, dict) and act_raw.get("coordinator_incomplete")), int(act_raw.get("coordinator_unreadable") or 0) if isinstance(act_raw, dict) else 0
    history_records, history_complete, history_unreadable, landed_prs, landed_ok = _stored_inventory(ctx, wake=True)
    by_identity = {(tid, nonce): rec for src in (history_records or (), (tasks or {}).values()) for rec in src
                   if isinstance(tid := rec.get("task_id"), str) and tid and isinstance(nonce := rec.get("run_nonce"), str) and nonce}
    slugs, monitor, owner_waits = {s.lower() for s in repos.values()}, api_config.monitor_projects(), (stored_owner_waits(ctx) if owner_view else None)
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

    stream_entries, malformed_turns = [], 0
    turns_by_stream: dict[str, list[dict[str, Any]]] = {}
    for anchor, spec in [(None, cto_spec), *streams.items()]:
        cto = anchor is None
        choices = [(stream_id, (leases or {}).get(stream_id, {})) for stream_id in spec["stream_ids"]]
        stream, lease = max(choices, key=lambda pair: (
            _live_lease(pair[1], now), pair[1].get("heartbeat_at") or "",
        ))
        is_turn = lease.get("holder_harness") == TURN_HOLDER_HARNESS
        turn = _turn_for_lease(ctx, stream, lease) if stream and is_turn and not cto else None
        if turn and isinstance(turn.get("task_id"), str) and isinstance(turn.get("run_nonce"), str):
            by_identity[(turn["task_id"], turn["run_nonce"])] = turn
        stream_entries.append((anchor, spec, lease, turn))
    for rec in by_identity.values():
        if "orchestrator" in rec:
            try:
                if (ts_id := orchestrator_stream(rec)):
                    turns_by_stream.setdefault(ts_id, []).append(rec)
            except ValueError:
                malformed_turns += 1

    ambig_live, ambig_24h, seen_s, seen_f, known_landed, landed_ts_ok = 0, 0, set(), set(), set(), landed_ok
    live_by_turn: dict[tuple[str, str], list[tuple[dict[str, Any], int]]] = {}
    settled_by_stream: dict[str, list[tuple[dict[str, Any], tuple[str, str] | None, int]]] = {}
    fallback_by_stream: dict[str, list[tuple[dict[str, Any], tuple[str, str] | None]]] = {}
    open_prs_by_stream: dict[str, list[dict[str, Any]]] = {}
    landed_by_stream: dict[str, list[tuple[tuple[str, int], dict[str, Any] | None, tuple[str, str] | None]]] = {}
    for rec in (tasks or {}).values():
        if rec.get("liveness") != "dead" and "orchestrator" not in rec:
            kind, _, tkey, depth = _resolve_owner(rec, by_identity)
            if kind == "unknown":
                ambig_live += 1
            elif tkey and (owner_view or _public_check(rec, slugs)[0]):
                live_by_turn.setdefault(tkey, []).append((rec, depth))
    for rec in history_records or ():
        st, fin, ded = rec.get("status"), panel_values.parse_iso_datetime(rec.get("finished_at")), (str(rec.get("task_id")), str(rec.get("run_nonce")))
        if st in RELEASED_TASK_STATUSES and st != "dry_run" and "orchestrator" not in rec:
            if fin is not None and cutoff_24h <= fin <= now and ded not in seen_s:
                seen_s.add(ded)
                kind, o_stream, tkey, depth = _resolve_owner(rec, by_identity)
                if kind == "unknown":
                    ambig_24h += 1
                elif o_stream and (owner_view or _public_check(rec, slugs)[0]):
                    settled_by_stream.setdefault(o_stream, []).append((rec, tkey, depth))
            if st == "done" and rec.get("worktree_base_ref", "origin/main") in ("origin/main", "main") and isinstance(msha := rec.get("delivery_merge_sha"), str) and _SHA40.fullmatch(msha) and ded not in seen_f and (rec.get("delivery_merged_at") is not None or fin is None or fin >= cutoff_24h):
                seen_f.add(ded)
                _, o_stream, tkey, _ = _resolve_owner(rec, by_identity)
                if o_stream and (owner_view or _public_check(rec, slugs)[0]):
                    fallback_by_stream.setdefault(o_stream, []).append((rec, tkey))
    for pr_task, pr_link in open_prs:
        dk, hb = pr_link.get("_dedupe"), pr_link.get("head_branch")
        if (dk is not None and dk not in {k for k, _ in _task_pr_keys(pr_task)} and not (isinstance(hb, str) and hb and hb in {pr_task.get("publish_branch"), pr_task.get("worktree_branch")})) or (not owner_view and not _public_check(pr_task, slugs)[0]):
            continue
        if (o_stream := _resolve_owner(pr_task, by_identity, ctx=ctx)[1]):
            open_prs_by_stream.setdefault(o_stream, []).append(pr_link)
    try:
        repo_slugs = {k: next(iter(r.slugs), "") for k, r in load_fleet_repos().items()}
    except FleetRepoError:
        repo_slugs = dict(repos)
    for ev in landed_prs:
        m_dt, pr_n, sha_l, rk = panel_values.parse_iso_datetime(ev.get("merged_at")), ev.get("pr"), ev.get("head_sha"), ev.get("repo")
        slug_l = (rk if isinstance(rk, str) and "/" in rk else repo_slugs.get(str(rk), "") or repos.get(str(rk), ""))
        if type(pr_n) is int and pr_n > 0 and slug_l:
            if m_dt is None or m_dt > now:
                landed_ts_ok = False
                continue
            known_landed.add((slug_l.lower(), pr_n))
        if not m_dt or not cutoff_24h <= m_dt <= now or type(pr_n) is not int or pr_n <= 0 or not isinstance(sha_l, str) or not _SHA40.fullmatch(sha_l) or not slug_l:
            continue
        sl_low, pr_key = slug_l.lower(), (slug_l.lower(), pr_n)
        for rec in by_identity.values():
            if rec.get("status") == "done" and "orchestrator" not in rec and (_authoritative_task_repository(rec) or "").lower() == sl_low and (sha_l in {rec.get("head_sha"), rec.get("remote_head_sha")} or pr_key in {k for k, _ in _task_pr_keys(rec)}):
                _, o_stream, tkey, _ = _resolve_owner(rec, by_identity)
                is_pub = sl_low in slugs and ev.get("visibility") == telemetry_emit.PUBLIC and _public_check(rec, slugs)[0]
                if o_stream and (owner_view or is_pub):
                    landed_by_stream.setdefault(o_stream, []).append((pr_key, {"name": f"PR #{pr_n}", "url": f"https://github.com/{slug_l}/pull/{pr_n}", "merged_at": panel_values.isoformat_z(m_dt)} if is_pub else None, tkey))
                break

    pub_vis_ok, rows, details, raw_aliases = (owner_view or bool(slugs)), [], {}, []
    attr_summary = {"complete": tasks is not None and not act_inc and history_records is not None and history_complete and not (act_unr or history_unreadable or malformed_turns or ambig_live or ambig_24h), "unreadable_tasks": act_unr + history_unreadable + malformed_turns, "ambiguous_live_tasks": ambig_live, "ambiguous_24h_tasks": ambig_24h}
    unknown_usage = {"status": "unknown", "complete": False, **dict.fromkeys(("jobs_total", "jobs_with_usage", "jobs_missing_usage", "missing_usage_share", "total_tokens", "fresh_input_tokens", "cached_input_tokens", "output_tokens"))}
    unknown_res = {"status": "unknown", "complete": False, **dict.fromkeys(("finished_jobs", "failed_jobs", "merged_prs_count", "merged_prs", "unverifiable_merged_prs"))}

    for anchor, spec, lease, turn in stream_entries:
        cto, coord_id = anchor is None, "cto" if anchor is None else anchor
        live = _live_lease(lease, now)
        is_turn = lease.get("holder_harness") == TURN_HOLDER_HARNESS
        status = turn.get("status") if turn else None
        expected = cto or "silence_minutes" in spec
        registered = cto or anchor in (roster or {})
        state, liveness, attention_reason = "unknown", "unknown", None
        if cto and cto_stream is not None and leases is not None:
            state = "running" if live and not is_turn else "missing"
            liveness = "alive" if state == "running" else "not_applicable"
        elif status in RELEASED_TASK_STATUSES:
            state = "finished" if status == "done" else "missing"
            liveness = "not_applicable"
        elif live and not is_turn:
            state = "running"
        elif live and turn and status in _ACTIVE_STATES and tasks is not None:
            active_turn = tasks.get(turn["task_id"], {})
            if active_turn.get("run_nonce") == turn["run_nonce"]:
                obs = active_turn.get("liveness")
                state, liveness, attention_reason = ("missing", "dead", "supervisor_dead") if obs == "dead" else ("unknown", "unknown", None) if obs == "unknown" else ("running", "alive" if obs == "alive" else "unknown", None)
        elif registered and leases is not None and not live and (
            lease.get("state") in {None, "released", "expired"}
            or panel_values.parse_iso_datetime(lease.get("expires_at")) is not None
        ):
            state = "missing"
            liveness = "not_applicable"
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
        attention_reason = attention_reason or (("missing" if state == "missing" else "report_overdue" if overdue else None) if expected else None)
        turn_vis = owner_view or (turn is not None and _public_check(turn, slugs)[0])
        s_turns = sorted((t for sid in spec["stream_ids"] if sid for t in turns_by_stream.get(sid, ())), key=lambda r: panel_values.parse_iso_datetime(r.get("started_at")) or epoch_min)
        cur_key = (turn["task_id"], turn["run_nonce"]) if turn else None
        later = [t for t in s_turns if (t.get("task_id"), t.get("run_nonce")) != cur_key and (panel_values.parse_iso_datetime(t.get("started_at")) or epoch_min) > (panel_values.parse_iso_datetime(turn.get("started_at")) or epoch_min)] if turn and turn_vis else []
        succ_vis = bool(later) and (owner_view or _public_check(later[0], slugs)[0])
        succ_at, has_succ = (panel_values.timestamp(later[0].get("started_at")) if succ_vis else None), (succ_vis or lease.get("session_state") == "rolling" or (turn_vis and turn is not None and isinstance(r := turn.get("orchestrator_handoff_receipt"), Mapping) and r.get("outcome") == "handoff"))
        roster_state = "unreadable" if leases is None or tasks is None or state == "unknown" else "assigned" if state in {"running", "waiting"} else "succeeded_by" if has_succ else "ended" if (state == "finished" or turn is not None or lease.get("state") in {"released", "expired"}) else "resting"
        worker_rows = [{**_job_summary(w, slugs, monitor), "depth": depth, "running_s": round((now - sd).total_seconds(), 1) if (sd := panel_values.parse_iso_datetime(w.get("started_at"))) and sd <= now else None} for w, depth in (live_by_turn.get(cur_key, []) if cur_key else [])]
        pr_deduped = list({item.get("_dedupe") or item.get("url"): item for item in ([] if cto else [i for sid in spec["stream_ids"] if sid for i in open_prs_by_stream.get(sid, ())])}.values())
        pr_links, pr_complete, hist_avail = [{"name": i["name"], "url": i["url"]} for i in pr_deduped], pr_read_complete and (bool(turn or cto) or (history_records is not None and history_complete)), history_records is not None and pub_vis_ok
        hist_complete, fin_cnt, fail_cnt, with_u, miss_u, fresh_in, cached_in, out_tok, unv_m = hist_avail and history_complete and not (history_unreadable or ambig_24h), 0, 0, 0, 0, 0, 0, 0, 0
        merged_map: dict[tuple[str, int], dict[str, Any] | None] = {}
        unv_prs: set[tuple[str, int]] = set()
        job_rows: list[dict[str, Any]] = []
        turn_stats: dict[tuple[str, str], dict[str, int]] = {}
        if hist_avail:
            for pr_key, m_link, tkey in ([] if cto else [e for sid in spec["stream_ids"] if sid for e in landed_by_stream.get(sid, ())]):
                if pr_key not in merged_map:
                    merged_map[pr_key] = m_link
                    if tkey is not None:
                        turn_stats.setdefault(tkey, {"finished": 0, "failed": 0, "merged": 0})["merged"] += 1
            for rec, tkey in ([] if cto else [e for sid in spec["stream_ids"] if sid for e in fallback_by_stream.get(sid, ())]):
                pub_rec, m_dt = _public_check(rec, slugs)[0], panel_values.parse_iso_datetime(rec.get("delivery_merged_at"))
                for pr_key, sl_full in _task_pr_keys(rec):
                    if pr_key in merged_map or pr_key in known_landed or (not owner_view and not (pub_rec and pr_key[0] in slugs)):
                        continue
                    if m_dt is None or m_dt > now:
                        unv_prs.add(pr_key)
                    elif cutoff_24h <= m_dt <= now:
                        merged_map[pr_key] = {"name": f"PR #{pr_key[1]}", "url": f"https://github.com/{sl_full}/pull/{pr_key[1]}", "merged_at": panel_values.isoformat_z(m_dt)} if (pub_rec and pr_key[0] in slugs) else None
                        if tkey is not None:
                            turn_stats.setdefault(tkey, {"finished": 0, "failed": 0, "merged": 0})["merged"] += 1
            unv_m = len(unv_prs)
            for rec, tkey, depth in sorted([] if cto else [e for sid in spec["stream_ids"] if sid for e in settled_by_stream.get(sid, ())], key=lambda e: panel_values.parse_iso_datetime(e[0].get("finished_at")) or epoch_min, reverse=True):
                if (st := rec.get("status")) not in ("done", *_FAILED_JOB_STATUSES):
                    continue
                fin_cnt, fail_cnt = fin_cnt + (st == "done"), fail_cnt + (st != "done")
                if tkey is not None:
                    turn_stats.setdefault(tkey, {"finished": 0, "failed": 0, "merged": 0})["finished" if st == "done" else "failed"] += 1
                counts, u_ok = _usage_tokens(u := rec.get("usage"))
                if not u_ok and isinstance(u, Mapping) and not any(k in u for k in ("cache_read_input_tokens", "cached_input_tokens", "cache_read_tokens", "cache")) and type(inp := u.get("input_tokens")) is int and type(out := u.get("output_tokens")) is int and inp >= 0 and out >= 0:
                    counts, u_ok = (inp, 0, out), True
                with_u, miss_u, fresh_in, cached_in, out_tok = with_u + u_ok, miss_u + (not u_ok), fresh_in + counts[0], cached_in + counts[1], out_tok + counts[2]
                first_pr = next(({"name": ml["name"], "url": ml["url"]} for pr_key, _ in _task_pr_keys(rec) if isinstance(ml := merged_map.get(pr_key), dict)), None)
                if len(job_rows) < 100:
                    job_rows.append({**_job_summary(rec, slugs, monitor), "depth": depth, "delivery_pr": first_pr, "started_at": panel_values.timestamp(rec.get("started_at")), "finished_at": panel_values.timestamp(rec.get("finished_at")), "duration_s": panel_values.number(rec.get("duration_s")), "tokens_total": sum(counts) if u_ok else None, "usage_known": u_ok, "from_current_turn": (tkey == cur_key) if cur_key is not None else cto})
        j_tot, has_tok, u_comp, res_comp = fin_cnt + fail_cnt, (with_u > 0 or fin_cnt + fail_cnt == 0), hist_complete and miss_u == 0, hist_complete and landed_ts_ok and unv_m == 0
        usage_24h = {"status": "ok" if u_comp else "partial", "complete": u_comp, "jobs_total": j_tot, "jobs_with_usage": with_u, "jobs_missing_usage": miss_u, "missing_usage_share": round(miss_u / j_tot, 4) if j_tot > 0 else None, "total_tokens": (fresh_in + cached_in + out_tok) if has_tok else None, "fresh_input_tokens": fresh_in if has_tok else None, "cached_input_tokens": cached_in if has_tok else None, "output_tokens": out_tok if has_tok else None} if hist_avail else dict(unknown_usage)
        results_24h = {"status": "ok" if res_comp else "partial", "complete": res_comp, "finished_jobs": fin_cnt, "failed_jobs": fail_cnt, "merged_prs_count": len(merged_map), "merged_prs": [v for v in merged_map.values() if v], "unverifiable_merged_prs": unv_m} if hist_avail else dict(unknown_res)
        waits, waits_state = _coordinator_waits(owner_view=owner_view, cto=cto, stream_ids=[s for s in spec["stream_ids"] if isinstance(s, str)], at=at if turn_vis else None, report=report, pr_items=pr_deduped, pr_complete=pr_complete, owner_waits=owner_waits)
        repository = spec.get("repository")
        public_repo = repos.get(repository) if isinstance(repository, str) else None
        milestone_stream = spec.get("milestone_stream", anchor)
        context_session = turn.get("provider_session_id") if turn else lease.get("session_id") if state == "running" else None
        session_model, context_percent = _context_for_session(ctx, context_session, now)
        m_url, t_tkt, w_vis = (f"https://github.com/{public_repo}/issues/{milestone_stream[5:]}" if public_repo and milestone_stream else None), (_public_check(turn, slugs)[1] if turn else None), tasks is not None and (turn is not None or cto) and pub_vis_ok
        t_sd, t_to = (panel_values.parse_iso_datetime(turn.get("started_at")), panel_values.number(turn.get("hard_timeout"))) if turn and turn_vis else (None, None)
        row = {
            "id": coord_id,
            "name": spec["name"],
            "coordinator": panel_values.choice(lease.get("holder_agent"), panel_values.AGENTS) if live or turn else None,
            "model": panel_values.model(turn.get("resolved_model") or turn.get("observed_model") or turn.get("model")) if turn else session_model,
            "account": _account_label(turn) if turn_vis else None, "started_at": panel_values.timestamp(turn.get("started_at")) if turn and turn_vis else None, "planned_end_at": panel_values.isoformat_z(t_sd + timedelta(seconds=float(t_to))) if t_sd and t_to and t_to > 0 else None, "last_output_at": panel_values.timestamp(turn.get("last_output_at")) if turn and turn_vis else None,
            "goal": {"title": spec.get("milestone") or spec["name"], "ticket": t_tkt or (f"{public_repo}#{milestone_stream[5:]}" if public_repo and milestone_stream else None), "url": (f"https://github.com/{t_tkt.partition('#')[0]}/issues/{t_tkt.partition('#')[2]}" if t_tkt else None) or m_url},
            "state": state,
            "roster_state": roster_state, "liveness": liveness,
            "attention": expected and (state == "missing" or overdue),
            "attention_reason": attention_reason, "succeeded_by_started_at": succ_at,
            "milestone": {"name": spec["milestone"], "url": m_url} if "milestone" in spec else None,
            "task": report["moving"] if report and owner_view else None,
            "blocker": (report["stuck"] or "None reported") if report and owner_view else None,
            "landed": report.get("landed") if report and owner_view else None,
            "need": report.get("need") if report and owner_view else None,
            "workers": worker_rows if w_vis else None, "workers_complete": w_vis and not act_inc and ambig_live == 0,
            "report_state": "not_applicable" if cto else "overdue" if overdue else "unknown" if at == "unknown" else "none" if at is None else "reported",
            "last_report_at": at if at != "unknown" and turn_vis else None,
            "context_percent": context_percent,
            "pull_requests": pr_links if pr_links or pr_complete else None, "pull_requests_complete": pr_complete, "waits": waits, "waits_state": waits_state, "results_24h": results_24h, "usage_24h": usage_24h,
        }
        rows.append(row)
        turn_history = []
        for idx, t in enumerate(s_turns if hist_avail else ()):
            tkey, (t_pub, t_ticket) = (str(t.get("task_id")), str(t.get("run_nonce"))), _public_check(t, slugs)
            is_curr = cur_key == tkey
            if (not is_curr and (panel_values.parse_iso_datetime(t.get("finished_at")) or panel_values.parse_iso_datetime(t.get("started_at")) or epoch_min) < cutoff_24h) or (not owner_view and not t_pub):
                continue
            nxt, ts, sd, to = (s_turns[idx + 1] if idx + 1 < len(s_turns) else None), turn_stats.get(tkey, {"finished": 0, "failed": 0, "merged": 0}), panel_values.parse_iso_datetime(t.get("started_at")), panel_values.number(t.get("hard_timeout"))
            nxt_vis = nxt if (nxt is not None and (owner_view or _public_check(nxt, slugs)[0])) else None
            turn_history.append({"current": is_curr, "agent": panel_values.choice(t.get("agent"), panel_values.AGENTS), "account": _account_label(t), "model": panel_values.model(t.get("resolved_model") or t.get("observed_model") or t.get("model")), "state": state if is_curr else ("finished" if t.get("status") == "done" else "missing" if t.get("status") in RELEASED_TASK_STATUSES else "unknown"), "roster_state": roster_state if is_curr else ("succeeded_by" if nxt_vis else "ended" if t.get("status") in RELEASED_TASK_STATUSES else "unreadable"), "liveness": liveness if is_curr else "not_applicable", "started_at": panel_values.timestamp(t.get("started_at")), "planned_end_at": panel_values.isoformat_z(sd + timedelta(seconds=float(to))) if sd and to and to > 0 else None, "finished_at": panel_values.timestamp(t.get("finished_at")), "last_output_at": panel_values.timestamp(t.get("last_output_at")), "running_s": round((now - sd).total_seconds(), 1) if is_curr and state in {"running", "waiting"} and sd and sd <= now else panel_values.number(t.get("duration_s")), "ticket": t_ticket, "succeeded_by_started_at": panel_values.timestamp(nxt_vis.get("started_at")) if nxt_vis else None, "jobs_finished": ts["finished"], "jobs_failed": ts["failed"], "merged_prs_count": ts["merged"], "live_workers_count": len(live_by_turn.get(tkey, ()))})
        details[coord_id] = {"schema_version": "coordinator-detail.v1", "audience": "owner" if owner_view else "public", "registry_available": roster is not None, "reporting_policy_available": policy_available, "coordinator": row, "team": row["workers"], "turns": list(reversed(turn_history))[:50] if hist_avail else None, "history_24h": {"window_hours": 24, **results_24h, "jobs": job_rows if hist_avail else None, "usage": usage_24h}, "attribution_summary": attr_summary}
        raw_aliases.append((coord_id, [sid for sid in spec["stream_ids"] if isinstance(sid, str) and sid != coord_id]))

    aliases = {sid: cid for cid, sids in raw_aliases for sid in sids if sid not in details}
    rows.sort(key=lambda row: (not row["attention"], row["name"].casefold()))
    roster_payload = {"schema_version": "coordinator-status.v1", "audience": "owner" if owner_view else "public", "registry_available": roster is not None, "reporting_policy_available": policy_available, "attribution_summary": attr_summary, "coordinators": rows}
    headers = panel_values.snapshot_headers(snapshot_age, _COORDINATOR_STALE_AFTER_S, unavailable=not policy_available or leases is None)
    return roster_payload, details, aliases, headers


@router.get("/v1/coordinators")
def coordinator_status(request: Request, ctx: MonitorContext = Depends(get_ctx), view: Literal["details"] | None = Query(default=None)) -> JSONResponse:
    """Project coordinator observations without serving task identities or Fleet message bodies."""
    roster_payload, details, aliases, headers = _build_coordinators_bundle(request, ctx)
    body = {"schema_version": "coordinator-details.v1", "audience": roster_payload["audience"], "details": details, "aliases": aliases} if view == "details" else roster_payload
    return JSONResponse(body, headers=headers)


@router.get("/v1/coordinators/{coordinator_id}")
def coordinator_detail(coordinator_id: str, request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Project one coordinator's current team, turn history and 24h work without task identities."""
    canonical = "cto" if coordinator_id == "cto" else (_valid_stream_id(coordinator_id) if coordinator_id.startswith("epic:") else (_ for _ in ()).throw(HTTPException(status_code=400, detail="invalid coordinator id")))
    _roster, details, aliases, headers = _build_coordinators_bundle(request, ctx)
    if (payload := details.get(canonical) or details.get(aliases.get(canonical, ""))) is None:
        raise HTTPException(status_code=404, detail="coordinator not found")
    return JSONResponse(payload, headers=headers)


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
