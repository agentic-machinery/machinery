"""Sol PR-K: read-only Monitor surfaces for session streams.

Exposes stream status and digest without any cutover mutation. The
markdown-handoff mirror (dual-write status and projection drift) was retired in
#512: a lane's handoff content is its DB note.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from functools import cache, partial
from heapq import merge
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import collector_task_batch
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
from .fleet_router import _DELIVERY_STATES, _plane_root, _read_connection, _seat_streams
from .git_hygiene_router import confirmed_public_by_key, registry_public, stored_pull_requests
from .journal_router import stored_owner_waits
from .monitor_context import MonitorContext, get_ctx
from .opsec_scan import scan_text
from .runtime_router import local_body_read_access_refusal, local_body_read_refusal_response

router = APIRouter(tags=["session-streams"])

_REPORT_FIELDS = {"landed", "moving", "stuck", "need"}
_FREE_TEXT_LABELS = (
    ("landed", re.compile(r"^(?:finished today|landed|delivered|merged)\s*:\s*(.+)$", re.IGNORECASE)),
    ("moving", re.compile(r"^(?:moving|working|status)\s*:\s*(.+)$", re.IGNORECASE)),
    ("stuck", re.compile(r"^(?:stuck|blocker|blocked)\s*:\s*(.+)$", re.IGNORECASE)),
    ("need", re.compile(r"^(?:needs?|question)\s*:\s*(.+)$", re.IGNORECASE)),
    ("next", re.compile(r"^(?:next|successor)\s*:\s*(.+)$", re.IGNORECASE)),
)
_AREA_SLUG_RE, _AREA_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$"), re.compile(r"^area:[a-z0-9][a-z0-9-]{0,63}$")
_CONFIGURED_OWNERS, _DEFAULT_SILENCE_MINUTES, _LEDGER_MAX_ENTRIES = frozenset({"cto", "none"}), 60, 20
_TEXT_LINK_OR_PATH = re.compile(r"[/\\%@]|\b[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}\b")
_REPORT_PROSE = re.compile(r"(?<=[0-9]) *%(?=$|[ .,;:!?)])|(?<!\S)and/or(?!\S)")
_CONTROL_ID = re.compile(r"\b(?:[a-f0-9]{32,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b", re.IGNORECASE)
_ACTIVE_STATES = {"spawning", "running"}
_COORDINATOR_STALE_AFTER_S = 60.0
_PLANNED_START_GRACE = timedelta(minutes=15)
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_PR_REF = re.compile(r"^(?:([\w.-]+/[\w.-]+))?#([1-9][0-9]*)$", re.ASCII)
_FAILED_JOB_STATUSES = RELEASED_TASK_STATUSES - {"done", "dry_run"}
_WORKER_ROLES = frozenset({"implementer", "reviewer", "quality", "researcher", "orchestrator", "author", "driver", "recon"})


def _report_text(value: object, *, fixed_form: bool = False) -> str | None:
    # Report authors supply display copy, never links, host details or private references.
    if not isinstance(value, str) or len(value) > 320 or (value and not value.isprintable()):
        return None
    # Exempt numeric percentages and standalone “and/or” only from the punctuation
    # check. Percent escapes never match, and all other checks see the original.
    checked = _REPORT_PROSE.sub(" ", value) if fixed_form else value
    if _TEXT_LINK_OR_PATH.search(checked) or _CONTROL_ID.search(value) or scan_text(value) or redact_text(value) != value:
        return None
    return value.strip()


def _task_model(task: Mapping[str, Any]) -> str | None:
    # A provider may explicitly record "unknown" before observing a model.
    return next((model for field in ("resolved_model", "observed_model", "model")
                 if (model := panel_values.model(task.get(field)))), None)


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
    """Overlay the reporting policy and streamless areas from coordinator_reporting.yaml."""
    anchors = {stream: anchor for anchor, spec in roster.items() for stream in spec["stream_ids"]}
    try:
        policy = load_config_data("coordinator_reporting.yaml")
        overrides, areas = {}, {}
        for row in policy["streams"]:
            stream, anchor = f"epic:{row['epic']}", anchors[f"epic:{row['epic']}"]
            name, milestone, resting, cfg_owner = _report_text(row.get("area_name", row["name"])), _report_text(row["milestone"]), row.get("resting", False), row.get("owner")
            answers_for, next_text = (_report_text(row["answers_for"]) if "answers_for" in row else milestone), (_report_text(row["next"]) if "next" in row else None)
            if not (name and milestone and answers_for) or anchor in overrides or not isinstance(resting, bool) or ("next" in row and next_text is None) or (cfg_owner is not None and cfg_owner not in _CONFIGURED_OWNERS):
                return False
            overrides[anchor] = {"name": name, "milestone": milestone, "answers_for": answers_for, "milestone_stream": stream, "silence_minutes": row.get("silence_minutes", _DEFAULT_SILENCE_MINUTES), "resting": resting, **({"configured_owner": cfg_owner} if cfg_owner is not None else {}), **({"configured_next": next_text} if next_text else {}), **({"next_start": row["next_start"]} if "next_start" in row else {})}
        for row in policy.get("areas") or ():
            slug, repo, ticket, owner, resting = row["id"], row["repository"], row["ticket"], row.get("owner", "none"), row.get("resting", False)
            area_id = f"area:{slug}" if isinstance(slug, str) and _AREA_SLUG_RE.fullmatch(slug) else ""
            name, answers_for, next_text = _report_text(row["name"]), _report_text(row["answers_for"]), (_report_text(row["next"]) if "next" in row else None)
            if not (area_id and name and answers_for) or area_id in areas or area_id in roster or not (isinstance(repo, str) and repo) or type(ticket) is not int or ticket < 1 or owner not in _CONFIGURED_OWNERS or not isinstance(resting, bool) or ("next" in row and next_text is None):
                return False
            areas[area_id] = {"name": name, "milestone": answers_for, "answers_for": answers_for, "repository": repo, "ticket_number": ticket, "stream_ids": [], "streamless": True, "configured_owner": owner, "resting": resting, "silence_minutes": row.get("silence_minutes", _DEFAULT_SILENCE_MINUTES), **({"configured_next": next_text} if next_text else {})}
        for row in policy.get("external_areas", ()):
            area_id = f"area:{row['id']}"
            name, lead, upcoming = _report_text(row["name"]), _report_text(row["lead"]), _report_text(row.get("next"))
            if not name or not lead or ("next" in row and not upcoming) or area_id in areas or area_id in roster:
                return False
            areas[area_id] = {"name": name, "external_lead": lead, "stream_ids": [], "configured_next": upcoming}
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return False
    for anchor, override in overrides.items():
        roster[anchor] = {**roster[anchor], **override}
    roster.update(areas)
    return True


def _parse_report_payload(raw: bytes) -> tuple[dict[str, str], set[str]] | None:
    if raw.lstrip().startswith(b"{"):
        try:
            report = json_depth.loads(raw, max_depth=2, object_pairs_hook=_unique_report_keys)
        except (ValueError, RecursionError):
            return None
        if not isinstance(report, dict) or set(report) != _REPORT_FIELDS | {"schema"} or report["schema"] != "coordinator-report.v1":
            return None
        # A withheld field still supersedes its previous value, just like an explicit clear.
        fields = {key: text for key in _REPORT_FIELDS if (text := _report_text(report[key], fixed_form=True)) is not None}
        return fields, set(_REPORT_FIELDS)
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parsed: dict[str, str] = {}
    for line in (raw_line.strip().lstrip("-* ").strip() for raw_line in body.splitlines()):
        for key, pattern in _FREE_TEXT_LABELS:
            if (m := pattern.match(line)) is not None:
                if (cleaned := _report_text(m.group(1))) is None:
                    return None
                if cleaned and key not in parsed:
                    parsed[key] = cleaned
                break
    if parsed.get("stuck", "").casefold() in {"none", "none reported"}:
        parsed["stuck"] = ""
    if {"landed", "next", "stuck"} <= parsed.keys():
        # A complete update supersedes earlier questions and waiting states.
        parsed.setdefault("need", "")
        parsed.setdefault("moving", "")
    return (parsed, set(parsed)) if parsed else None


def _last_contact(ctx: MonitorContext, turn: Mapping[str, Any], now: datetime) -> datetime | None:
    """Count in-turn mail independently of whether it contains safe display copy."""
    start = panel_values.parse_iso_datetime(turn.get("started_at"))
    if start is None or start > now:
        return None
    try:
        with _read_connection(ctx) as (conn, _availability):
            if conn is None:
                return None
            row = conn.execute(
                """SELECT m.created_at FROM authority_deliveries d JOIN comms_messages m USING (message_id)
                   WHERE d.recipient = 'claude-cto' AND m.sender = ?
                     AND m.kind IN ('message', 'status', 'report', 'question')
                     AND d.state IN (SELECT value FROM json_each(?))
                     AND d.created_at >= strftime('%Y-%m-%dT%H:%M:%SZ', ?, '-1 second')
                     AND julianday(m.created_at) BETWEEN julianday(?) AND julianday(?)
                   ORDER BY m.created_at DESC LIMIT 1""",
                (turn["task_id"], json.dumps(sorted(_DELIVERY_STATES)), start.isoformat(), start.isoformat(), now.isoformat()),
            ).fetchone()
            at = panel_values.parse_iso_datetime(row["created_at"]) if row else None
            return at if at and start <= at <= now else None
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None


def _last_report(
    ctx: MonitorContext, turn: dict[str, Any], now: datetime, *, reading: tuple[Any, str] | None = None,
) -> tuple[str | None, dict[str, str] | None]:
    started = panel_values.parse_iso_datetime(turn.get("started_at"))
    finished = panel_values.parse_iso_datetime(turn.get("finished_at"))
    if started is None or started > now:
        return "unknown", None
    try:
        with (nullcontext(reading) if reading is not None else _read_connection(ctx)) as (conn, _availability):
            if conn is None:
                return "unknown", None
            # The publisher stamps both rows with the same UTC second. Seek in
            # (state, recipient, created_at) with slack for fractional timestamps, and stop at the turn's end:
            # otherwise each ended turn reads all mail that came after it.
            candidates = conn.execute(
                """SELECT m.body_artifact_id, m.created_at, m.kind FROM comms_messages m
                   JOIN authority_deliveries d ON d.message_id = m.message_id
                   JOIN artifacts a ON a.artifact_id = m.body_artifact_id
                   WHERE m.sender = ? AND m.kind IN ('message', 'status', 'report', 'question') AND d.recipient = 'claude-cto'
                     AND d.state IN (SELECT value FROM json_each(?))
                     AND d.created_at BETWEEN strftime('%Y-%m-%dT%H:%M:%SZ', ?, '-1 second')
                                          AND strftime('%Y-%m-%dT%H:%M:%SZ', ?, '+1 second')
                     AND a.bytes <= 4096 AND julianday(m.created_at) BETWEEN julianday(?) AND julianday(?)
                   ORDER BY m.created_at DESC, m.message_id DESC""",
                (turn["task_id"], json.dumps(sorted(_DELIVERY_STATES)), started.isoformat(timespec="seconds"),
                 min(now, finished or now).isoformat(), started.isoformat(), min(now, finished or now).isoformat()),
            ).fetchall()
        if not candidates:
            return None, None
        latest_at, merged = None, None
        supplied: set[str] = set()
        with ArtifactStore.open_readonly(_plane_root(ctx)) as artifacts:
            for candidate in candidates:
                at = panel_values.parse_iso_datetime(candidate["created_at"])
                if at is None or not started <= at <= min(now, finished or now):
                    continue
                raw = artifacts.read_bytes(candidate["body_artifact_id"])
                if candidate["kind"] == "message" and raw.lstrip().startswith(b"{"):
                    continue  # JSON reports require the existing typed channel.
                if (res := _parse_report_payload(raw)) is None:
                    continue
                parsed, present = res
                stamp = panel_values.isoformat_z(at)
                if merged is None:
                    latest_at = stamp
                    merged = dict.fromkeys(_REPORT_FIELDS, "")
                for key in present - supplied:
                    if key not in parsed:
                        merged.pop(key)
                        merged["partial_at"] = stamp
                    else:
                        merged[key] = parsed[key]
                        if key == "landed" and supplied:
                            merged["landed_at"] = stamp
                supplied.update(present)
                if _REPORT_FIELDS.issubset(supplied):
                    break
        return latest_at, merged
    except (OSError, ValueError, RuntimeError, sqlite3.Error, ArtifactStoreError):
        return "unknown", None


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
    """The turn that holds or held ``lease``, None without one. Raises when its record cannot be read and none is stored."""
    task_id, nonce = lease.get("holder_task_id"), lease.get("holder_instance_id")
    if not isinstance(task_id, str) or not isinstance(nonce, str):
        return None
    try:
        turn = _stored_task_lookup(ctx, task_id, nonce)
        if turn is None or turn.get("status") in tuple(_ACTIVE_STATES):
            try:  # a turn writes its end before it gives its lease back, and the stored reading can be the older one
                turn = task_store.read(task_id, nonce, tasks_root=ctx.roots.resolved_tasks_dir) or turn
            except (OSError, ValueError):
                if turn is None:
                    raise
        return turn if (turn and turn.get("task_id") == task_id and turn.get("run_nonce") == nonce
                        and isinstance(turn.get("status"), str) and orchestrator_stream(turn) == stream) else None
    except task_store.TaskRecordError:
        raise
    except ValueError:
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


def _task_ticket_key(task: Mapping[str, Any]) -> str | None:
    raw = task.get("ticket")
    ref = telemetry_emit.ticket_reference(raw) or (raw.strip() if isinstance(raw, str) else None)
    return ref.lower() if ref and ref != "none" else None


def _index_task_tickets(records: Iterable[dict[str, Any]]) -> dict[str, list[tuple[int, dict[str, Any]]]]:
    by_ticket: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for position, rec in enumerate(records):
        if "orchestrator" not in rec and (ticket := _task_ticket_key(rec)) is not None:
            by_ticket[ticket].append((position, rec))
    return by_ticket


def _read_full_turn(ctx: MonitorContext, turn: Mapping[str, Any]) -> Mapping[str, Any]:
    tid, nonce = turn.get("task_id"), turn.get("run_nonce")
    if isinstance(tid, str) and isinstance(nonce, str):
        try:
            if isinstance(loaded := task_store.read(tid, nonce, missing_ok=True, tasks_root=ctx.roots.resolved_tasks_dir), Mapping) and loaded.get("task_id") == tid and loaded.get("run_nonce") == nonce:
                return loaded
        except (OSError, ValueError):
            pass
    return turn


def _planned_start(value: object, now: datetime, *, ended_at: str | None = None) -> str | None:
    """Return normalized UTC ISO time for a valid planned start not more than 15 minutes past, else None."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if len(raw) <= 10 or len(raw) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        utc_dt = parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    if (ended_dt := panel_values.parse_iso_datetime(ended_at)) is not None and utc_dt <= ended_dt:
        return None
    if now - utc_dt > _PLANNED_START_GRACE:
        return None
    return panel_values.isoformat_z(utc_dt)


def _turn_meta(ctx: MonitorContext, turn: Mapping[str, Any], lease: Mapping[str, Any], *, state: str, live: bool, report: Mapping[str, str] | None, spec: Mapping[str, Any], full: Mapping[str, Any] | None = None) -> tuple[str | None, str | None, str | None]:
    full = full if full is not None else _read_full_turn(ctx, turn)
    since_at, until_at = panel_values.timestamp(full.get("started_at")), None
    if state in {"running", "waiting"}:
        ht, sd = full.get("hard_timeout"), panel_values.parse_iso_datetime(full.get("started_at"))
        until_at = panel_values.isoformat_z(sd + timedelta(seconds=float(ht))) if isinstance(ht, (int, float)) and not isinstance(ht, bool) and ht > 0 and sd is not None else (panel_values.timestamp(lease.get("expires_at")) if live else None)
    rec = full.get("orchestrator_handoff_receipt")
    rec_next = next((v for k in ("successor", "next", "summary") if (v := _report_text(rec.get(k)))), None) if isinstance(rec, Mapping) else None
    return since_at, until_at, ((report.get("next") if report else None) or rec_next or spec.get("configured_next") or None)


def _pr_links_from_tasks(records: Sequence[Mapping[str, Any]], slugs: set[str]) -> list[dict[str, str]]:
    seen = {pr_key: {"name": f"PR #{pr_key[1]}", "url": f"https://github.com/{sl}/pull/{pr_key[1]}"} for rec in records if _public_check(rec, slugs)[0] for pr_key, sl in _delivery_pr_keys(rec) if pr_key[0] in slugs}
    return list(seen.values())


type _ReportReader = Callable[[MonitorContext, dict[str, Any], datetime], tuple[str | None, dict[str, str] | None]]
type _Ledgers = dict[str, Callable[[_ReportReader], dict[str, Any]]]


def _build_ledger(
    read_report: _ReportReader,
    ctx: MonitorContext, spec: Mapping[str, Any], *, turns: list[dict[str, Any]], current_turn: dict[str, Any] | None,
    current_report: tuple[str | None, dict[str, str] | None], deliveries_by_turn: Mapping[tuple[str, str], list[dict[str, Any]]],
    area_tasks: list[dict[str, Any]], waits: list[dict[str, Any]], waits_avail: bool,
    hist_avail: bool, hist_complete: bool, slugs: set[str], now: datetime,
) -> dict[str, Any]:
    epoch_min = datetime.min.replace(tzinfo=UTC)
    entries: list[dict[str, Any]] = []
    reports_state, leases_state = "not_applicable", "not_applicable"
    if spec.get("streamless"):
        for rec in sorted(area_tasks, key=lambda r: panel_values.parse_iso_datetime(r.get("started_at")) or epoch_min, reverse=True)[:_LEDGER_MAX_ENTRIES]:
            is_merged = rec.get("status") == "done" and rec.get("mode") != "read-only" and not review_typed(dict(rec)) and isinstance(ms := rec.get("delivery_merge_sha"), str) and bool(_SHA40.fullmatch(ms))
            entries.append({"owner": panel_values.choice(rec.get("agent"), panel_values.AGENTS) or ("CTO" if spec.get("configured_owner") == "cto" else None), "model": _task_model(rec), "state": rec.get("status"), "started_at": panel_values.timestamp(rec.get("started_at")), "ended_at": panel_values.timestamp(rec.get("finished_at")), "handover": None, "landed": _pr_links_from_tasks([rec], slugs) if is_merged else [], "landed_summary": None, "open_points": [], "source": "task_record"})
    else:
        dedup = {(t["task_id"], t["run_nonce"]): t for t in (*turns, *([current_turn] if current_turn else ())) if isinstance(t.get("task_id"), str) and isinstance(t.get("run_nonce"), str)}
        ordered = sorted(dedup.values(), key=lambda r: panel_values.parse_iso_datetime(r.get("started_at")) or epoch_min, reverse=True)[:_LEDGER_MAX_ENTRIES]
        cur_key, saw_rep_ok, saw_rep_err = ((current_turn["task_id"], current_turn["run_nonce"]) if current_turn else None), False, False
        for idx, t in enumerate(ordered):
            tkey, full = (t["task_id"], t["run_nonce"]), _read_full_turn(ctx, t)
            rep_at, rep = current_report if tkey == cur_key else read_report(ctx, t, now)
            saw_rep_err, saw_rep_ok, receipt = saw_rep_err or rep_at == "unknown", saw_rep_ok or rep_at != "unknown", full.get("orchestrator_handoff_receipt")
            handover = (_report_text(receipt.get("summary")) or ("Handoff recorded" if receipt.get("outcome") == "handoff" else _report_text(receipt.get("outcome")))) if isinstance(receipt, Mapping) else ("Followed by next turn" if idx > 0 else None)
            entries.append({"owner": panel_values.choice(t.get("agent"), panel_values.AGENTS), "model": _task_model(t), "state": t.get("status"), "started_at": panel_values.timestamp(t.get("started_at")), "ended_at": panel_values.timestamp(t.get("finished_at")) if isinstance(st := t.get("status"), str) and st in RELEASED_TASK_STATUSES else None, "handover": handover, "landed": _pr_links_from_tasks(deliveries_by_turn.get(tkey, ()), slugs), "landed_summary": (rep or {}).get("landed") or None, "open_points": [p for p in ((rep or {}).get("need"), (rep or {}).get("stuck")) if p], "source": "task_record"})
        reports_state = "unavailable" if saw_rep_err and not saw_rep_ok else "ok" if saw_rep_ok else "none"
        try:
            dump = getattr(_store(ctx), "dump_stream", None)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            dump = None
        if callable(dump):
            saw_ok, saw_err = False, False
            sess_entries: list[dict[str, Any]] = []
            for sid in (s for s in spec.get("stream_ids") or () if isinstance(s, str) and s.startswith("epic:")):
                try:
                    dumped, saw_ok = dump(sid), True
                    ev_by_sess: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
                    for ev in dumped.get("session_events") or ():
                        if isinstance(ev, Mapping) and isinstance(ev_sid := ev.get("session_id"), str):
                            ev_by_sess[ev_sid].append(ev)
                    for s in (r for r in dumped.get("sessions") or () if isinstance(r, Mapping) and isinstance(r.get("session_id"), str)):
                        evs = ev_by_sess.get(s["session_id"], ())
                        if not any(e.get("harness") == TURN_HOLDER_HARNESS for e in evs):
                            sess_entries.append({"owner": panel_values.choice(next((e.get("agent") for e in evs if e.get("agent")), None), panel_values.AGENTS), "model": None, "state": s.get("state"), "started_at": panel_values.timestamp(s.get("opened_at")), "ended_at": panel_values.timestamp(s.get("closed_at")), "handover": next((r for e in reversed(evs) if e.get("to_state") in ("closed", "rolling") and (r := _report_text(e.get("reason")))), None), "landed": [], "landed_summary": None, "open_points": [], "source": "lease"})
                except NotFoundError:
                    saw_ok = True
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    saw_err = True
            leases_state = "unavailable" if saw_err and not saw_ok else "ok" if sess_entries else "none" if saw_ok else "unavailable"
            entries = sorted([*entries, *sess_entries], key=lambda e: panel_values.parse_iso_datetime(e.get("started_at")) or epoch_min, reverse=True)[:_LEDGER_MAX_ENTRIES]
        else:
            leases_state = "unavailable"
    return {"entries": entries, "open_points": [{"summary": w["summary"], "since": w.get("since"), "source": "tracker"} for w in waits if w.get("source") == "owner_wait" and w.get("summary")], "sources": {"leases": leases_state, "task_records": "ok" if hist_avail and hist_complete else "partial" if hist_avail else "unavailable", "reports": reports_state, "tracker": "ok" if waits_avail else "unavailable"}}


def _worker_rows_for(items: list[tuple[dict[str, Any], int]], slugs: set[str], now: datetime) -> list[dict[str, Any]]:
    return [
        {"agent": panel_values.choice(w.get("agent"), panel_values.AGENTS), "state": w.get("status"), "liveness": panel_values.choice(w.get("liveness"), {"alive", "dead", "unknown"}, "unknown"), "job": f"{role} ({tkt})" if tkt else role, "model": _task_model(w), "ticket": tkt, "role": role, "depth": depth, "running_s": round((now - sd).total_seconds(), 1) if (sd := panel_values.parse_iso_datetime(w.get("started_at"))) and sd <= now else None}
        for w, depth in items for tkt in (_public_check(w, slugs)[1],)
        for role in ("reviewer" if review_typed(dict(w)) else panel_values.choice(w.get("research_role"), _WORKER_ROLES) or ("worker" if isinstance(w.get("mode"), str) and w.get("mode") in WRITE_CAPABLE_MODES else "read_only" if w.get("mode") == "read-only" else "unknown"),)
    ]


def _results_24h_for(deliveries: list[tuple[dict[str, Any], datetime | None]], settled: list[dict[str, Any]], *, slugs: set[str], cutoff_24h: datetime, now: datetime, hist_complete: bool) -> dict[str, Any]:
    fin_cnt, fail_cnt = 0, 0
    merged_map: dict[tuple[str, int], dict[str, Any] | None] = {}
    unv_prs: set[tuple[str, int]] = set()
    for rec, fin in deliveries:
        for pr_key, sl_full in _delivery_pr_keys(rec):
            if pr_key not in merged_map:
                m_dt = _pr_delivery_merged_at(rec, pr_key)
                if (m_dt is None and (fin is None or fin >= cutoff_24h)) or (m_dt is not None and m_dt > now):
                    unv_prs.add(pr_key)
                elif m_dt is not None and cutoff_24h <= m_dt <= now:
                    merged_map[pr_key] = {"name": f"PR #{pr_key[1]}", "url": f"https://github.com/{sl_full}/pull/{pr_key[1]}", "merged_at": panel_values.isoformat_z(m_dt)} if (pr_key[0] in slugs and _public_check(rec, slugs)[0]) else None
    for rec in settled:
        if isinstance(st := rec.get("status"), str) and st in ("done", *_FAILED_JOB_STATUSES):
            fin_cnt, fail_cnt = fin_cnt + (st == "done"), fail_cnt + (st != "done")
    unv_prs.difference_update(merged_map)
    res_comp = hist_complete and not unv_prs
    return {"status": "ok" if res_comp else "partial", "complete": res_comp, "finished_jobs": fin_cnt, "failed_jobs": fail_cnt, "merged_prs_count": len(merged_map), "merged_prs": [v for v in merged_map.values() if v], "unverifiable_merged_prs": len(unv_prs)}


def _today(deliveries: list[tuple[dict[str, Any], datetime | None]], slugs: set[str], now: datetime,
           *, available: bool, complete: bool, ambiguous: bool = False) -> dict[str, Any]:
    """Use the same per-PR merge evidence as history, with a UTC calendar boundary."""
    if not available:
        return {"status": "unknown", "complete": False, "reason": "Task history unavailable or stale",
                "merged_prs_count": None, "merged_prs": None}
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    result = _results_24h_for(deliveries, [], slugs=slugs, cutoff_24h=midnight, now=now,
                              hist_complete=complete and not ambiguous)
    reason = ("Task history incomplete" if not complete else "Task ownership unverified" if ambiguous
              else "Merge time unavailable" if not result["complete"] else None)
    return {key: result[key] for key in ("status", "complete", "merged_prs_count", "merged_prs")} | {"reason": reason}


def _build_coordinators(ctx: MonitorContext, *, owner_view: bool) -> tuple[
    dict[str, Any], dict[str, dict[str, Any]], dict[str, str], dict[str, str], _Ledgers,
]:
    ledgers: _Ledgers = {}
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
    cto_milestone = streams.pop(cto_stream or "", {})
    # The CTO is the canonical row. Keep the stream and its overflow roots as detail aliases.
    cto_aliases = cto_milestone.get("stream_ids", [])
    cto_spec = {**cto_milestone, "name": "CTO", "stream_ids": [cto_stream], "milestone_stream": cto_stream}
    act_raw = (active_snapshot(ctx).read_stored() or (None,))[0] if owner_view else None
    act_inc, act_unr = bool(isinstance(act_raw, dict) and act_raw.get("coordinator_incomplete")), int(act_raw.get("coordinator_unreadable") or 0) if isinstance(act_raw, dict) else 0
    history_records, history_complete, history_unreadable = _stored_inventory(ctx, wake=True) if owner_view else (None, False, 0)
    by_identity = {(tid, n): r for src in (history_records or (), (tasks or {}).values()) for r in src if isinstance(tid := r.get("task_id"), str) and tid and isinstance(n := r.get("run_nonce"), str) and n} if owner_view else {}
    slugs, owner_waits, ambig_live, ambig_24h = {s.lower() for s in repos.values()}, (stored_owner_waits(ctx) if owner_view else None), 0, 0
    malformed_turns = sum(1 for r in (history_records or ()) if not isinstance(r.get("status"), str) or not r.get("status")) if owner_view else 0
    turns_by_stream, live_by_stream, settled_by_stream, delivery_by_stream, open_prs_by_stream = (defaultdict(list) for _ in range(5))
    deliveries_by_turn: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    uncertain_workers: set[str] = set()
    uncertain_merges: set[str] = set()
    pr_join_complete = True
    if owner_view:
        for rec in (tasks or {}).values():
            if rec.get("liveness") != "dead" and "orchestrator" not in rec:
                kind, o_stream, _, depth = _resolve_owner(rec, by_identity, ctx=ctx)
                ambig_live += kind == "unknown"
                if kind == "unknown" and isinstance(parent_stream := rec.get("parent_stream"), str):
                    uncertain_workers.add(parent_stream)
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
                if st == "done" and (mode := rec.get("mode")) != "read-only" and not review_typed(dict(rec)) and ((isinstance(mode, str) and mode in WRITE_CAPABLE_MODES) or bool(rec.get("delivery_pr") or rec.get("delivery_prs"))) and isinstance(msha := rec.get("delivery_merge_sha"), str) and _SHA40.fullmatch(msha) and _delivery_pr_keys(rec) and (rec.get("delivery_merged_at") is not None or isinstance(rec.get("delivery_pr_merged_at"), Mapping) or fin is None or fin >= cutoff_24h):
                    kind, o_stream, o_turn_key, _ = _resolve_owner(rec, by_identity, ctx=ctx)
                    if (kind == "unknown" and isinstance(parent_stream := rec.get("parent_stream"), str)
                            and any((stamp.date() >= now.date() if (stamp := _pr_delivery_merged_at(rec, key))
                                     else fin is None or fin.date() >= now.date()) for key, _ in _delivery_pr_keys(rec))):
                        uncertain_merges.add(parent_stream)
                    if o_stream:
                        delivery_by_stream[o_stream].append((rec, fin))
                    if o_turn_key:
                        deliveries_by_turn[o_turn_key].append(rec)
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
    details: dict[str, dict[str, Any]] = {}
    raw_aliases = [("cto", cto_aliases)]
    attr_summary = {"complete": tasks is not None and not act_inc and history_records is not None and history_complete and not (act_unr or history_unreadable or malformed_turns or ambig_live or ambig_24h), "unreadable_tasks": act_unr + history_unreadable + malformed_turns, "ambiguous_live_tasks": ambig_live, "ambiguous_24h_tasks": ambig_24h}
    unknown_res = {"status": "unknown", "complete": False, **dict.fromkeys(("finished_jobs", "failed_jobs", "merged_prs_count", "merged_prs", "unverifiable_merged_prs"))}
    waits_avail = isinstance(owner_waits, Mapping) and owner_waits.get("availability") == "available"
    history_ok = history_complete and not (history_unreadable or malformed_turns)
    if waits_avail and isinstance(owner_waits, Mapping):
        # The tracker supplies open requests with string lanes. Reject invalid
        # cached rows before either ticket or stream matching.
        owner_waits = {**owner_waits, "items": [
            item for item in owner_waits.get("items") or ()
            if isinstance(item, Mapping) and isinstance(item.get("lane"), str) and item.get("resolved_at") is None
        ]}
    cto_row: dict[str, Any] | None = None
    cto_public_state = "unknown"
    history_by_ticket = None
    for anchor, spec in [(None, cto_spec), *streams.items()]:
        cto = anchor is None
        is_resting_cfg = bool(spec.get("resting"))
        if spec.get("external_lead") and isinstance(anchor, str):
            if owner_view:
                external = {"id": anchor, "name": spec["name"], "owner_label": spec["external_lead"],
                            "owner_kind": "external", "owner_state": "external", "state": "external",
                            "next": spec.get("configured_next"), "report_state": "not_applicable",
                            "attention": False, "resting": False}
                rows.append(external)
                details[anchor] = {"schema_version": "coordinator-detail.v1", "coordinator": external,
                                   "team": None, "ledger": {"entries": [], "open_points": [], "sources": {}}}
            continue
        if spec.get("streamless") and isinstance(anchor, str):
            cfg_owner, repository, ticket_num = spec.get("configured_owner", "none"), spec.get("repository"), spec["ticket_number"]
            state = cto_public_state if cfg_owner == "cto" else ("missing" if leases is not None else "unknown")
            if not owner_view:
                if policy_available and (p_st := "live" if state in {"running", "waiting"} else "resting" if state in {"finished", "missing"} else None):
                    rows.append({"name": spec["name"], "state": p_st})
                continue
            public_repo = repos.get(repository) if isinstance(repository, str) else None
            area_tickets = {f"{repo.lower()}#{ticket_num}" for repo in (public_repo, repository) if repo}
            if history_by_ticket is None:
                # Ownership resolution can add older parent records to this snapshot.
                history_by_ticket = _index_task_tickets(by_identity.values())
            # Keep snapshot order across both aliases so equal ledger timestamps stay stable.
            area_hist = [r for _, r in merge(*(history_by_ticket.get(ticket, ()) for ticket in area_tickets))]
            area_live = [(r, 1) for r in (tasks or {}).values() if r.get("liveness") != "dead" and "orchestrator" not in r and _task_ticket_key(r) in area_tickets]
            area_prs = [lnk for t, lnk in open_prs if _task_ticket_key(t) in area_tickets and t.get("mode") != "read-only" and not review_typed(dict(t))]
            area_settled = [r for r in area_hist if isinstance(st := r.get("status"), str) and st in RELEASED_TASK_STATUSES and st != "dry_run" and (fin := panel_values.parse_iso_datetime(r.get("finished_at"))) is not None and cutoff_24h <= fin <= now]
            area_deliveries = [(r, panel_values.parse_iso_datetime(r.get("finished_at"))) for r in area_hist if r.get("status") == "done" and r.get("mode") != "read-only" and not review_typed(dict(r)) and isinstance(ms := r.get("delivery_merge_sha"), str) and _SHA40.fullmatch(ms) and _delivery_pr_keys(r)]
            lost = cfg_owner == "cto" and state == "missing" and not is_resting_cfg
            roster_state = "unreadable" if leases is None or tasks is None or state == "unknown" else "assigned" if state in {"running", "waiting"} else "resting" if is_resting_cfg else "unowned"
            owner_state = "missing" if lost else "unknown" if roster_state == "unreadable" else "works" if state == "running" else "waits" if state == "waiting" else "resting" if is_resting_cfg else "unowned"
            worker_rows = _worker_rows_for(area_live, slugs, now)
            pr_links = list({i.get("_dedupe") or i.get("url"): {"name": i["name"], "url": i["url"]} for i in area_prs}.values())
            pr_complete, hist_avail = pr_read_complete and pr_join_complete, history_records is not None
            hist_complete = hist_avail and history_complete and not (history_unreadable or malformed_turns or ambig_24h)
            results_24h = _results_24h_for(area_deliveries, area_settled, slugs=slugs, cutoff_24h=cutoff_24h, now=now, hist_complete=hist_complete) if hist_avail else dict(unknown_res)
            waits = [{"on": "owner", "since": panel_values.timestamp(i.get("since")), "source": "owner_wait", "summary": i.get("what")} for i in ((owner_waits.get("items") or ()) if waits_avail and isinstance(owner_waits, Mapping) else ()) if isinstance(i, Mapping) and isinstance(repository, str) and any(isinstance(b, Mapping) and b.get("repo") == repository and b.get("number") == ticket_num for b in ((i.get("blocks") or {}).get("public") if isinstance(i.get("blocks"), Mapping) else ()) or ())]
            m_url, goal_tkt = (f"https://github.com/{public_repo}/issues/{ticket_num}" if public_repo else None), (f"{public_repo}#{ticket_num}" if public_repo else None)
            cto_src = cto_row if cfg_owner == "cto" and cto_row else {}
            rows.append(row := {
                "name": spec["name"], "answers_for": spec["answers_for"], "coordinator": cto_src.get("coordinator"), "owner_label": "CTO" if cfg_owner == "cto" else None, "owner_kind": "cto" if cfg_owner == "cto" else "none", "model": cto_src.get("model"),
                "state": state, "owner_state": owner_state, "resting": owner_state == "resting", "since_at": cto_src.get("since_at"), "until_at": cto_src.get("until_at"), "ended_at": None, "next": spec.get("configured_next"),
                "attention": lost, "milestone": {"name": spec["milestone"], "url": m_url}, "task": None, "blocker": None, "landed": None, "need": None, "workers": worker_rows if tasks is not None else None,
                "report_state": "not_applicable", "last_report_at": None, "context_percent": None, "pull_requests": pr_links if pr_links or pr_complete else None, "pull_requests_complete": pr_complete,
                "id": anchor, "roster_state": roster_state, "liveness": cto_src.get("liveness") or ("not_applicable" if state == "missing" else "unknown"), "attention_reason": "missing" if lost else None, "goal": {"title": spec["answers_for"], "ticket": goal_tkt, "url": m_url},
                "workers_complete": tasks is not None and not act_inc and not act_unr and all(w["liveness"] == "alive" for w in worker_rows), "waits": waits, "waits_state": ("waiting" if waits_avail else "partial") if waits else ("none" if waits_avail else "unknown"), "results_24h": results_24h,
            })
            row["results_today"] = _today(area_deliveries, slugs, now, available=hist_avail, complete=history_ok)
            ledgers[anchor] = partial(_build_ledger, ctx=ctx, spec=spec, turns=[], current_turn=None, current_report=(None, None), deliveries_by_turn=deliveries_by_turn, area_tasks=area_hist, waits=waits, waits_avail=waits_avail, hist_avail=hist_avail, hist_complete=hist_complete, slugs=slugs, now=now)
            details[anchor] = {"schema_version": "coordinator-detail.v1", "registry_available": roster is not None, "reporting_policy_available": policy_available, "coordinator": row, "team": row["workers"], "history_24h": {"window_hours": 24, **results_24h}, "ledger": None, "attribution_summary": attr_summary}
            continue
        choices = [(stream_id, (leases or {}).get(stream_id, {})) for stream_id in spec["stream_ids"]]
        stream, lease = max(choices, key=lambda pair: (
            _live_lease(pair[1], now), pair[1].get("heartbeat_at") or "",
        ))
        live = _live_lease(lease, now)
        is_turn = lease.get("holder_harness") == TURN_HOLDER_HARNESS
        turn, unread = None, False
        try:
            turn = _turn_for_lease(ctx, stream, lease) if stream and is_turn and not cto else None
        except (OSError, task_store.TaskRecordError):
            unread = True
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
        elif registered and leases is not None and not live and not unread and (
            lease.get("state") in {None, "released", "expired"}
            or (panel_values.parse_iso_datetime(lease.get("expires_at")) is not None and (turn is not None or not is_turn))
        ):  # a turn whose record cannot be read, or that still holds a lease without having one, stays unknown
            state = "missing"
        if not registered and state != "running":
            continue
        if cto:
            cto_public_state = state
        if not owner_view:
            if policy_available and (p_st := "live" if state in {"running", "waiting"} else "resting" if state in {"finished", "missing"} else None):
                rows.append({"name": spec["name"], "state": p_st})
            continue
        liveness = "dead" if obs == "dead" else ("alive" if (cto and state == "running") or obs == "alive" else "not_applicable" if state in {"finished", "missing"} else "unknown")
        at, report = _last_report(ctx, turn, now) if turn else (None if state == "missing" else "unknown", None)
        landed_at = report.get("landed_at", at) if report else None
        age_anchor = panel_values.parse_iso_datetime(at if at != "unknown" else None)
        if age_anchor is None and turn is not None:
            if state == "finished":
                age_anchor = panel_values.parse_iso_datetime(turn.get("finished_at"))
            elif at is None:
                age_anchor = panel_values.parse_iso_datetime(turn.get("started_at"))
        contact = _last_contact(ctx, turn, now) if turn and state == "running" else None
        if contact and (age_anchor is None or contact > age_anchor):
            age_anchor = contact
        overdue = bool(expected and not is_resting_cfg and state == "running" and age_anchor
                       and now - age_anchor >= timedelta(minutes=spec.get("silence_minutes", _DEFAULT_SILENCE_MINUTES)))
        if state == "running" and report and re.match(r"^waiting\b", report.get("moving", ""), re.IGNORECASE):
            state = "waiting"
        # A seat that ended or rests is over, not missing. Missing is the CTO, who always runs, and a turn whose record
        # still says that it runs while its lease is gone.
        lost = state == "missing" and (cto or status in _ACTIVE_STATES)
        coord_id, cur_key = ("cto" if anchor is None else anchor), ((turn["task_id"], turn["run_nonce"]) if turn else None)
        has_succ = bool(turn and stream and any((t.get("task_id"), t.get("run_nonce")) != cur_key and (panel_values.parse_iso_datetime(t.get("started_at")) or epoch_min) > (panel_values.parse_iso_datetime(turn.get("started_at")) or epoch_min) for t in turns_by_stream.get(stream, ()))) or lease.get("session_state") == "rolling"
        roster_state = "unreadable" if leases is None or tasks is None or state == "unknown" else "assigned" if state in {"running", "waiting"} else "succeeded_by" if has_succ else "ended" if (state == "finished" or turn is not None or lease.get("state") in {"released", "expired"}) else "resting"
        ended_native = turn is None and state == "missing" and lease.get("state") is not None
        if ended_native and roster_state == "resting":
            roster_state = "ended"
        succ_known = history_records is not None and history_complete and not malformed_turns
        ended_turn = bool(expected and not is_resting_cfg and not cto and ((turn is not None and status in (RELEASED_TASK_STATUSES - {"dry_run"})) or ended_native) and not has_succ)
        full_turn = _read_full_turn(ctx, turn) if turn else None
        ended_at = panel_values.timestamp(turn.get("finished_at")) if turn and status in RELEASED_TASK_STATUSES else None
        raw_next_start: object = None
        if full_turn is not None:
            handoff_receipt = full_turn.get("orchestrator_handoff_receipt")
            if isinstance(handoff_receipt, Mapping) and "next_start" in handoff_receipt:
                raw_next_start = handoff_receipt.get("next_start")
            elif "next_start" in full_turn:
                raw_next_start = full_turn.get("next_start")
            elif "next_start" in spec:
                raw_next_start = spec.get("next_start")
        elif "next_start" in spec:
            raw_next_start = spec.get("next_start")
        planned_next_start = (
            _planned_start(raw_next_start, now, ended_at=ended_at)
            if expected and not is_resting_cfg and not cto and state not in {"running", "waiting"} and not lost and obs != "dead" and not has_succ and roster_state != "unreadable"
            else None
        )
        ended_no_succ = ended_turn and succ_known and planned_next_start is None
        attention_reason = "supervisor_dead" if obs == "dead" else "missing" if lost else "report_overdue" if overdue else "ended_without_successor" if ended_no_succ else None
        owner_state = "ended_without_successor" if (obs == "dead" or ended_no_succ or (lost and not cto)) else "missing" if (lost and cto) else "unknown" if (roster_state == "unreadable" or (ended_turn and not succ_known)) else ("silent" if overdue else "waits" if state == "waiting" else "works") if state in {"running", "waiting"} else "planned" if planned_next_start is not None else "unowned" if (expected and not is_resting_cfg and not cto and roster_state == "resting") else "resting"
        planned_out = planned_next_start if owner_state == "planned" else None
        stream_workers = [] if cto else [item for sid in spec["stream_ids"] if sid for item in live_by_stream.get(sid, ())]
        worker_rows = _worker_rows_for(stream_workers, slugs, now)
        pr_links = list({item.get("_dedupe") or item.get("url"): {"name": item["name"], "url": item["url"]} for item in ([] if cto else [i for sid in spec["stream_ids"] if sid for i in open_prs_by_stream.get(sid, ())])}.values())
        pr_complete, hist_avail = pr_read_complete and pr_join_complete and not cto and (bool(turn) or (history_records is not None and history_complete)), history_records is not None
        hist_complete = hist_avail and history_complete and not (history_unreadable or malformed_turns or ambig_24h)
        results_24h = _results_24h_for([e for sid in spec["stream_ids"] if sid for e in delivery_by_stream.get(sid, ())], [e for sid in spec["stream_ids"] if sid for e in settled_by_stream.get(sid, ())], slugs=slugs, cutoff_24h=cutoff_24h, now=now, hist_complete=hist_complete) if (hist_avail and not cto) else dict(unknown_res)
        repository = spec.get("repository")
        public_repo = repos.get(repository) if isinstance(repository, str) else None
        milestone_stream = spec.get("milestone_stream", anchor)
        context_session = lease.get("session_id") if state == "running" and not turn else None
        session_model, context_percent = _context_for_session(ctx, context_session, now)
        if turn:
            context_percent = _context_for_turn(ctx, turn, now)
            since_at, until_at, next_text = _turn_meta(ctx, turn, lease, state=state, live=live, report=report, spec=spec, full=full_turn)
        else:
            since_at, until_at, next_text = None, (panel_values.timestamp(lease.get("expires_at")) if live else None), spec.get("configured_next")
        coord_agent = panel_values.choice(lease.get("holder_agent"), panel_values.AGENTS) if live or turn else None
        epics = {int(s[5:]) for s in spec["stream_ids"] if isinstance(s, str) and s.startswith("epic:") and s[5:].isdigit()}
        waits = [{"on": "owner", "since": panel_values.timestamp(i.get("since")), "source": "owner_wait", "summary": i.get("what")} for i in ((owner_waits.get("items") or ()) if waits_avail and isinstance(owner_waits, Mapping) else ()) if isinstance(i, Mapping) and ((cto and i.get("lane") in {"cto", "claude-cto"}) or (isinstance(repository, str) and any(isinstance(b, Mapping) and b.get("repo") == repository and b.get("number") in epics for b in ((i.get("blocks") or {}).get("public") if isinstance(i.get("blocks"), Mapping) else ()) or ())))]
        if cto:
            waits.sort(key=lambda item: panel_values.parse_iso_datetime(item.get("since")) or epoch_min, reverse=True)
            waits = waits[:5]
        if report and (wt := report.get("need") or report.get("stuck") or (report["moving"] if re.match(r"^waiting\b", report.get("moving") or "", re.IGNORECASE) else "")):
            low = wt.casefold()
            waits.append({"on": "cto" if re.search(r"\bcto\b", low) else "owner" if re.search(r"\b(owner|operator|user|human|approval|decision)\b", low) else "check" if re.search(r"\b(ci|check|checks|test|tests|review|queue|merge)\b", low) else "other_work" if re.search(r"\b(worker|stream|pr|build|dependency|task|upstream|other)\b", low) else "unknown", "since": at if at and at != "unknown" else None, "source": "report", "summary": wt})
        waits_state = ("waiting" if (cto or at != "unknown") and waits_avail else "partial") if waits else ("none" if (cto or at != "unknown") and waits_avail else "unknown")
        m_url, t_tkt, w_vis = (f"https://github.com/{public_repo}/issues/{milestone_stream[5:]}" if public_repo and milestone_stream else None), (_public_check(turn, slugs)[1] if turn else None), tasks is not None and not cto and (turn is not None or bool(stream_workers))
        rows.append(row := {
            "name": spec["name"],
            "coordinator": coord_agent,
            "model": _task_model(turn) if turn else session_model,
            "state": state,
            "attention": attention_reason is not None,
            "answers_for": spec.get("answers_for") or spec.get("milestone") or spec["name"], "owner_label": "CTO" if cto else (coord_agent if state in {"running", "waiting"} or turn else None), "owner_kind": "cto" if cto else ("turn" if turn else "driver" if live else "none"),
            "owner_state": owner_state, "resting": owner_state in {"resting", "planned"}, "since_at": since_at, "until_at": until_at, "ended_at": ended_at, "next": next_text, "next_start": planned_out,
            "milestone": {"name": spec["milestone"], "url": f"https://github.com/{public_repo}/issues/{milestone_stream[5:]}" if public_repo and milestone_stream else None} if "milestone" in spec else None,
            "task": report.get("moving") if report and owner_view else None,
            "blocker": (report["stuck"] or "None reported") if report and "stuck" in report and owner_view else None,
            "landed": report.get("landed") if report and landed_at and landed_at.startswith(now.date().isoformat()) else None,
            "need": report.get("need") if report and owner_view else None,
            "workers": worker_rows if w_vis else None,
            "report_state": "not_applicable" if cto else "overdue" if overdue else "unknown" if at == "unknown" else "none" if at is None else "reported",
            "last_report_at": at if at != "unknown" else None,
            "report_partial_at": report.get("partial_at") if report else None,
            "context_percent": context_percent,
            "pull_requests": pr_links if pr_links or pr_complete else None,
            "pull_requests_complete": pr_complete,
            "id": coord_id, "roster_state": roster_state, "liveness": liveness, "attention_reason": attention_reason,
            "goal": {"title": spec.get("milestone") or spec["name"], "ticket": t_tkt or (f"{public_repo}#{milestone_stream[5:]}" if public_repo and milestone_stream else None), "url": (f"https://github.com/{t_tkt.partition('#')[0]}/issues/{t_tkt.partition('#')[2]}" if t_tkt else None) or m_url},
            "workers_complete": w_vis and not act_inc and not act_unr and uncertain_workers.isdisjoint(spec["stream_ids"]) and all(w["liveness"] == "alive" for w in worker_rows), "waits": waits, "waits_state": waits_state, "results_24h": results_24h,
        })
        if cto:
            cto_row = row
        else:
            row["last_contact_at"] = panel_values.isoformat_z(contact) if contact else None
            row["results_today"] = _today(
                [e for sid in spec["stream_ids"] for e in delivery_by_stream.get(sid, ())],
                slugs, now, available=hist_avail, complete=history_ok,
                ambiguous=not uncertain_merges.isdisjoint(spec["stream_ids"]),
            )
        ledgers[coord_id] = partial(_build_ledger, ctx=ctx, spec=spec, turns=[t for sid in spec["stream_ids"] if sid for t in turns_by_stream.get(sid, ())], current_turn=turn, current_report=(at, report), deliveries_by_turn=deliveries_by_turn, area_tasks=[], waits=waits, waits_avail=waits_avail, hist_avail=hist_avail, hist_complete=hist_complete, slugs=slugs, now=now)
        details[coord_id] = {"schema_version": "coordinator-detail.v1", "registry_available": roster is not None, "reporting_policy_available": policy_available, "coordinator": row, "team": row["workers"], "history_24h": {"window_hours": 24, **results_24h}, "ledger": None, "attribution_summary": attr_summary}
        raw_aliases.append((coord_id, [sid for sid in spec["stream_ids"] if isinstance(sid, str) and sid != coord_id]))

    aliases = {sid: cid for cid, sids in raw_aliases for sid in sids if sid not in details}
    rows.sort(key=lambda row: (row["name"].casefold() if not owner_view else (not row["attention"], row["name"].casefold())))
    headers = panel_values.snapshot_headers(snapshot_age, _COORDINATOR_STALE_AFTER_S, unavailable=not policy_available or leases is None)
    return {"schema_version": "coordinator-status.v1", "registry_available": roster is not None, "reporting_policy_available": policy_available, **({"attribution_summary": attr_summary} if owner_view else {}), "coordinators": rows}, details, aliases, headers, ledgers


def _coordinator_views(ctx: MonitorContext, *, owner_view: bool, include_ledger: bool, timeout_s: float | None = None) -> tuple[
    dict[str, Any], dict[str, dict[str, Any]], dict[str, str], dict[str, str],
]:
    # Only the trusted pair shares an observation. Finish it before reading any
    # historical reports so a stalled ledger cannot hold up the roster.
    batch = collector_task_batch(ctx.roots.resolved_tasks_dir) if owner_view else None
    build = partial(_build_coordinators, ctx, owner_view=owner_view)
    # A slow sibling still has the full collection budget, including on cold start.
    roster, details, aliases, headers, ledgers = (
        batch.once("trusted-coordinators", build, timeout=timeout_s) if batch and timeout_s is not None else build()
    )
    if include_ledger:
        with ExitStack() as stack:
            @cache
            def reading() -> tuple[Any, str]:
                try:
                    return stack.enter_context(_read_connection(ctx))
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    return None, "unavailable"

            def read_report(context: MonitorContext, turn: dict[str, Any], now: datetime) -> tuple[str | None, dict[str, str] | None]:
                return _last_report(context, turn, now, reading=reading())

            details = dict(details)
            for key, ledger in ledgers.items():
                details[key] = {**details[key], "ledger": ledger(read_report if batch else _last_report)}
    return roster, details, aliases, headers


@router.get("/v1/coordinators")
def coordinator_status(request: Request, ctx: MonitorContext = Depends(get_ctx), view: Literal["details"] | None = Query(default=None)) -> JSONResponse:
    """Project coordinator observations without serving task identities or Fleet message bodies."""
    owner_view = local_body_read_access_refusal(request) is None
    if view == "details" and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    roster_payload, details, aliases, headers = _coordinator_views(
        ctx, owner_view=owner_view, include_ledger=(view == "details"), timeout_s=request.scope.get("snapshot_timeout_s"),
    )
    return JSONResponse({"schema_version": "coordinator-details.v1", "details": details, "aliases": aliases} if view == "details" else roster_payload, headers=headers)


@router.get("/v1/coordinators/{coordinator_id}")
def coordinator_detail(coordinator_id: str, request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Trusted Monitor detail for one coordinator's goal, team, 24h results, waits and ledger."""
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    canonical = "cto" if coordinator_id == "cto" else coordinator_id if _AREA_ID_RE.fullmatch(coordinator_id) else _valid_stream_id(coordinator_id) if coordinator_id.startswith("epic:") else None
    if canonical is None:
        raise HTTPException(status_code=400, detail="invalid coordinator id")
    _, details, aliases, headers = _coordinator_views(ctx, owner_view=True, include_ledger=True)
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
