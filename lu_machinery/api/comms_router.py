"""
Comms API router — Fleet Comms metrics, plane status and inbox counts.

Mounted at /api/comms/ in main.py. ``/api/comms/batch-progress*`` (curriculum
batch progress) is a product route in ``scripts.project_api.batch_progress``
under the same prefix (Monitor split, C-4687).

Endpoints:
  GET /api/comms/v1/plane-status       Message-plane mode + schema + parity (read-only)
  GET /api/comms/live-activity         Module-level live feed
  GET /api/comms/inbox                 Queued Fleet Comms deliveries for one agent (body-free)
  GET /api/comms/v1/metrics            Authority failure metrics
  GET /api/comms/v1/dead-letters       Paginated body-free dead-letter events (delivery + job)

Retired with the legacy broker and channel stores (#515), each a 410 naming
its replacement: the /channels/{name} reads, /by-module, POST /cleanup,
POST /acknowledge/{id} and POST /channels/{name}/post.
"""

import asyncio
import logging
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError
from lu_machinery.common.task_store_paths import collector_task_batch
from lu_machinery.control_plane.storage import Authority, ControlPlaneError, StoreId, resolve_authority
from lu_machinery.fleet_comms.agent_success_metrics import collect_agent_success
from lu_machinery.fleet_comms.authority import AUTHORITY_MESSAGE_ID_RE, CLEANUP_EXPIRY_REASON
from lu_machinery.fleet_comms.efficiency_metrics import (
    AUTHORITY_DEAD_LETTER_ID_RE,
    AUTHORITY_DELIVERY_ID_RE,
    AUTHORITY_JOB_ID_RE,
    DEAD_LETTER_CAUSES,
    EVENT_SET_VERSION_RE,
    EXPECTED_CLEANUP_REASONS,
    OBSERVATION_WINDOWS,
    RECENT_DEAD_LETTERS_LIMIT,
    collect_dead_letter_events_authority,
    collect_efficiency_metrics_authority,
    format_utc_z,
    load_fleet_seat_roster,
    normalize_observation_time,
    observation_window_bounds,
    recipient_seat_map,
)
from lu_machinery.fleet_comms.message_plane import read_plane_status
from lu_machinery.fleet_comms.opsec_store import (
    COMMS_RESPONSE_SCHEMA_VERSION,
    comms_plane_store,
)
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root
from lu_machinery.session_streams.model import parse_timestamp

from . import fleet_router, panel_values
from .monitor_context import MonitorContext, get_ctx
from .state_helpers import (
    cache_get,
    cache_get_or_compute_async,
    cache_get_stored,
    ctx_scoped_ttl_key,
    schedule_cache_refresh,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["comms"])

# Roots are read from MonitorContext via Depends(get_ctx) (#7269 step 5): this
# module keeps no module-global Path seams.

# ==================== HEALTH ====================


@router.get("/v1/plane-status")
def message_plane_status(ctx: MonitorContext = Depends(get_ctx)):
    """Read-only fleet message-plane status (PR-K-ish / #5512 parity surface).

    Reports ``FLEET_COMMS_MESSAGE_PLANE`` mode (default off), schema migration
    version when ``batch_state/fleet-comms/v1/comms.sqlite3`` exists, and a
    recent parity telemetry summary when the optional JSONL file is present.
    Never writes or migrates.
    """
    return read_plane_status(repo_root=ctx.roots.state_root)


# ==================== LIVE ACTIVITY ====================


_LIVE_ACTIVITY_TTL_S = 30.0
_LIVE_ACTIVITY_MAX_MINUTES = 120
_LIVE_STATE_MAX_BYTES = 1024 * 1024


def _directory_entries(path: Path, *, root: bool = False) -> Iterator[Path]:
    try:
        yield from path.iterdir()
    except FileNotFoundError:
        return
    except OSError:
        if root:
            raise


def _scan_live_activity(track_dirs: tuple[Path, ...], now: float) -> list[dict]:
    """Scan legacy and v6 state files for live module-level activity."""
    cutoff = now - (_LIVE_ACTIVITY_MAX_MINUTES * 60)
    activities: list[dict] = []

    for track_dir in track_dirs:
        orch_dir = track_dir / "orchestration"
        track = track_dir.name
        for module_dir in _directory_entries(orch_dir):
            state_files = [
                module_dir / "state.json",
                module_dir / "state-v3.json",
            ]
            recent_state_file = None
            recent_mtime = 0.0
            for state_file in state_files:
                try:
                    file_stat = state_file.stat()
                except OSError:
                    continue
                mtime = file_stat.st_mtime
                if not stat.S_ISREG(file_stat.st_mode) or mtime < cutoff or mtime <= recent_mtime:
                    continue
                recent_state_file = state_file
                recent_mtime = mtime
            if recent_state_file is None:
                continue

            try:
                with recent_state_file.open("rb") as handle:
                    raw = handle.read(_LIVE_STATE_MAX_BYTES + 1)
                if len(raw) > _LIVE_STATE_MAX_BYTES:
                    continue
                state = json_depth.loads(raw, max_depth=512)
            except (ValueError, RecursionError, OSError):
                continue
            if not isinstance(state, dict):
                continue

            slug = state.get("slug", module_dir.name)
            phases = state.get("phases", {})

            if not isinstance(phases, dict):
                continue

            # Find the latest phase
            latest_phase = None
            latest_ts = ""
            for phase_key, phase_data in phases.items():
                if not isinstance(phase_data, dict):
                    continue
                ts = phase_data.get("ts", "")
                if isinstance(ts, str) and ts > latest_ts:
                    latest_ts = ts
                    latest_phase = phase_key

            if not latest_phase:
                continue

            phase_data = phases[latest_phase]
            phase_status = phase_data.get("status", "unknown")

            # Check if there are recently modified files in the module dir
            # (indicates active work beyond just the state file)
            recent_files = []
            for f in _directory_entries(module_dir):
                try:
                    file_stat = f.stat()
                except OSError:
                    continue
                if stat.S_ISREG(file_stat.st_mode) and file_stat.st_mtime > cutoff:
                    recent_files.append((f.name, int(now - file_stat.st_mtime)))

            activities.append(
                {
                    "track": track,
                    "slug": slug,
                    "phase": latest_phase.replace("v3-", "Phase "),
                    "phase_status": phase_status,
                    "timestamp": latest_ts,
                    "seconds_ago": int(now - recent_mtime),
                    "task_id": phase_data.get("task_id", ""),
                    "mode": phase_data.get("mode", ""),
                    "recent_files": recent_files,
                }
            )

    # Sort by most recent first
    activities.sort(key=lambda a: a["seconds_ago"])
    return activities


def _scan_recent_completions(track_dirs: tuple[Path, ...], minutes: int = 60) -> list[dict]:
    """Scan research files created recently for a completion feed."""
    now = time.time()
    cutoff = now - (minutes * 60)
    completions: list[dict] = []

    for track_dir in track_dirs:
        research_dir = track_dir / "research"
        track = track_dir.name
        for rf in _directory_entries(research_dir):
            if not rf.name.endswith("-research.md"):
                continue
            try:
                file_stat = rf.stat()
            except OSError:
                continue
            mtime = file_stat.st_mtime
            if not stat.S_ISREG(file_stat.st_mode) or mtime < cutoff:
                continue
            completions.append(
                {
                    "track": track,
                    "slug": rf.stem.replace("-research", ""),
                    "type": "research",
                    "seconds_ago": int(now - mtime),
                    "size_kb": round(file_stat.st_size / 1024, 1),
                    "timestamp": datetime.fromtimestamp(mtime, tz=UTC).isoformat(),
                }
            )

    completions.sort(key=lambda c: c["seconds_ago"])
    return completions


@router.get("/live-activity")
async def live_activity(
    minutes: int = Query(15, ge=1, le=_LIVE_ACTIVITY_MAX_MINUTES),
    limit: int = Query(30, ge=1, le=500, description="Echoed as dispatch_limit; the broker dispatch feed is removed"),
    ctx: MonitorContext = Depends(get_ctx),
):
    """Module-level live feed: in-progress modules, recent completions, recent dispatches."""
    def collect() -> tuple[datetime, list[dict], list[dict]]:
        observed_at = datetime.now(UTC)
        now = time.time()
        track_dirs = tuple(_directory_entries(ctx.roots.curriculum_root, root=True))
        return observed_at, _scan_live_activity(track_dirs, now), _scan_recent_completions(track_dirs)

    key = ctx_scoped_ttl_key(ctx, "comms-live-activity", ctx.roots.curriculum_root)
    try:
        observed_at, acts, completions = await cache_get_or_compute_async(key, _LIVE_ACTIVITY_TTL_S, collect)
    except OSError:
        return JSONResponse({"detail": "live activity could not be read"}, status_code=503)

    age = max(0, int((datetime.now(UTC) - observed_at).total_seconds()))
    window = minutes * 60
    in_progress = [
        {
            **activity,
            "seconds_ago": activity["seconds_ago"] + age,
            "recent_files": [name for name, seconds in activity["recent_files"] if seconds + age < window],
        }
        for activity in acts
        if activity["seconds_ago"] + age <= window
    ]

    # The broker dispatch feed is removed with the legacy store (#515); its keys stay empty.
    return {
        "generated_at": observed_at.isoformat(),
        "in_progress": in_progress,
        "recent_completions": [
            {**completion, "seconds_ago": completion["seconds_ago"] + age}
            for completion in completions[:30]
            if completion["seconds_ago"] + age <= 3600
        ],
        "recent_dispatches": [],
        "dispatch_limit": limit,
        "dispatch_next_cursor": None,
    }


# ==================== ACTIONS ====================


@router.post("/cleanup")
async def cleanup_zombies(max_age_hours: float = Query(24.0)):
    """Retired legacy mutation endpoint."""
    _ = max_age_hours
    return JSONResponse(
        status_code=410,
        content={"error": "legacy comms writes retired; use fleet-comms authority tooling"},
    )


@router.post("/acknowledge/{message_id}")
async def acknowledge_message(message_id: int):
    """Retired legacy mutation endpoint."""
    _ = message_id
    return JSONResponse(
        status_code=410,
        content={"error": "legacy acknowledge retired; use fleet-comms delivery receipts"},
    )


# ══════════════════════════════════════════════════════════════════
# Retired legacy channel routes (#1190 Phase B.3, removed in #515)
# ══════════════════════════════════════════════════════════════════
#
# Every route answers 410 naming its replacement; authority writes enter
# through fleet-comms and the Monitor API stays read-only.


class ChannelPostRequest(BaseModel):
    """Pydantic body for POST /channels/{name}/post."""

    body: str
    to_agents: list[str] = []
    parent_id: str | None = None
    correlation_id: str | None = None
    from_agent: str = "user"
    auto_snapshot: bool = True


def _retired_read(replacement: str) -> JSONResponse:
    """A legacy store read removed with the broker and channel stores (#515)."""
    return JSONResponse(
        status_code=410,
        content={"error": "retired: the legacy broker and channel stores are removed (#515)", "replacement": replacement},
    )


_CHANNEL_READ_REPLACEMENT = (
    "channel-wide history is retired; a seat reads its own deliveries with "
    "<project python> -I -m lu_machinery.fleet_comms deliveries pending --recipient <slot>, then "
    "<project python> -I -m lu_machinery.fleet_comms deliveries receive --recipient <slot> "
    "--worker-id <slot>; ACP discussions: "
    "GET /api/fleet/acp/conversations (metadata) and "
    "GET /api/runtime/acp/conversations/<conversation-id>/transcript (loopback only)"
)


@router.get("/channels/{name}")
@router.get("/channels/{name}/messages")
@router.get("/channels/{name}/deliveries")
def retired_channel_reads(name: str):
    """Retired legacy channel store reads."""
    _ = name
    return _retired_read(_CHANNEL_READ_REPLACEMENT)


@router.get("/channels/{name}/threads/{thread_id}")
def retired_channel_thread(name: str, thread_id: str):
    """Retired legacy channel thread read."""
    _ = (name, thread_id)
    return _retired_read(_CHANNEL_READ_REPLACEMENT)


@router.post("/channels/{name}/post")
async def post_to_channel(name: str, req: ChannelPostRequest, request: Request):
    """Retired browser channel mutation endpoint."""
    _ = (name, req, request)
    return JSONResponse(
        status_code=410,
        content={"error": "browser channel writes retired; the Monitor API is read-only"},
    )

@router.get("/by-module/{track}/{slug}")
def retired_messages_by_module(track: str, slug: str):
    """Retired legacy broker trail for a module."""
    _ = (track, slug)
    return _retired_read("GET /api/fleet/requests")


# ==================== INBOX (#1309) ====================


@router.get("/inbox")
def comms_inbox(
    agent: str = Query(..., description="Target agent slot (e.g. 'claude-cto', 'codex-infra')."),
    limit: int = Query(10, ge=1, le=50, description="Max delivery message ids to return."),
    ctx: MonitorContext = Depends(get_ctx),
):
    """Queued Fleet Comms deliveries for one roster seat: count and message ids, never bodies.

    The cheap cold-start "do I have work waiting" check (GH #1309), read from
    the authority plane (``pending_delivery_snapshot``). ``probe`` is ``ok``
    only when the plane was read; otherwise ``count`` is null (unknown, never
    zero). Read the deliveries with ``<python> -I -m lu_machinery.fleet_comms
    deliveries receive --recipient <seat> --worker-id <seat>``.
    """
    from lu_machinery import agent_identity  # noqa: PLC0415 — roster on demand
    from lu_machinery.fleet_comms.authority import (  # noqa: PLC0415 — authority stack on demand
        DURABLE_CTO_RECIPIENT,
        _load_roster,
        load_external_recipients,
        pending_delivery_snapshot,
    )
    from lu_machinery.orchestration.handoff_slot_registry import (  # noqa: PLC0415 — roster on demand
        is_registered_slot,
        registry_readable,
    )

    # Pass the configured spelling to the plane, including external recipients
    # which have no launcher slot.
    try:
        external, _availability = load_external_recipients(agent_identity.default_assignments_path())
        seat = next((name for name in external if name == agent), None)
        if seat is None:
            roster, _complete = _load_roster()
            seat = next(
                (name for name in roster if name == agent and (
                    name == DURABLE_CTO_RECIPIENT or (registry_readable() and is_registered_slot(name))
                )),
                None,
            )
    except (MachineryConfigError, OSError, RuntimeError, ValueError):
        seat = None
    snapshot: dict = {"probe": "unknown"}
    if seat is not None:
        try:
            plane_root = default_plane_root(repo_root=ctx.roots.state_root)
        except (PlaneRootAnchorError, MachineryConfigError, OSError, ValueError):
            pass  # same fail-open rule as the metrics route: an unanchored plane is unknown, never a 500
        else:
            snapshot = pending_delivery_snapshot(seat, root=plane_root, limit=limit)
    return {
        "agent": agent,
        "count": snapshot.get("count"),
        "ids": list(snapshot.get("ids") or []),
        "truncated": bool(snapshot.get("truncated", False)),
        "limit": limit,
        "probe": snapshot.get("probe", "unknown"),
        "content_included": False,
        "source": "authority",
    }


def _authority_plane_db(ctx: MonitorContext) -> Path:
    # EXACT mirror of fleet_router._plane_db_path (#7505 CF r1: the two
    # surfaces must never resolve the plane differently).
    return default_plane_root(repo_root=ctx.roots.state_root) / "comms.sqlite3"


def _authority_metrics_payload(
    collector, ctx: MonitorContext, empty_fields: dict | None = None, **kwargs
) -> dict:
    """#7486 (plan v3.1 item 5): metric routes follow the storage/plane switch.

    Fail-open like the fleet facade: absent local SQLite db -> db_missing (skipped
    when PostgreSQL is the configured authority); collector errors -> typed
    db_error code (never exception text) with store.reachable derived from the
    collector outcome.
    """
    zero = dict(empty_fields or {})
    is_pg = resolve_authority(StoreId.FLEET_COMMS) is Authority.PG
    try:
        db_path = _authority_plane_db(ctx)
    except Exception:
        if not is_pg:
            # Fail-open parity with the fleet facade: an unresolvable plane root
            # (retired local plane, non-git fixture) reads as missing, never a 500.
            return {
                "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
                "content_included": False,
                "source": "authority",
                "store": comms_plane_store(reachable=False),
                "availability": "plane_root_unavailable",
                "db_missing": True,
                **zero,
            }
        db_path = Path("comms.sqlite3")
    base = {
        "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
        "content_included": False,
        "source": "authority",
        "store": comms_plane_store(reachable=is_pg or db_path.is_file()),
    }
    if not is_pg and not db_path.is_file():
        # #7505 CF r1: keep the legacy zero-value shape fields so consumers
        # of the configured-default authority mode see a stable schema.
        return {**base, "availability": "db_missing", "db_missing": True, **zero}
    try:
        payload = collector(db_path, **kwargs)
    except (OSError, sqlite3.Error, ValueError, ControlPlaneError) as exc:
        logger.warning("comms authority collector unavailable: %s", type(exc).__name__)
        return {
            **base,
            "store": comms_plane_store(reachable=False),
            "availability": "collector_unavailable",
            "db_error": type(exc).__name__,
            **zero,
        }
    payload.update(base)
    payload["store"] = comms_plane_store(reachable=True)
    return payload


_METRIC_STATES = frozenset({
    "pending", "processing", "dispatched", "delivered", "failed", "queued", "leased",
    "running", "done", "complete", "completed", "succeeded", "cancelled", "expired", "dead_lettered",
    "dead_letter", "acknowledged", "sent", "received", "open", "closed", "resolved", "unknown",
})


def _metric_counts(raw: object, allowed: frozenset[str]) -> dict[str, int | float]:
    """Preserve the denominator, folding arbitrary database labels into unknown."""
    out: dict[str, int | float] = {}
    for key, value in panel_values.mapping(raw).items():
        count = panel_values.number(value)
        if count is None or count < 0:
            continue
        label = panel_values.choice(key, allowed, "unknown")
        out[label] = min(1e15, out.get(label, 0) + count)
    return out


def _public_agent_success(raw: object) -> dict:
    # Summary field names are authored here, not copied from task identities.
    from lu_machinery.fleet_comms import agent_success_metrics as metrics  # noqa: PLC0415

    fields = frozenset({
        "tasks", "roles", "review", "authoring", "other", "model_sources", "resolved", "requested",
        "status", "success", "terminal_success", "no_deliverable_reasons", "failure_classes",
        "median_wall_seconds", "reviews", "verdicts", "changes_requested", "rounds_to_approval",
        "findings", "finding_severities", "confirmed_findings", "confirmation_rate", "unobserved_finding_reviews",
        "tokens", "pr_opened", "pr_merged", "merge_group_ci_failures", "cost_usd", "value", "observed",
        "total", "coverage", "numerator", "denominator", "rate", "percent", "n", "count", "median", "rubric_agreement",
        "hot_records", "archive_records", "excluded_legacy", "excluded_dry_run", "invalid_records", "undated_records",
        "outside_window", "duplicate_runs", "unreadable_directories", "model_catalog_unavailable", "unknown",
    }) | set(metrics.STATUSES) | set(metrics.REASONS) | set(metrics.ERROR_CLASSES) | set(metrics.SEVERITIES) | set(metrics.TOKEN_ALIASES) | set(metrics.VERDICTS.values())

    def summary(value: object, depth: int = 0):
        if depth > 8:
            return None
        if isinstance(value, dict):
            return {key: summary(child, depth + 1) for key, child in value.items() if key in fields}
        return "unknown" if value == "unknown" else panel_values.number(value)

    row = panel_values.mapping(raw)
    out = {"schema_version": "agent-success.v1", "content_included": False, "source": "dispatch_v2",
           **panel_values.scalars(row, numbers=("tasks",), flags=("available", "complete")),
           "coverage": summary(row.get("coverage")),
           "window": {**panel_values.scalars(panel_values.mapping(row.get("window")), times=("since", "until")),
                      "cohort": "started_at", "bounds": "[since,until)"}}
    for dimension in ("by_agent", "by_model"):
        groups = panel_values.mapping(row.get(dimension))
        out[dimension] = {
            key: summary(value) for key, value in groups.items()
            if key == "unknown" or (key in panel_values.AGENTS if dimension == "by_agent" else panel_values.model(key) == key)
        }
    scores = panel_values.mapping(row.get("review_scores"))
    out["review_scores"] = {dimension: {key: summary(value) for key, value in panel_values.mapping(scores.get(dimension)).items()
                                       if key == "unknown" or panel_values.model(key) == key}
                            for dimension in ("by_reviewer_model", "by_author_model")}
    return out


_FAILURE_METRICS = ("dead_letters", "failed_deliveries", "failed_jobs")
_FAILURE_LIFETIME_FIELDS = (*_FAILURE_METRICS, "dead_letters_excluded_cleanup")
_PUBLIC_RECIPIENTS = panel_values.AGENTS | {"claude-cto", "kimi", "authority-job"}
_DEAD_LETTER_CAUSES_SET = frozenset(DEAD_LETTER_CAUSES)
_DEAD_LETTER_DETAIL_CAUSES_SET = _DEAD_LETTER_CAUSES_SET | {CLEANUP_EXPIRY_REASON}
_SUBJECT_KINDS = frozenset({"delivery", "job"})
_JOB_KINDS = frozenset({"request", "discussion", "formal_review"})
_DEAD_LETTER_DETAIL_ROUTE = "/api/comms/v1/dead-letters"


def _public_recipient_context() -> tuple[frozenset[str], dict[str, str], str, str]:
    """Resolve public recipient buckets and canonical seat keys from the shared seat roster."""
    seats, driver_roster, external_roster = load_fleet_seat_roster()
    allowed = set(_PUBLIC_RECIPIENTS)
    for seat in seats:
        allowed.update(seat.recipients)
    return frozenset(allowed), recipient_seat_map(seats), driver_roster, external_roster


def _valid_authority_id(value: object, pattern) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _parse_until_param(until: str | None) -> datetime | None:
    if until is None:
        return None
    if len(until) > 40:
        raise HTTPException(status_code=422, detail="invalid_until")
    try:
        parsed = parse_timestamp(until)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_until") from exc
    return normalize_observation_time(parsed)


def _public_failure_windows(
    raw: object,
    *,
    public_recipients: frozenset[str],
    seat_ids: dict[str, str],
    roster_available: bool,
) -> dict:
    out: dict[str, dict] = {}
    for label in ("24h", "7d"):
        window = panel_values.mapping(panel_values.mapping(raw).get(label))
        out[label] = {}
        for metric in _FAILURE_METRICS:
            if metric not in window:
                continue
            row = panel_values.mapping(window[metric])
            grouped: dict[str, int | float] = {}
            grouped_by_seat: dict[str, int | float] = {}
            for recipient, count in panel_values.mapping(row.get("by_recipient")).items():
                count = panel_values.number(count)
                if count is None or count < 0:
                    continue
                bucket = recipient if recipient in public_recipients else "other"
                grouped[bucket] = grouped.get(bucket, 0) + count
                seat_bucket = seat_ids.get(recipient, "other")
                grouped_by_seat[seat_bucket] = grouped_by_seat.get(seat_bucket, 0) + count
            entry: dict[str, object] = {
                "total": panel_values.number(row.get("total")),
                "by_recipient": grouped,
                "by_seat": grouped_by_seat,
            }
            if metric == "dead_letters":
                if "by_cause" in row:
                    causes: dict[str, int | float] = dict.fromkeys(DEAD_LETTER_CAUSES, 0)
                    for cause, count in panel_values.mapping(row.get("by_cause")).items():
                        count = panel_values.number(count)
                        if count is None or count < 0:
                            continue
                        cause_bucket = panel_values.choice(cause, _DEAD_LETTER_CAUSES_SET, "other")
                        causes[cause_bucket] = min(1e15, causes.get(cause_bucket, 0) + count)
                    entry["by_cause"] = causes
                if "excluded_cleanup" in row:
                    excluded = panel_values.mapping(row.get("excluded_cleanup"))
                    raw_reasons = panel_values.mapping(excluded.get("by_reason"))
                    by_reason: dict[str, int | float | None] = {}
                    for reason in EXPECTED_CLEANUP_REASONS:
                        if reason not in raw_reasons:
                            by_reason[reason] = 0
                            continue
                        reason_count = panel_values.number(raw_reasons.get(reason))
                        by_reason[reason] = (
                            reason_count if reason_count is not None and reason_count >= 0 else None
                        )
                    excluded_total = panel_values.number(excluded.get("total"))
                    entry["excluded_cleanup"] = {
                        "total": (
                            excluded_total
                            if excluded_total is not None and excluded_total >= 0
                            else None
                        ),
                        "by_reason": by_reason,
                    }
                if "recent" in row and isinstance(row.get("recent"), list):
                    recent_out: list[dict[str, object]] = []
                    unrecognized_ids = 0
                    for item in row["recent"][:RECENT_DEAD_LETTERS_LIMIT]:
                        if not isinstance(item, dict):
                            continue
                        raw_recipient = item.get("recipient")
                        dl_id = _valid_authority_id(
                            item.get("dead_letter_id"), AUTHORITY_DEAD_LETTER_ID_RE
                        )
                        if dl_id is None:
                            unrecognized_ids += 1
                        recent_out.append({
                            "dead_letter_id": dl_id,
                            "dead_lettered_at": panel_values.timestamp(item.get("dead_lettered_at")),
                            "cause": panel_values.choice(
                                item.get("cause"), _DEAD_LETTER_CAUSES_SET, "other"
                            ),
                            "recipient": (
                                raw_recipient
                                if isinstance(raw_recipient, str) and raw_recipient in public_recipients
                                else "other"
                            ),
                            "seat": (
                                seat_ids.get(raw_recipient, "other")
                                if isinstance(raw_recipient, str)
                                else "other"
                            ),
                            "state": panel_values.choice(item.get("state"), _METRIC_STATES, "unknown"),
                            "subject_kind": panel_values.choice(
                                item.get("subject_kind"), _SUBJECT_KINDS, "unknown"
                            ),
                        })
                    entry["recent"] = recent_out
                    raw_coverage = panel_values.mapping(row.get("recent_coverage"))
                    raw_undated = panel_values.number(raw_coverage.get("undated_excluded"))
                    undated_excluded = (
                        int(raw_undated) if raw_undated is not None and raw_undated >= 0 else 0
                    )
                    version_token = _valid_authority_id(
                        raw_coverage.get("event_set_version"), EVENT_SET_VERSION_RE
                    )
                    total_num = entry["total"]
                    total_int = (
                        int(total_num)
                        if isinstance(total_num, (int, float)) and total_num >= 0
                        else None
                    )
                    omitted = (
                        max(0, total_int - len(recent_out)) if total_int is not None else None
                    )
                    if omitted is not None and omitted > 0:
                        coverage_reason = "truncated_recent_sample"
                    elif undated_excluded > 0:
                        coverage_reason = "undated_dead_letters_excluded"
                    elif unrecognized_ids > 0:
                        coverage_reason = "unrecognized_event_id"
                    elif not roster_available:
                        coverage_reason = "roster_unavailable"
                    else:
                        coverage_reason = "complete"
                    entry["recent_coverage"] = {
                        "returned": len(recent_out),
                        "total": total_int,
                        "omitted": omitted,
                        "truncated": bool(omitted is not None and omitted > 0),
                        "undated_excluded": undated_excluded,
                        "unrecognized_event_ids": unrecognized_ids,
                        "event_set_version": version_token,
                        "detail_route": _DEAD_LETTER_DETAIL_ROUTE,
                        "reason": coverage_reason,
                        "owner": "none" if coverage_reason == "complete" else "fleet-comms",
                    }
            out[label][metric] = entry
    return out


def _public_comms_metrics(raw: object) -> dict:
    row = panel_values.mapping(raw)
    public_recipients, seat_ids, driver_roster, external_roster = _public_recipient_context()
    roster_available = driver_roster == external_roster == "available"
    out = {"response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION, "content_included": False,
           **panel_values.scalars(row, numbers=("dead_letters",), flags=("db_missing",), times=("observed_at",)),
           "driver_roster": driver_roster, "external_roster": external_roster}
    if "failure_windows" in row:
        out["failure_windows"] = _public_failure_windows(
            row["failure_windows"],
            public_recipients=public_recipients,
            seat_ids=seat_ids,
            roster_available=roster_available,
        )
    if "failure_lifetime" in row:
        out["failure_lifetime"] = panel_values.scalars(
            panel_values.mapping(row["failure_lifetime"]), numbers=_FAILURE_LIFETIME_FIELDS
        )
    if "source" in row:
        out["source"] = panel_values.choice(row["source"], {"authority"}, "unknown")
    if row.get("db_error"):
        out["db_error"] = "collector_unavailable"
        out["reason_code"] = "collector_unavailable"
    store = panel_values.mapping(row.get("store"))
    out["store"] = {"kind": panel_values.choice(store.get("kind"), {"comms-plane"}, "unknown"),
                    "reachable": store.get("reachable") is True}
    for key in ("deliveries", "jobs", "requests"):
        if key in row:
            out[key] = _metric_counts(row[key], _METRIC_STATES)
    if "retired_endpoint_pending" in row:
        out["retired_endpoint_pending"] = panel_values.scalars(
            panel_values.mapping(row["retired_endpoint_pending"]), numbers=("gemini",))
    if "latency_seconds" in row:
        latency = panel_values.mapping(row["latency_seconds"])
        out["latency_seconds"] = {
            key: panel_values.scalars(panel_values.mapping(latency[key]), numbers=("n", "avg", "min", "max"))
            for key in ("delivery_dispatch_to_done", "delivery_created_to_done") if key in latency}
    if "agent_success" in row:
        out["agent_success"] = _public_agent_success(row["agent_success"])
    if row.get("db_error"):
        metrics_coverage_reason = "collector_unavailable"
    elif row.get("db_missing"):
        metrics_coverage_reason = panel_values.choice(
            row.get("availability"), {"plane_root_unavailable", "db_missing"}, "db_missing"
        )
    elif "failure_windows" not in out:
        metrics_coverage_reason = "metrics_unavailable"
    elif not all(
        "dead_letters" in panel_values.mapping(out["failure_windows"].get(lbl))
        for lbl in ("24h", "7d")
    ):
        metrics_coverage_reason = "table_missing"
    elif not roster_available:
        metrics_coverage_reason = "roster_unavailable"
    else:
        metrics_coverage_reason = "complete"
        for lbl in ("7d", "24h"):
            win_reason = panel_values.mapping(
                panel_values.mapping(out["failure_windows"].get(lbl)).get("dead_letters")
            ).get("recent_coverage", {}).get("reason")
            if isinstance(win_reason, str) and win_reason != "complete":
                metrics_coverage_reason = win_reason
                break
    out["coverage"] = {
        "complete": metrics_coverage_reason == "complete",
        "reason": metrics_coverage_reason,
        "owner": "none" if metrics_coverage_reason == "complete" else "fleet-comms",
        "detail_route": _DEAD_LETTER_DETAIL_ROUTE,
    }
    return out


def _public_dead_letter_item(
    raw: dict,
    *,
    public_recipients: frozenset[str],
    seat_ids: dict[str, str],
    tasks_dir: Path | None = None,
    stream_names: dict[int, str] | None = None,
    task_cache: dict[str, bool] | None = None,
) -> dict[str, object]:
    raw_recipient = raw.get("recipient")
    safe_recipient = fleet_router.resolve_safe_comms_actor(
        raw_recipient,
        seat_ids=seat_ids,
        tasks_dir=tasks_dir,
        stream_names=stream_names or {},
        task_cache=task_cache if task_cache is not None else {},
        public_recipients=public_recipients,
    )
    return {
        "dead_letter_id": _valid_authority_id(raw.get("dead_letter_id"), AUTHORITY_DEAD_LETTER_ID_RE),
        "dead_lettered_at": panel_values.timestamp(raw.get("dead_lettered_at")),
        "cause": panel_values.choice(raw.get("cause"), _DEAD_LETTER_DETAIL_CAUSES_SET, "other"),
        "is_cleanup": raw.get("is_cleanup") is True,
        "recipient": safe_recipient,
        "seat": seat_ids.get(raw_recipient, "other") if isinstance(raw_recipient, str) else "other",
        "state": panel_values.choice(raw.get("state"), _METRIC_STATES, "unknown"),
        "subject_kind": panel_values.choice(raw.get("subject_kind"), _SUBJECT_KINDS, "unknown"),
        "delivery_id": _valid_authority_id(raw.get("delivery_id"), AUTHORITY_DELIVERY_ID_RE),
        "message_id": _valid_authority_id(raw.get("message_id"), AUTHORITY_MESSAGE_ID_RE),
        "job_id": _valid_authority_id(raw.get("job_id"), AUTHORITY_JOB_ID_RE),
        "job_kind": panel_values.choice(raw.get("job_kind"), _JOB_KINDS),
    }


COMMS_METRICS_TTL_S = 30.0
# Per-request live dead-letter reads report age 0.0; 60 s spans two 30 s page
# cycles so a healthy page never flashes red STALE while a stopped source turns stale in 1 min.
COMMS_DEAD_LETTERS_STALE_AFTER_S = 60.0


def _collect_panel_metrics(ctx: MonitorContext, include_agent_success: bool) -> tuple[str, dict]:
    observed_at = datetime.now(UTC).isoformat()
    extra = {}
    if include_agent_success:
        extra["agent_success"] = collect_agent_success(tasks_dir=ctx.roots.batch_state_dir / "tasks")
    payload = _authority_metrics_payload(collect_efficiency_metrics_authority, ctx)
    payload.update(extra)
    return observed_at, _public_comms_metrics(payload)


def _metrics_cache_key(ctx: MonitorContext, include_agent_success: bool = False) -> str:
    return ctx_scoped_ttl_key(ctx, "comms-metrics", ctx.roots.state_root,
                              ctx.roots.batch_state_dir, os.environ.get("FLEET_COMMS_ROOT", ""),
                              include_agent_success)


def warm_panel_metrics(ctx: MonitorContext) -> None:
    """Refresh off-loop, sharing the dashboard's cache and single flight."""
    key = _metrics_cache_key(ctx)
    schedule_cache_refresh(
        key, COMMS_METRICS_TTL_S, lambda: _collect_panel_metrics(ctx, False),
        should_refresh=lambda: cache_get(key, COMMS_METRICS_TTL_S) is None,
    )


def cached_panel_metrics(ctx: MonitorContext) -> tuple[dict, float] | None:
    """Read the shared snapshot without collecting or waiting on its writer."""
    stored = cache_get_stored(_metrics_cache_key(ctx))
    if stored is None:
        return None
    (observed_at, payload), age = cast(tuple[tuple[str, dict], float], stored)
    # A slow aggregation must not make an old observation look newly sampled.
    return payload, max(age, panel_values.observation_age_s(observed_at) or 0.0)


async def refresh_panel_metrics_periodically(ctx: MonitorContext) -> None:
    """Keep exporter data warm even when nobody visits the dashboard."""
    while True:
        warm_panel_metrics(ctx)
        await asyncio.sleep(COMMS_METRICS_TTL_S)


@router.get("/v1/metrics")
async def comms_v1_metrics(ctx: MonitorContext = Depends(get_ctx), include_agent_success: bool = False) -> JSONResponse:
    """Local durable metrics, cached for 30 s; warm reads never wait for a scan."""
    key = _metrics_cache_key(ctx, include_agent_success)

    def compute() -> tuple[str, dict]:
        return _collect_panel_metrics(ctx, include_agent_success)

    stored = cache_get_stored(key)
    if stored is None:
        observed_at, payload = await cache_get_or_compute_async(key, COMMS_METRICS_TTL_S, compute)
    else:
        value, age = stored
        observed_at, payload = cast(tuple[str, dict], value)
        if age >= COMMS_METRICS_TTL_S:
            schedule_cache_refresh(key, COMMS_METRICS_TTL_S, compute)
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        # Same request-driven cadence as PRs: two page cycles plus collection
        # margin belong in the display bound, without increasing scan frequency.
        panel_values.observation_age_s(observed_at), COMMS_METRICS_TTL_S + 90.0,
        unavailable=bool(payload.get("db_missing") or payload.get("db_error")),
    ))


@router.get("/v1/dead-letters")
def comms_v1_dead_letters(
    seat: str | None = Query(default=None),
    since: str = Query(default="7d"),
    until: str | None = Query(default=None),
    event_set_version: str | None = Query(default=None),
    subject_kind: str | None = Query(default=None),
    cause: str | None = Query(default=None),
    include_cleanup: bool = Query(default=False),
    limit: int = Query(default=RECENT_DEAD_LETTERS_LIMIT, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2_147_483_647),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Paginated body-free dead-letter events (delivery + job) reconciled to /api/comms/v1/metrics."""
    if since != "all" and since not in OBSERVATION_WINDOWS:
        raise HTTPException(status_code=422, detail="unknown_since")
    parsed_until = _parse_until_param(until)
    if event_set_version is not None and not EVENT_SET_VERSION_RE.fullmatch(event_set_version):
        raise HTTPException(status_code=422, detail="invalid_event_set_version")
    if subject_kind is not None and subject_kind not in _SUBJECT_KINDS:
        raise HTTPException(status_code=422, detail="unknown_subject_kind")
    if cause is not None and cause not in _DEAD_LETTER_DETAIL_CAUSES_SET:
        raise HTTPException(status_code=422, detail="unknown_cause")

    seats, driver_roster, external_roster = load_fleet_seat_roster()
    roster_available = driver_roster == external_roster == "available"
    selected = next((item for item in seats if item.seat == seat), None) if roster_available else None

    public_recipients = frozenset(_PUBLIC_RECIPIENTS | {r for item in seats for r in item.recipients})
    seat_ids = recipient_seat_map(seats)
    batch = collector_task_batch(ctx.roots.batch_state_dir / "tasks")
    if batch is not None and parsed_until is None:
        parsed_until = batch.once("dead-letter-until", lambda: datetime.now(UTC))
    if since != "all":
        try:
            cutoff, observed_at = observation_window_bounds(since, now=parsed_until)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid_until") from exc
    else:
        cutoff = None
        observed_at = normalize_observation_time(parsed_until)
    window_meta = {
        "since": format_utc_z(cutoff) if cutoff is not None else None,
        "until": format_utc_z(observed_at),
        "bounds": "[since,until]" if cutoff is not None else "(all,until]",
    }
    filters = {
        "seat": selected.seat if selected is not None else (seat if roster_available else None),
        "since": since,
        "until": format_utc_z(observed_at),
        "event_set_version": event_set_version,
        "subject_kind": subject_kind,
        "cause": cause,
        "include_cleanup": include_cleanup,
    }
    empty_cleanup = {
        "total": 0,
        "by_reason": dict.fromkeys(EXPECTED_CLEANUP_REASONS, 0),
    }

    def fail_closed(
        availability: str,
        *,
        reachable: bool,
        db_missing: bool = False,
        db_error: str | None = None,
    ) -> JSONResponse:
        body: dict[str, object] = {
            "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
            "content_included": False,
            "read_only": True,
            "source": "authority",
            "store": comms_plane_store(reachable=reachable),
            "availability": availability,
            "driver_roster": driver_roster,
            "external_roster": external_roster,
            "observed_at": format_utc_z(observed_at),
            "window": window_meta,
            "event_set_version": None,
            "dead_letters": [],
            "total": None,
            "limit": limit,
            "offset": offset,
            "next_offset": None,
            "excluded_cleanup": empty_cleanup,
            "coverage": {
                "complete": False,
                "reason": availability,
                "owner": "fleet-comms",
                "undated_excluded": 0,
                "unrecognized_event_ids": 0,
            },
            "filters": filters,
        }
        if db_missing:
            body["db_missing"] = True
        if db_error is not None:
            body["db_error"] = db_error
            body["reason_code"] = db_error
        return JSONResponse(
            content=body,
            headers=panel_values.snapshot_headers(None, COMMS_DEAD_LETTERS_STALE_AFTER_S, unavailable=True),
        )

    if not roster_available:
        return fail_closed("roster_unavailable", reachable=False)
    if seat is not None and seat != "other" and selected is None:
        raise HTTPException(status_code=422, detail="unknown_seat")

    is_pg = resolve_authority(StoreId.FLEET_COMMS) is Authority.PG
    try:
        db_path = _authority_plane_db(ctx)
    except Exception:
        if not is_pg:
            return fail_closed("plane_root_unavailable", reachable=False, db_missing=True)
        db_path = Path("comms.sqlite3")

    if not is_pg and not db_path.is_file():
        return fail_closed("db_missing", reachable=False, db_missing=True)

    recipients_filter = selected.recipients if selected is not None else None
    exclude_recipients = tuple(seat_ids) if seat == "other" else None
    try:
        raw = collect_dead_letter_events_authority(
            db_path,
            since=since,
            now=observed_at,
            include_cleanup=include_cleanup,
            subject_kind=subject_kind,
            cause=cause,
            recipients=recipients_filter,
            exclude_recipients=exclude_recipients,
            expected_event_set_version=event_set_version,
            batch=batch,
            limit=limit,
            offset=offset,
        )
    except (OSError, sqlite3.Error, ValueError, ControlPlaneError) as exc:
        logger.warning("comms dead-letter detail unavailable: %s", type(exc).__name__)
        return fail_closed(
            "collector_unavailable",
            reachable=False,
            db_error="collector_unavailable",
        )

    availability = str(raw.get("availability") or "collector_unavailable")
    if availability != "available":
        return fail_closed(
            availability,
            reachable=is_pg or db_path.is_file(),
            db_missing=(availability == "db_missing"),
        )

    raw_cov = panel_values.mapping(raw.get("coverage"))
    undated_excluded = int(raw_cov.get("undated_excluded") or 0)
    current_version = _valid_authority_id(raw.get("event_set_version"), EVENT_SET_VERSION_RE)
    if raw_cov.get("reason") == "event_set_changed":
        drift_payload: dict[str, object] = {
            "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
            "content_included": False,
            "read_only": True,
            "source": "authority",
            "store": comms_plane_store(reachable=True),
            "availability": "available",
            "driver_roster": driver_roster,
            "external_roster": external_roster,
            "observed_at": raw["observed_at"],
            "window": raw["window"],
            "event_set_version": current_version,
            "expected_event_set_version": event_set_version,
            "dead_letters": [],
            "total": None,
            "limit": limit,
            "offset": offset,
            "next_offset": None,
            "excluded_cleanup": raw["excluded_cleanup"],
            "coverage": {
                "complete": False,
                "reason": "event_set_changed",
                "owner": "fleet-comms",
                "undated_excluded": undated_excluded,
                "unrecognized_event_ids": 0,
            },
            "filters": filters,
        }
        return JSONResponse(
            content=drift_payload,
            headers=panel_values.snapshot_headers(0.0, COMMS_DEAD_LETTERS_STALE_AFTER_S, unavailable=False),
        )

    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    stream_names = fleet_router._epic_stream_names(ctx.roots.state_root)
    task_cache: dict[str, bool] = {}
    items = [
        _public_dead_letter_item(
            item,
            public_recipients=public_recipients,
            seat_ids=seat_ids,
            tasks_dir=tasks_dir,
            stream_names=stream_names,
            task_cache=task_cache,
        )
        for item in raw.get("rows", [])
        if isinstance(item, dict)
    ]
    unrecognized_ids = sum(1 for item in items if item["dead_letter_id"] is None)
    if offset > 0 and event_set_version is None:
        cov_reason = "unpinned_pagination_offset"
    elif undated_excluded > 0:
        cov_reason = "undated_dead_letters_excluded"
    elif unrecognized_ids > 0:
        cov_reason = "unrecognized_event_id"
    else:
        cov_reason = "complete"
    total = int(raw["total"])
    next_offset = offset + len(items) if offset + len(items) < total else None
    payload: dict[str, object] = {
        "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
        "content_included": False,
        "read_only": True,
        "source": "authority",
        "store": comms_plane_store(reachable=True),
        "availability": "available",
        "driver_roster": driver_roster,
        "external_roster": external_roster,
        "observed_at": raw["observed_at"],
        "window": raw["window"],
        "event_set_version": current_version,
        "dead_letters": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_offset": next_offset,
        "excluded_cleanup": raw["excluded_cleanup"],
        "coverage": {
            "complete": cov_reason == "complete",
            "reason": cov_reason,
            "owner": "none" if cov_reason == "complete" else "fleet-comms",
            "undated_excluded": undated_excluded,
            "unrecognized_event_ids": unrecognized_ids,
        },
        "filters": filters,
    }
    return JSONResponse(
        content=payload,
        headers=panel_values.snapshot_headers(0.0, COMMS_DEAD_LETTERS_STALE_AFTER_S, unavailable=False),
    )
