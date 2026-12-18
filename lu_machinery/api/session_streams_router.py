"""Sol PR-K: read-only Monitor surfaces for session streams.

Exposes stream health, status and digest without any cutover mutation. The
markdown-handoff mirror (dual-write status and projection drift) was retired in
#512: a lane's handoff content is its DB note.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.control_plane.cto_report import _CONTEXT_MAX_AGE_S
from lu_machinery.dispatcher import store as task_store
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.fleet_comms.artifacts import ArtifactStore, ArtifactStoreError
from lu_machinery.fleet_comms.efficiency_metrics import load_fleet_seat_roster
from lu_machinery.lib.session_record import read_record as read_session_record
from lu_machinery.orchestration.coordinator_handoff import turn_context_percent
from lu_machinery.orchestration.dispatch_admission import (
    WRITE_CAPABLE_MODES,
    is_unspawned_terminal_record,
    orchestrator_stream,
)
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES
from lu_machinery.secret_redactor import redact_text
from lu_machinery.session_streams.handoff import diagnose_handoff
from lu_machinery.session_streams.model import entry_as_dict, validate_stream_id
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS, NotFoundError, SessionStreamStore
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import reader as telemetry_reader

from . import panel_values
from .delegate_router import _authoritative_task_repository, active_snapshot, recent_snapshot
from .epics_router import _response_token, _safe_entry
from .fleet_router import _plane_root, _read_connection, _seat_streams
from .git_hygiene_router import confirmed_public_by_key, registry_public, stored_pull_requests
from .journal_router import stored_owner_waits
from .monitor_context import MonitorContext, get_ctx
from .opsec_scan import scan_text
from .repository_authority import build_repository_identity
from .runtime_router import local_body_read_access_refusal, local_body_read_refusal_response

router = APIRouter(tags=["session-streams"])

_REPORT_FIELDS = {"landed", "moving", "stuck", "need"}
_TEXT_LINK_OR_PATH = re.compile(r"[/\\%@]|\b[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}\b")
_CONTROL_ID = re.compile(r"\b(?:[a-f0-9]{32,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b", re.IGNORECASE)
_ACTIVE_STATES = {"spawning", "running"}
_COORDINATOR_STALE_AFTER_S = 60.0
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_PR_REF = re.compile(r"^(?:([\w.-]+/[\w.-]+))?#([1-9][0-9]*)$", re.ASCII)
_FAILED_JOB_STATUSES = RELEASED_TASK_STATUSES - {"done", "dry_run"}
_WORKER_ROLES = frozenset({"implementer", "reviewer", "quality", "researcher", "orchestrator", "author", "driver", "recon"})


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
    if reading is None:
        return None, None
    snapshot, age = reading
    if isinstance(stored := snapshot.get("coordinator_active"), list):
        return (None, age) if age > _COORDINATOR_STALE_AFTER_S else ({r["task_id"]: r for r in stored if isinstance(r, dict) and isinstance(r.get("task_id"), str) and isinstance(st := r.get("status"), str) and st in _ACTIVE_STATES}, age)
    if snapshot.get("live_by_repository") is None:
        return None, None
    if age > _COORDINATOR_STALE_AFTER_S:
        return None, age
    tasks = {}
    try:
        for row in snapshot["tasks"]:
            record = task_store.read(row["task_id"], row["run_nonce"], tasks_root=ctx.roots.resolved_tasks_dir)
            if record and isinstance(st := record.get("status"), str) and st in _ACTIVE_STATES and record.get("task_id") == row["task_id"]:
                tasks[row["task_id"]] = record
    except (OSError, ValueError, KeyError):
        return None, None
    return tasks, age


def _stored_inventory(ctx: MonitorContext, *, wake: bool = False) -> tuple[list[dict[str, Any]] | None, bool, int]:
    reading = recent_snapshot(ctx).read_stored(wake=wake)
    inv = reading[0].get("coordinator_inventory") if reading and reading[1] <= 180.0 and isinstance(reading[0], dict) else None
    return ([r for r in inv["records"] if isinstance(r, dict)], not bool(inv.get("incomplete")), int(inv.get("unreadable") or 0)) if isinstance(inv, dict) and isinstance(inv.get("records"), list) else (None, False, 0)


def _stored_task_candidates(ctx: MonitorContext, task_id: str, nonce: str | None = None) -> list[dict[str, Any]]:
    act = active_snapshot(ctx).read_stored()
    sources = (act[0]["coordinator_active"] if act and isinstance(act[0], dict) and isinstance(act[0].get("coordinator_active"), list) else (), _stored_inventory(ctx)[0] or ())
    return [r for src in sources for r in src if r.get("task_id") == task_id and (nonce is None or r.get("run_nonce") == nonce)]


def _stored_task_lookup(ctx: MonitorContext, task_id: str, nonce: str | None = None) -> dict[str, Any] | None:
    return next(iter(_stored_task_candidates(ctx, task_id, nonce)), None)


def _pr_task_eligible(task: Mapping[str, Any]) -> bool:
    return (task.get("mode") != "read-only" and not review_typed(dict(task))
            and not is_unspawned_terminal_record(task) and not task.get("never_started_reason")
            and isinstance(task.get("run_nonce"), str) and bool(task.get("run_nonce")))


def _pr_delivery_matches_task(task: Mapping[str, Any], dk: tuple[str, int]) -> bool:
    repo = _authoritative_task_repository(dict(task))
    return (_pr_task_eligible(task)
            and (repo is None or repo.lower() == dk[0])
            and dk in {k for k, _ in _delivery_pr_keys(task)})


def _pr_branch_matches_task(task: Mapping[str, Any], dk: tuple[str, int], hb: object) -> bool:
    repo = _authoritative_task_repository(dict(task))
    return (_pr_task_eligible(task)
            and repo is not None and repo.lower() == dk[0]
            and isinstance(hb, str) and bool(hb)
            and hb in {task.get("publish_branch"), task.get("worktree_branch")})


def _pr_matches_task(task: Mapping[str, Any], dk: tuple[str, int], hb: object) -> bool:
    return _pr_delivery_matches_task(task, dk) or _pr_branch_matches_task(task, dk, hb)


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
    confirmed = dict(pairs) if (pairs := telemetry_reader.confirmed_public_pairs()) is not None else dict(confirmed_public_by_key(ctx))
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
            hb, dk = pr.get("head_branch") or pr.get("headRefName") or pr.get("_head_branch"), (slug.lower(), pr["number"])
            try:
                cands = _stored_task_candidates(ctx, task_id)
                delivery = [c for c in cands if _pr_delivery_matches_task(c, dk)]
                task: dict[str, Any] | None
                if len({c.get("run_nonce") for c in delivery}) == 1:
                    task = delivery[0]
                elif delivery:
                    complete = False
                    continue
                else:
                    task = task_store.read(task_id, missing_ok=True, tasks_root=ctx.roots.resolved_tasks_dir)
            except (OSError, ValueError):
                complete = False
                continue
            if task and task.get("task_id") == task_id:
                prs.append((task, {"name": f"PR #{pr['number']}", "url": pr["url"], "head_branch": hb, "_dedupe": dk}))
            else:
                complete = False
    return confirmed, prs, complete and seen == expected


def _live_lease(lease: dict[str, Any], now: datetime) -> bool:
    expires = panel_values.parse_iso_datetime(lease.get("expires_at"))
    return lease.get("state") == "active" and expires is not None and expires > now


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


def _context_for_turn(ctx: MonitorContext, turn: dict[str, Any], now: datetime) -> float | None:
    """A running turn's context, from the native session its full record names; snapshots omit that path."""
    if turn.get("status") != "running":
        return None
    try:
        record = task_store.read(turn["task_id"], turn["run_nonce"], tasks_root=ctx.roots.resolved_tasks_dir)
        return turn_context_percent(record, now=now.timestamp()) if record else None
    except (OSError, ValueError):
        return None


def _public_check(rec: Mapping[str, Any], slugs: set[str]) -> tuple[bool, str | None]:
    t = telemetry_emit.ticket_reference(rec.get("ticket"))
    t_pub = t if t and t != "none" and t.partition("#")[0].lower() in slugs else None
    pub = rec.get("record_visibility") != telemetry_emit.PRIVATE and rec.get("data_class") is None and (not isinstance(o := rec.get("options"), Mapping) or o.get("data_class") is None) and rec.get("ticket_source_private") is not True and (t in (None, "none") or t_pub is not None) and ((_authoritative_task_repository(dict(rec)) or "").lower() in slugs)
    return pub, t_pub if pub else None


def _resolve_owner(task: Mapping[str, Any], by_id: dict[tuple[str, str], dict[str, Any]], *, ctx: MonitorContext | None = None) -> tuple[str, str | None, tuple[str, str] | None, int]:
    if "orchestrator" in task:
        return "none", None, None, 0
    curr: Mapping[str, Any] = task
    visited = {(tid, tn)} if isinstance(tid := task.get("task_id"), str) and isinstance(tn := task.get("run_nonce"), str) else set()
    seen_streams: set[str] = set()
    try:
        for depth in range(1, 9):
            if not curr.get("parent_task_id"):
                return ("unknown" if (curr.get("parent_run_nonce") is not None or curr.get("parent_stream") is not None or seen_streams or curr.get("initiator") == "claude-cto") else "none"), None, None, 0
            cid, cnonce, cstream = curr.get("parent_task_id"), curr.get("parent_run_nonce"), curr.get("parent_stream")
            if not (isinstance(cid, str) and cid and isinstance(cnonce, str) and cnonce and (cid, cnonce) not in visited and (cstream is None or (isinstance(cstream, str) and cstream))):
                return "unknown", None, None, 0
            seen_streams.update((cstream,) if isinstance(cstream, str) else ())
            visited.add(key := (cid, cnonce))
            if (parent := by_id.get(key)) is None and ctx is not None and (loaded := task_store.read(cid, cnonce, missing_ok=True, tasks_root=ctx.roots.resolved_tasks_dir)) and loaded.get("task_id") == cid and loaded.get("run_nonce") == cnonce:
                parent = by_id.setdefault(key, loaded)
            if parent is None:
                return "unknown", None, None, 0
            if "orchestrator" in parent:
                return ("stream", ts, key, depth) if (ts := orchestrator_stream(parent)) and curr.get("parent_stream") == ts and seen_streams == {ts} else ("unknown", None, None, 0)
            curr = parent
    except (OSError, ValueError):
        return "unknown", None, None, 0
    return "unknown", None, None, 0


def _parse_pr(raw: object, fallback: str | None) -> tuple[tuple[str, int], str] | None:
    return ((slug.lower(), int(m.group(2))), slug) if isinstance(raw, str) and (m := _PR_REF.fullmatch(raw.strip())) and isinstance(slug := m.group(1) or fallback, str) and slug else None


def _delivery_pr_keys(task: Mapping[str, Any]) -> list[tuple[tuple[str, int], str]]:
    raw_refs, fallback = task.get("delivery_prs"), _authoritative_task_repository(dict(task))
    return [p for raw in (raw_refs if isinstance(raw_refs, list) and raw_refs else ([task["delivery_pr"]] if task.get("delivery_pr") else ())) if (p := _parse_pr(raw, fallback)) is not None]


def _pr_delivery_merged_at(task: Mapping[str, Any], pr_key: tuple[str, int]) -> datetime | None:
    per_pr, fallback = task.get("delivery_pr_merged_at"), _authoritative_task_repository(dict(task))
    if isinstance(per_pr, Mapping):
        return next((panel_values.parse_iso_datetime(v) for k, v in per_pr.items() if (p := _parse_pr(k, fallback)) is not None and p[0] == pr_key), None)
    if per_pr is not None:
        return None
    keys = _delivery_pr_keys(task)
    primary = keys[0][0] if len(keys) == 1 else (p[0] if (p := _parse_pr(task.get("delivery_pr"), fallback)) is not None else None)
    return panel_values.parse_iso_datetime(task.get("delivery_merged_at")) if primary == pr_key else None


def _build_coordinators(ctx: MonitorContext, *, owner_view: bool) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
    now, epoch_min = datetime.now(UTC), datetime.min.replace(tzinfo=UTC)
    cutoff_24h = now - timedelta(hours=24)
    roster = _coordinator_roster()
    tasks, snapshot_age = _coordinator_tasks(ctx)
    repos, open_prs, pr_read_complete = _coordinator_links(ctx) if owner_view else ({}, [], False)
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
        if owner_view and stream not in registered_ids and lease.get("holder_harness") == TURN_HOLDER_HARNESS and lease.get("state") == "active":
            streams.setdefault(stream, {"name": "Coordination stream", "stream_ids": [stream]})
    cto_milestone = (roster or {}).get(cto_stream or "", {})
    cto_spec = {**cto_milestone, "name": "CTO", "stream_ids": [cto_stream], "milestone_stream": cto_stream}
    act_raw = (active_snapshot(ctx).read_stored() or (None,))[0] if owner_view else None
    act_inc, act_unr = bool(isinstance(act_raw, dict) and act_raw.get("coordinator_incomplete")), int(act_raw.get("coordinator_unreadable") or 0) if isinstance(act_raw, dict) else 0
    history_records, history_complete, history_unreadable = _stored_inventory(ctx, wake=True) if owner_view else (None, False, 0)
    by_identity = {(tid, n): r for src in (history_records or (), (tasks or {}).values()) for r in src if isinstance(tid := r.get("task_id"), str) and tid and isinstance(n := r.get("run_nonce"), str) and n} if owner_view else {}
    slugs, owner_waits, ambig_live, ambig_24h = {s.lower() for s in repos.values()}, (stored_owner_waits(ctx) if owner_view else None), 0, 0
    malformed_turns = sum(1 for r in (history_records or ()) if not isinstance(r.get("status"), str) or not r.get("status")) if owner_view else 0
    turns_by_stream, live_by_stream, settled_by_stream, delivery_by_stream, open_prs_by_stream = (defaultdict(list) for _ in range(5))
    pr_join_complete = True
    if owner_view:
        for rec in (tasks or {}).values():
            if rec.get("liveness") != "dead" and "orchestrator" not in rec:
                kind, o_stream, _, depth = _resolve_owner(rec, by_identity, ctx=ctx)
                ambig_live += kind == "unknown"
                if o_stream:
                    live_by_stream[o_stream].append((rec, depth))
        for rec in list(by_identity.values()):
            if "orchestrator" in rec:
                try:
                    if (ts_id := orchestrator_stream(rec)):
                        turns_by_stream[ts_id].append(rec)
                except ValueError:
                    malformed_turns += 1
            elif isinstance(st := rec.get("status"), str) and st in RELEASED_TASK_STATUSES and st != "dry_run":
                fin = panel_values.parse_iso_datetime(rec.get("finished_at"))
                if fin is not None and cutoff_24h <= fin <= now:
                    kind, o_stream, _, _ = _resolve_owner(rec, by_identity, ctx=ctx)
                    ambig_24h += kind == "unknown"
                    if o_stream:
                        settled_by_stream[o_stream].append(rec)
                if st == "done" and (mode := rec.get("mode")) != "read-only" and not review_typed(dict(rec)) and ((isinstance(mode, str) and mode in WRITE_CAPABLE_MODES) or bool(rec.get("delivery_pr") or rec.get("delivery_prs"))) and isinstance(msha := rec.get("delivery_merge_sha"), str) and _SHA40.fullmatch(msha) and _delivery_pr_keys(rec) and (rec.get("delivery_merged_at") is not None or isinstance(rec.get("delivery_pr_merged_at"), Mapping) or fin is None or fin >= cutoff_24h) and (o_stream := _resolve_owner(rec, by_identity, ctx=ctx)[1]):
                    delivery_by_stream[o_stream].append((rec, fin))
        for pr_task, pr_link in open_prs:
            dk, hb = pr_link.get("_dedupe"), pr_link.get("head_branch")
            if dk is not None and (pr_task.get("mode") == "read-only" or review_typed(dict(pr_task))):
                continue
            if dk is not None and not _pr_matches_task(pr_task, dk, hb):
                pr_join_complete = False
                continue
            kind, o_stream, _, _ = _resolve_owner(pr_task, by_identity, ctx=ctx)
            if o_stream:
                open_prs_by_stream[o_stream].append(pr_link)
            elif kind == "unknown":
                pr_join_complete = False

    rows = []
    details, raw_aliases = {}, []
    attr_summary = {"complete": tasks is not None and not act_inc and history_records is not None and history_complete and not (act_unr or history_unreadable or malformed_turns or ambig_live or ambig_24h), "unreadable_tasks": act_unr + history_unreadable + malformed_turns, "ambiguous_live_tasks": ambig_live, "ambiguous_24h_tasks": ambig_24h}
    unknown_res = {"status": "unknown", "complete": False, **dict.fromkeys(("finished_jobs", "failed_jobs", "merged_prs_count", "merged_prs", "unverifiable_merged_prs"))}
    waits_avail = isinstance(owner_waits, Mapping) and owner_waits.get("availability") == "available"
    for anchor, spec in [(None, cto_spec), *streams.items()]:
        cto = anchor is None
        choices = [(stream_id, (leases or {}).get(stream_id, {})) for stream_id in spec["stream_ids"]]
        stream, lease = max(choices, key=lambda pair: (
            _live_lease(pair[1], now), pair[1].get("heartbeat_at") or "",
        ))
        live = _live_lease(lease, now)
        is_turn = lease.get("holder_harness") == TURN_HOLDER_HARNESS
        turn = _turn_for_lease(ctx, stream, lease) if stream and is_turn and not cto else None
        status = turn.get("status") if turn and isinstance(turn.get("status"), str) else None
        expected = cto or "silence_minutes" in spec
        registered = cto or anchor in (roster or {})
        state = "unknown"
        obs: Any = None
        if cto and cto_stream is not None and leases is not None:
            state = "running" if live and not is_turn else "missing"
        elif status in RELEASED_TASK_STATUSES:
            state = "finished" if status == "done" else "missing"
        elif live and not is_turn:
            state = "running"
        elif live and turn and status in _ACTIVE_STATES and tasks is not None:
            active_turn = tasks.get(turn["task_id"], {})
            if active_turn.get("run_nonce") == turn["run_nonce"]:
                obs = active_turn.get("liveness")
                state = "missing" if obs == "dead" else "unknown" if obs == "unknown" else "running"
        elif registered and leases is not None and not live and (
            lease.get("state") in {None, "released", "expired"}
            or panel_values.parse_iso_datetime(lease.get("expires_at")) is not None
        ):
            state = "missing"
        if not registered and state != "running":
            continue
        if not owner_view:
            if policy_available and (p_st := "live" if state in {"running", "waiting"} else "resting" if state in {"finished", "missing"} else None):
                rows.append({"name": spec["name"], "state": p_st})
            continue
        liveness = "dead" if obs == "dead" else ("alive" if (cto and state == "running") or obs == "alive" else "not_applicable" if state in {"finished", "missing"} else "unknown")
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
        attention_reason = "supervisor_dead" if obs == "dead" else (("missing" if state == "missing" else "report_overdue" if overdue else None) if expected else None)
        coord_id, cur_key = ("cto" if anchor is None else anchor), ((turn["task_id"], turn["run_nonce"]) if turn else None)
        has_succ = bool(turn and stream and any((t.get("task_id"), t.get("run_nonce")) != cur_key and (panel_values.parse_iso_datetime(t.get("started_at")) or epoch_min) > (panel_values.parse_iso_datetime(turn.get("started_at")) or epoch_min) for t in turns_by_stream.get(stream, ()))) or lease.get("session_state") == "rolling"
        roster_state = "unreadable" if leases is None or tasks is None or state == "unknown" else "assigned" if state in {"running", "waiting"} else "succeeded_by" if has_succ else "ended" if (state == "finished" or turn is not None or lease.get("state") in {"released", "expired"}) else "resting"
        stream_workers = [] if cto else [item for sid in spec["stream_ids"] if sid for item in live_by_stream.get(sid, ())]
        worker_rows = [
            {"agent": panel_values.choice(w.get("agent"), panel_values.AGENTS), "state": w.get("status"), "liveness": panel_values.choice(w.get("liveness"), {"alive", "dead", "unknown"}, "unknown"), "job": f"{role} ({tkt})" if tkt else role, "model": panel_values.model(w.get("resolved_model") or w.get("observed_model") or w.get("model")), "ticket": tkt, "role": role, "depth": depth, "running_s": round((now - sd).total_seconds(), 1) if (sd := panel_values.parse_iso_datetime(w.get("started_at"))) and sd <= now else None}
            for w, depth in stream_workers
            for tkt in (_public_check(w, slugs)[1],)
            for role in ("reviewer" if review_typed(dict(w)) else panel_values.choice(w.get("research_role"), _WORKER_ROLES) or ("worker" if isinstance(w.get("mode"), str) and w.get("mode") in WRITE_CAPABLE_MODES else "read_only" if w.get("mode") == "read-only" else "unknown"),)
        ]
        pr_links = list({item.get("_dedupe") or item.get("url"): {"name": item["name"], "url": item["url"]} for item in ([] if cto else [i for sid in spec["stream_ids"] if sid for i in open_prs_by_stream.get(sid, ())])}.values())
        pr_complete, hist_avail = pr_read_complete and pr_join_complete and not cto and (bool(turn) or (history_records is not None and history_complete)), history_records is not None
        hist_complete, fin_cnt, fail_cnt = hist_avail and history_complete and not (history_unreadable or malformed_turns or ambig_24h), 0, 0
        merged_map: dict[tuple[str, int], dict[str, Any] | None] = {}
        unv_prs: set[tuple[str, int]] = set()
        if hist_avail and not cto:
            for rec, fin in [e for sid in spec["stream_ids"] if sid for e in delivery_by_stream.get(sid, ())]:
                pub_rec = _public_check(rec, slugs)[0]
                for pr_key, sl_full in _delivery_pr_keys(rec):
                    if pr_key not in merged_map:
                        m_dt = _pr_delivery_merged_at(rec, pr_key)
                        if (m_dt is None and (fin is None or fin >= cutoff_24h)) or (m_dt is not None and m_dt > now):
                            unv_prs.add(pr_key)
                        elif m_dt is not None and cutoff_24h <= m_dt <= now:
                            merged_map[pr_key] = {"name": f"PR #{pr_key[1]}", "url": f"https://github.com/{sl_full}/pull/{pr_key[1]}", "merged_at": panel_values.isoformat_z(m_dt)} if (pub_rec and pr_key[0] in slugs) else None
            for rec in [e for sid in spec["stream_ids"] if sid for e in settled_by_stream.get(sid, ())]:
                if isinstance(st := rec.get("status"), str) and st in ("done", *_FAILED_JOB_STATUSES):
                    fin_cnt, fail_cnt = fin_cnt + (st == "done"), fail_cnt + (st != "done")
        res_comp = hist_complete and not unv_prs
        results_24h = {"status": "ok" if res_comp else "partial", "complete": res_comp, "finished_jobs": fin_cnt, "failed_jobs": fail_cnt, "merged_prs_count": len(merged_map), "merged_prs": [v for v in merged_map.values() if v], "unverifiable_merged_prs": len(unv_prs)} if (hist_avail and not cto) else dict(unknown_res)
        repository = spec.get("repository")
        public_repo = repos.get(repository) if isinstance(repository, str) else None
        milestone_stream = spec.get("milestone_stream", anchor)
        context_session = lease.get("session_id") if state == "running" and not turn else None
        session_model, context_percent = _context_for_session(ctx, context_session, now)
        if turn:
            context_percent = _context_for_turn(ctx, turn, now)
        epics = {int(s[5:]) for s in spec["stream_ids"] if isinstance(s, str) and s.startswith("epic:") and s[5:].isdigit()}
        waits = [{"on": "owner", "since": panel_values.timestamp(i.get("since")), "source": "owner_wait", "summary": i.get("what")} for i in ((owner_waits.get("items") or ()) if waits_avail and isinstance(owner_waits, Mapping) else ()) if isinstance(i, Mapping) and ((cto and i.get("lane") in {"cto", "claude-cto"}) or (isinstance(repository, str) and any(isinstance(b, Mapping) and b.get("repo") == repository and b.get("number") in epics for b in ((i.get("blocks") or {}).get("public") if isinstance(i.get("blocks"), Mapping) else ()) or ())))]
        if report and (wt := report.get("need") or report.get("stuck") or (report["moving"] if re.match(r"^waiting\b", report.get("moving") or "", re.IGNORECASE) else "")):
            low = wt.casefold()
            waits.append({"on": "cto" if re.search(r"\bcto\b", low) else "owner" if re.search(r"\b(owner|operator|user|human|approval|decision)\b", low) else "check" if re.search(r"\b(ci|check|checks|test|tests|review|queue|merge)\b", low) else "other_work" if re.search(r"\b(worker|stream|pr|build|dependency|task|upstream|other)\b", low) else "unknown", "since": at if at and at != "unknown" else None, "source": "report", "summary": wt})
        waits_state = ("waiting" if (cto or at != "unknown") and waits_avail else "partial") if waits else ("none" if (cto or at != "unknown") and waits_avail else "unknown")
        m_url, t_tkt, w_vis = (f"https://github.com/{public_repo}/issues/{milestone_stream[5:]}" if public_repo and milestone_stream else None), (_public_check(turn, slugs)[1] if turn else None), tasks is not None and not cto and (turn is not None or bool(stream_workers))
        rows.append(row := {
            "name": spec["name"],
            "coordinator": panel_values.choice(lease.get("holder_agent"), panel_values.AGENTS) if live or turn else None,
            "model": panel_values.model(turn.get("resolved_model") or turn.get("observed_model") or turn.get("model")) if turn else session_model,
            "state": state,
            "attention": expected and (state == "missing" or overdue),
            "milestone": {"name": spec["milestone"], "url": f"https://github.com/{public_repo}/issues/{milestone_stream[5:]}" if public_repo and milestone_stream else None} if "milestone" in spec else None,
            "task": report["moving"] if report and owner_view else None,
            "blocker": (report["stuck"] or "None reported") if report and owner_view else None,
            "landed": report.get("landed") if report and owner_view else None,
            "need": report.get("need") if report and owner_view else None,
            "workers": worker_rows if w_vis else None,
            "report_state": "not_applicable" if cto else "overdue" if overdue else "unknown" if at == "unknown" else "none" if at is None else "reported",
            "last_report_at": at if at != "unknown" else None,
            "context_percent": context_percent,
            "pull_requests": pr_links if pr_links or pr_complete else None,
            "pull_requests_complete": pr_complete,
            "id": coord_id, "roster_state": roster_state, "liveness": liveness, "attention_reason": attention_reason,
            "goal": {"title": spec.get("milestone") or spec["name"], "ticket": t_tkt or (f"{public_repo}#{milestone_stream[5:]}" if public_repo and milestone_stream else None), "url": (f"https://github.com/{t_tkt.partition('#')[0]}/issues/{t_tkt.partition('#')[2]}" if t_tkt else None) or m_url},
            "workers_complete": w_vis and not act_inc and ambig_live == 0 and all(w["liveness"] == "alive" for w in worker_rows), "waits": waits, "waits_state": waits_state, "results_24h": results_24h,
        })
        details[coord_id] = {"schema_version": "coordinator-detail.v1", "registry_available": roster is not None, "reporting_policy_available": policy_available, "coordinator": row, "team": row["workers"], "history_24h": {"window_hours": 24, **results_24h}, "attribution_summary": attr_summary}
        raw_aliases.append((coord_id, [sid for sid in spec["stream_ids"] if isinstance(sid, str) and sid != coord_id]))

    aliases = {sid: cid for cid, sids in raw_aliases for sid in sids if sid not in details}
    rows.sort(key=lambda row: (row["name"].casefold() if not owner_view else (not row["attention"], row["name"].casefold())))
    headers = panel_values.snapshot_headers(snapshot_age, _COORDINATOR_STALE_AFTER_S, unavailable=not policy_available or leases is None)
    return {"schema_version": "coordinator-status.v1", "registry_available": roster is not None, "reporting_policy_available": policy_available, **({"attribution_summary": attr_summary} if owner_view else {}), "coordinators": rows}, details, aliases, headers


@router.get("/v1/coordinators")
def coordinator_status(request: Request, ctx: MonitorContext = Depends(get_ctx), view: Literal["details"] | None = Query(default=None)) -> JSONResponse:
    """Project coordinator observations without serving task identities or Fleet message bodies."""
    owner_view = local_body_read_access_refusal(request) is None
    if view == "details" and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    roster_payload, details, aliases, headers = _build_coordinators(ctx, owner_view=owner_view)
    return JSONResponse({"schema_version": "coordinator-details.v1", "details": details, "aliases": aliases} if view == "details" else roster_payload, headers=headers)


@router.get("/v1/coordinators/{coordinator_id}")
def coordinator_detail(coordinator_id: str, request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Trusted Monitor detail for one coordinator's goal, team, 24h results and waits."""
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    canonical = "cto" if coordinator_id == "cto" else _valid_stream_id(coordinator_id) if coordinator_id.startswith("epic:") else None
    if canonical is None:
        raise HTTPException(status_code=400, detail="invalid coordinator id")
    _, details, aliases, headers = _build_coordinators(ctx, owner_view=True)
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
