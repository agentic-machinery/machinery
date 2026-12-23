"""Remote TTL-fenced epic lifecycle API (design #7178, M2 of #7177)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

import yaml
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from lu_machinery.api.monitor_context import MonitorContext, get_ctx, resolve_context
from lu_machinery.api.observer_presence import _direct_loopback_peer
from lu_machinery.api.occupancy_sanitize import opaque_host_id, safe_field
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.api.state_helpers import cache_get_or_compute_async, cache_retain, ctx_scoped_ttl_key
from lu_machinery.orchestration import issue_stream_audit as audit
from lu_machinery.orchestration.fleet_repos import ascii_repo_slug
from lu_machinery.session_streams.inventory import resolve_streams_yaml, streams_yaml_sha256
from lu_machinery.session_streams.model import (
    EntryRef,
    EntryType,
    HolderKind,
    Lease,
    LeaseHolder,
    SessionState,
    StreamDigest,
    entry_as_dict,
    isoformat_z,
    parse_timestamp,
    utc_now,
    validate_stream_id,
)
from lu_machinery.session_streams.receipts import register_manifest_inventory
from lu_machinery.session_streams.store import (
    TURN_CONFLICT_PREFIX,
    ContentRejectedError,
    LeaseConflictError,
    LifecycleError,
    NotFoundError,
    SessionStreamStore,
    TurnLeaseUnclearedError,
    validate_entry_body,
)
from lu_machinery.session_supervisor.remote import lease_digest

router = APIRouter()
logger = logging.getLogger(__name__)

SCHEMA = "remote-epic-lifecycle.v1"
FORCE_RELEASE_REFUSAL = (
    "force release is operator-only: run `session_supervisor release --force` on the Monitor host"
)
_EPIC_LIST_TTL_S = 5.0
_EPIC_HEALTH_TTL_S = 60.0
GRAPH_SCHEMA = "epics-graph.v1"
DEFAULT_TTL_SECONDS = 15 * 60
MAX_DIGEST_LIMIT = 100
TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REGISTRY_TEXT_MAX = 160
_REGISTRY_IPV4_RE = re.compile(r"(?<![A-Za-z0-9])(?:\d{1,3}\.){3}\d{1,3}(?![A-Za-z0-9])")
_REGISTRY_IPV6_RE = re.compile(r"(?i)(?<![A-Za-z0-9])(?:[0-9a-f]{0,4}:){2,}[0-9a-f:]{0,4}(?![A-Za-z0-9])")
_REGISTRY_HOSTNAME_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}(?![A-Za-z0-9_-])"
)
_REGISTRY_ABSOLUTE_PATH_RE = re.compile(r"(?<![A-Za-z0-9])(?:/|~[/\\]|[A-Za-z]:[\\/])")
_REGISTRY_SSH_ALIAS_RE = re.compile(
    r"(?i)(?:\b(?:ssh|scp|rsync)\s+[^\s]+|\b(?:git|[A-Za-z0-9._-]+)@[^\s:/]+:|"
    r"(?<![A-Za-z0-9])(atlas-runner|hramatka|vps)(?![A-Za-z0-9]))"
)
_REGISTRY_PRIVATE_TOKEN_RE = re.compile(
    r"(?ix)(?:\b(?:token|secret|password|passwd|api[_-]?key|bearer)\s*[:=]\s*\S+|"
    r"\b(?:sk|gh[pous]|xox[baprs]-)[A-Za-z0-9_-]{8,}|"
    r"-----BEGIN [^-]{0,40}PRIVATE KEY-----|"
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
)

_REGISTRY_HEALTH_LOCK = Lock()
_REGISTRY_SNAPSHOT_SHA256: str | None = None
_REGISTRY_HEALTH: dict[str, Any] = {
    "status": "unavailable",
    "records": 0,
    "registered": 0,
    "skipped": 0,
    "source_sha256": None,
    "seeded_at": None,
}


def _store(ctx: MonitorContext | None = None) -> SessionStreamStore:
    """Return the API-host epic store; the path never crosses the HTTP boundary."""
    store = resolve_context(ctx).stores.epics_store
    if store is None:
        raise FileNotFoundError("epic store is unavailable")
    return store


def _response_registry_text(value: Any) -> str | None:
    """Bound registry labels before they cross the API boundary."""
    if value is None:
        return None
    if not isinstance(value, str):
        return "[redacted]"
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) > REGISTRY_TEXT_MAX:
        return "[redacted]"
    if any(
        pattern.search(text)
        for pattern in (
            _REGISTRY_IPV4_RE,
            _REGISTRY_IPV6_RE,
            _REGISTRY_HOSTNAME_RE,
            _REGISTRY_ABSOLUTE_PATH_RE,
            _REGISTRY_SSH_ALIAS_RE,
            _REGISTRY_PRIVATE_TOKEN_RE,
        )
    ):
        return "[redacted]"
    return text


def registry_health_snapshot() -> dict[str, Any]:
    """Return the last startup seed outcome without exposing failure details."""
    with _REGISTRY_HEALTH_LOCK:
        return dict(_REGISTRY_HEALTH)


def _set_registry_health(
    *,
    status: str,
    records: int,
    registered: int,
    skipped: int,
    source_sha256: str | None,
    seeded_at: str | None,
    snapshot_sha256: str | None = None,
) -> dict[str, Any]:
    global _REGISTRY_SNAPSHOT_SHA256
    if status not in {"ok", "unavailable", "invalid"}:
        raise ValueError("invalid registry status")
    with _REGISTRY_HEALTH_LOCK:
        if snapshot_sha256 is not None:
            _REGISTRY_SNAPSHOT_SHA256 = snapshot_sha256
        _REGISTRY_HEALTH.update(
            {
                "status": status,
                "records": records,
                "registered": registered,
                "skipped": skipped,
                "source_sha256": source_sha256,
                "seeded_at": seeded_at,
            }
        )
        return dict(_REGISTRY_HEALTH)


def seed_manifest_inventory(
    registry_root: Path,
    *,
    store: SessionStreamStore | None = None,
    handoff_root: Path | None = None,
    now: datetime | None = None,
    ctx: MonitorContext | None = None,
) -> dict[str, Any]:
    """Fail-open startup seed from the release registry into the live store."""
    if store is None or handoff_root is None:
        resolved = resolve_context(ctx)
        store = store or _store(resolved)
        handoff_root = handoff_root or resolved.roots.live_repo_root
    registry_path: Path | None = None
    source_sha256: str | None = None
    try:
        registry_path = resolve_streams_yaml(registry_root)
        source_sha256 = streams_yaml_sha256(registry_root, streams_yaml=registry_path)
    except (FileNotFoundError, OSError):
        logger.warning("Epic registry startup seed unavailable; existing rows remain served")
        return _set_registry_health(
            status="unavailable",
            records=0,
            registered=0,
            skipped=0,
            source_sha256=None,
            seeded_at=None,
        )
    except Exception:
        logger.warning("Epic registry startup seed invalid; existing rows remain served")
        return _set_registry_health(
            status="invalid",
            records=0,
            registered=0,
            skipped=1,
            source_sha256=source_sha256,
            seeded_at=None,
        )

    try:
        result = register_manifest_inventory(
            store,
            registry_root,
            streams_yaml=registry_path,
            handoff_root=handoff_root,
            read_handoff_files=False,
            now=now,
        )
    except (FileNotFoundError, PermissionError, OSError):
        logger.warning("Epic registry startup seed unavailable; existing rows remain served")
        return _set_registry_health(
            status="unavailable",
            records=0,
            registered=0,
            skipped=0,
            source_sha256=source_sha256,
            seeded_at=None,
        )
    except (TypeError, ValueError):
        logger.warning("Epic registry startup seed invalid; existing rows remain served")
        return _set_registry_health(
            status="invalid",
            records=0,
            registered=0,
            skipped=1,
            source_sha256=source_sha256,
            seeded_at=None,
        )
    except Exception:
        logger.warning("Epic registry startup seed unavailable; existing rows remain served")
        return _set_registry_health(
            status="unavailable",
            records=0,
            registered=0,
            skipped=0,
            source_sha256=source_sha256,
            seeded_at=None,
        )

    status = "invalid" if result.skipped else "ok"
    seeded_at = isoformat_z(now or utc_now())
    logger.info(
        "Epic registry startup seed status=%s records=%d registered=%d skipped=%d",
        status,
        result.records,
        len(result.registered_stream_ids),
        result.skipped,
    )
    return _set_registry_health(
        status=status,
        records=result.records,
        registered=len(result.registered_stream_ids),
        skipped=result.skipped,
        source_sha256=result.source_sha256,
        seeded_at=seeded_at,
        snapshot_sha256=result.source_sha256,
    )


def _registry_snapshot_marker() -> str | None:
    with _REGISTRY_HEALTH_LOCK:
        return _REGISTRY_SNAPSHOT_SHA256


def _registry_snapshot_for_response(store: SessionStreamStore) -> str | None:
    marker = _registry_snapshot_marker()
    if marker is not None:
        return marker
    try:
        return store.latest_inventory_source_sha()
    except Exception:
        return None


def _registry_fields(store: SessionStreamStore, stream_id: str) -> dict[str, Any]:
    metadata = store.remote_registry_projection(
        stream_id,
        snapshot_sha256=_registry_snapshot_for_response(store),
    )
    return _registry_response_fields(metadata)


def _registry_response_fields(metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        "registered": bool(metadata["registered"]),
        "stream_name": _response_registry_text(metadata["stream_name"]),
        "title": _response_registry_text(metadata["title"]),
    }


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"schema": SCHEMA, "error": "request_refused", "detail": detail},
        headers={"Cache-Control": "no-store"},
    )


def _server_error() -> JSONResponse:
    return _error(503, "Monitor session-stream store unavailable")


def _token(value: Any, label: str) -> str:
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value) or safe_field(value, role="task_id") != value:
        raise ValueError(f"{label} is invalid")
    return value


def _host(value: Any) -> str:
    if not isinstance(value, str) or not opaque_host_id(value):
        raise ValueError("host_id is invalid")
    return value


def _integer(value: Any, label: str, *, minimum: int = 1, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} is invalid")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} is invalid")
    return value


def _digest_limit(value: Any) -> int:
    return _integer(value, "digest_limit", minimum=0, maximum=MAX_DIGEST_LIMIT)


def _epic_stream(value: Any) -> str:
    stream_id = validate_stream_id(value)
    if not stream_id.startswith("epic:"):
        raise ValueError("remote lifecycle requires an epic:<positive-number> stream")
    return stream_id


def _holder(payload: dict[str, Any], *, default_host: str | None = None) -> LeaseHolder:
    nested = payload.get("holder")
    source = nested if isinstance(nested, dict) else payload
    kind = HolderKind(source.get("holder_kind", HolderKind.PROCESS.value))
    task_id = source.get("task_id")
    if task_id is not None:
        task_id = _token(task_id, "task_id")
    process_id = source.get("process_id", 1)
    if process_id is not None:
        process_id = _integer(process_id, "process_id")
    host_id = source.get("host_id", default_host)
    if host_id is not None:
        host_id = _host(host_id)
    holder = LeaseHolder(
        agent=_token(source.get("agent"), "agent"),
        harness=_token(source.get("harness"), "harness"),
        instance_id=_token(source.get("instance_id"), "instance_id"),
        process_id=process_id,
        task_id=task_id,
        holder_kind=kind,
        host_id=host_id,
    )
    holder.validate()
    return holder


def _lease_from_payload(payload: dict[str, Any]) -> Lease:
    source = payload.get("lease") if isinstance(payload.get("lease"), dict) else payload
    if not isinstance(source, dict):
        raise ValueError("lease is invalid")
    holder = _holder(source)
    stream_value = source.get("stream_id")
    if not isinstance(stream_value, str):
        raise ValueError("stream_id is invalid")
    return Lease(
        stream_id=validate_stream_id(stream_value),
        session_id=_token(source.get("session_id"), "session_id"),
        lease_id=_token(source.get("lease_id"), "lease_id"),
        generation=_integer(source.get("generation"), "generation"),
        fencing_token=_integer(source.get("fencing_token"), "fencing_token"),
        holder=holder,
        # A client's identity envelope carries no timestamps. Replies publish the stored lease's.
        heartbeat_at=str(source.get("heartbeat_at", "unknown")),
        expires_at=str(source.get("expires_at", "unknown")),
        ttl_seconds=_integer(source.get("ttl_seconds", DEFAULT_TTL_SECONDS), "ttl_seconds", maximum=86_400),
        version=_integer(source.get("version", 1), "version"),
    )


def _lease_payload(
    lease: Lease, *, projection_state: str, session_state: str, now: datetime, reveal_envelope: bool = False
) -> dict[str, Any]:
    """A lease as Monitor publishes it.

    Status, listing and conflict answers never carry the holder's secret envelope fields (``session_id``,
    ``lease_id``, ``holder.instance_id``, ``holder.process_id``): any loopback process reads them, and with them
    it could renew, hand off or release the holder's lease. They carry ``lease_digest`` (remote.envelope_digest
    of the exact stored envelope) instead, so a holder still recognises its own lease. Only a holder operation's
    reply (``reveal_envelope``), whose caller supplied or chose that envelope, echoes it in full.
    """
    expired = projection_state == "active" and now >= parse_timestamp(lease.expires_at)
    holder: dict[str, Any] = {
        "agent": _response_token(lease.holder.agent),
        "harness": _response_token(lease.holder.harness),
        "task_id": _response_optional_token(lease.holder.task_id),
        "holder_kind": lease.holder.holder_kind.value,
        "host_id": _response_host(lease.holder.host_id),
    }
    payload: dict[str, Any] = {
        "stream_id": lease.stream_id,
        "lease_digest": lease_digest(lease),
        "generation": lease.generation,
        "fencing_token": lease.fencing_token,
        "state": "expired" if expired else projection_state,
        "session_state": session_state,
        "heartbeat_at": lease.heartbeat_at,
        "expires_at": lease.expires_at,
        "ttl_seconds": lease.ttl_seconds,
        "version": lease.version,
        "age_seconds": max(0, int((now - parse_timestamp(lease.heartbeat_at)).total_seconds())),
        "holder": holder,
    }
    if reveal_envelope:
        payload["session_id"] = _response_token(lease.session_id)
        payload["lease_id"] = _response_token(lease.lease_id)
        holder["instance_id"] = _response_token(lease.holder.instance_id)
        holder["process_id"] = lease.holder.process_id
    return payload


def _digest_payload(store: SessionStreamStore, stream_id: str, limit: int) -> dict[str, Any]:
    return _digest_response(store.load_remote_digest(stream_id, limit=limit))


def _digest_response(digest: StreamDigest) -> dict[str, Any]:
    return {
        "stream_id": digest.stream_id,
        "limit": digest.limit,
        "high_water_entry_id": digest.high_water_entry_id,
        "digest_sha256": digest.digest_sha256,
        "pinned": [_safe_entry(entry_as_dict(entry)) for entry in digest.pinned],
        "recent": [_safe_entry(entry_as_dict(entry)) for entry in digest.recent],
    }


def _safe_entry(payload: dict[str, Any]) -> dict[str, Any]:
    """Never echo legacy unsafe text or URI references through the remote API.

    The writer's ``session_id`` is part of its lease envelope, so no published entry carries it
    (machinery-infra#1659); the entry keeps its id, author agent and harness.
    """
    safe = {
        **payload,
        "stream": _response_stream(payload.get("stream")),
        "session_id": "[redacted]",
        "agent": _response_token(payload.get("agent")),
        "harness": _response_token(payload.get("harness")),
        "idempotency_key": _response_token(payload.get("idempotency_key")),
        "refs": [
            {
                "kind": _response_token(ref.get("kind")),
                "uri": None,
                "target_entry_id": ref.get("target_entry_id"),
            }
            for ref in payload.get("refs", ())
            if isinstance(ref, dict) and ref.get("uri") is None
        ],
    }
    try:
        validate_entry_body(str(safe.get("body", "")))
    except (ContentRejectedError, ValueError):
        safe["body"] = "[redacted]"
    return safe


def _response_token(value: Any) -> str:
    return value if isinstance(value, str) and safe_field(value, role="task_id") == value else "[redacted]"


def _response_stream(value: Any) -> str:
    try:
        return _epic_stream(value)
    except (TypeError, ValueError):
        return "[redacted]"


def _response_optional_token(value: Any) -> str | None:
    return None if value is None else _response_token(value)


def _response_host(value: Any) -> str | None:
    return None if value is None else value if isinstance(value, str) and opaque_host_id(value) else "[redacted]"


def _stream_response(
    store: SessionStreamStore, stream_id: str, limit: int, *, reveal_for: Lease | None = None
) -> dict[str, Any]:
    """The stream's status; its lease envelope only when it is exactly ``reveal_for`` (the caller's own claim).

    The claim reply re-reads the projection after the claim commits, so a successor that claimed in between
    is published like any status read, never with its envelope.
    """
    # One read snapshot for every part of the status (#12627). Without the
    # seeded marker, the store resolves the newest receipt inside that snapshot.
    marker = _registry_snapshot_marker()
    status = store.load_remote_epic_status(
        stream_id,
        limit=limit,
        snapshot_sha256=marker,
        latest_snapshot_fallback=marker is None,
    )
    row = status["projection"].get("lease")
    now = utc_now()
    lease_payload = None
    session_state = None
    if row is not None:
        lease = store._lease_from_row(row)  # the router is a typed projection consumer
        session_state = SessionState.EXPIRED.value if row.get("session_expired_at") else str(row["session_state"])
        reveal = reveal_for is not None and lease_digest(lease) == lease_digest(reveal_for)
        lease_payload = _lease_payload(
            lease, projection_state=str(row["state"]), session_state=session_state, now=now, reveal_envelope=reveal
        )
    return {
        "schema": SCHEMA,
        "stream_id": stream_id,
        **_registry_response_fields(status["registry"]),
        "registry_status": registry_health_snapshot()["status"],
        "lease": lease_payload,
        "session_state": session_state,
        "digest": _digest_response(status["digest"]),
    }


def _check_mutation_peer(request: Request) -> JSONResponse | None:
    if not _direct_loopback_peer(request):
        return _error(403, "loopback mutation required")
    return None


def _claim_values(body: dict[str, Any]) -> tuple[str, str, str, LeaseHolder, int, int]:
    session_id = _token(body.get("session_id"), "session_id")
    lease_id = _token(body.get("lease_id"), "lease_id")
    lineage_id = _token(body.get("lineage_id"), "lineage_id")
    holder = _holder(body)
    ttl = _integer(body.get("ttl_seconds", DEFAULT_TTL_SECONDS), "ttl_seconds", maximum=86_400)
    limit = _digest_limit(body.get("digest_limit", 20))
    return session_id, lease_id, lineage_id, holder, ttl, limit


@router.get("/v1/health")
async def remote_health(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    try:
        # Read-only: the startup seed initializes the schema, and a health read
        # never creates or migrates the store. Cache the full integrity/FK audit
        # by exact DB+WAL generation so unchanged reads skip PRAGMA integrity_check.
        prefix, cache_key = await run_in_threadpool(_db_generation_key, ctx, "epics-v1-health")
        cache_retain(f"{prefix}:", cache_key)
        audit_result = await cache_get_or_compute_async(
            cache_key,
            _EPIC_HEALTH_TTL_S,
            lambda: _store(ctx).audit(),
        )
    except Exception:
        return _server_error()
    return JSONResponse(
        content={
            "schema": SCHEMA,
            "ok": audit_result["integrity_check"] == "ok" and not audit_result["foreign_key_violations"],
            "store_reachable": True,
            "schema_versions": audit_result["schema_versions"],
            "registry": registry_health_snapshot(),
        },
        headers={"Cache-Control": "no-store"},
    )


def _build_remote_epic_list(ctx: MonitorContext) -> dict[str, Any]:
    """Assemble the list payload from one database snapshot."""
    store = _store(ctx)
    registry_status = registry_health_snapshot()["status"]
    bundle = store.load_remote_epic_listing(snapshot_sha256=_registry_snapshot_for_response(store))
    now = utc_now()
    rows = []
    for row in bundle["projections"]:
        stream_id = str(row["stream_id"])
        lease_payload = None
        session_state = None
        if row.get("lease_id") is not None:
            lease = store._lease_from_row(row)
            session_state = (
                SessionState.EXPIRED.value if row.get("session_expired_at") else str(row["session_state"])
            )
            lease_payload = _lease_payload(
                lease,
                projection_state=str(row["state"]),
                session_state=session_state,
                now=now,
            )
        by_type = bundle["latest_entries"].get(stream_id, {})
        meta = bundle["registry"].get(stream_id) or {
            "registered": False,
            "stream_name": None,
            "title": None,
        }
        rows.append(
            {
                "stream_id": stream_id,
                "registered": bool(meta["registered"]),
                "stream_name": _response_registry_text(meta["stream_name"]),
                "title": _response_registry_text(meta["title"]),
                "registry_status": registry_status,
                "lease": lease_payload,
                "session_state": session_state,
                "last_state": _safe_latest_entry(by_type.get(EntryType.STATE.value)),
                "last_decision": _safe_latest_entry(by_type.get(EntryType.DECISION.value)),
                "last_next_action": _safe_latest_entry(by_type.get(EntryType.NEXT_ACTION.value)),
            }
        )
    return {"schema": SCHEMA, "registry_status": registry_status, "streams": rows}


def _safe_latest_entry(entry: Any) -> dict[str, Any] | None:
    if entry is None:
        return None
    return _safe_entry(entry_as_dict(entry))


def _db_generation_key(ctx: MonitorContext, namespace: str) -> tuple[str, str]:
    """Use database and WAL metadata to invalidate cached store reads without reading rows."""
    path = _store(ctx).database.path
    prefix = ctx_scoped_ttl_key(ctx, namespace, str(path))
    parts = [prefix]
    wal_path = Path(str(path) + "-wal")
    for candidate in (path, wal_path):
        try:
            st = os.stat(candidate)
        except OSError:
            parts.append("0")
        else:
            # A 0-byte WAL has no frames; opening a read snapshot creates one without changing data.
            if candidate == wal_path and st.st_size == 0:
                parts.append("0")
            else:
                parts.append(f"{st.st_mtime_ns}:{st.st_size}")
    return prefix, ":".join(parts)


def _epic_list_cache_key(ctx: MonitorContext) -> tuple[str, str]:
    """Use database and WAL metadata to invalidate the listing without reading rows."""
    return _db_generation_key(ctx, "epics-v1")


@router.get("/v1")
async def remote_epic_list(request: Request) -> Response:
    ctx = get_ctx(request)
    try:
        # A warm read only needs filesystem metadata. Keep it off the event
        # loop and out of the default executor used by background collectors.
        prefix, cache_key = await run_in_threadpool(_epic_list_cache_key, ctx)
        cache_retain(f"{prefix}:", cache_key)
        body = await cache_get_or_compute_async(
            cache_key,
            _EPIC_LIST_TTL_S,
            lambda: JSONResponse(_build_remote_epic_list(ctx)).body,
        )
    except Exception:
        return _server_error()
    return Response(
        content=body,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def _load_issue_streams(ctx: MonitorContext | None = None) -> dict[str, Any]:
    try:
        path = resolve_streams_yaml(resolve_context(ctx).roots.live_repo_root)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("streams"), dict):
            return data["streams"]
    except Exception:
        logger.warning("Failed to load issue-stream registry", exc_info=True)
    return {}


_GRAPH_IDLE_REFRESH = {
    "schema_version": 1,
    "run_id": None,
    "phase": "idle",
    "requested_at": None,
    "started_at": None,
    "last_outcome": "none",
    "last_outcome_at": None,
    "failure_code": None,
    "cooldown_until": None,
}


def _graph_audit_inputs(*, fresh: bool) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    """Load audit cache and refresh state without raising into the graph 503 wrapper.

    Isolated OPSEC and merge-group checkouts have no host audit sidecar and
    deny ``Popen``. ``schedule_refresh`` only swallows ``OSError``, so a denied
    spawn leaked ``AssertionError`` as GET /api/epics/graph/v1 503 (#7413).
    Degrade to the documented no-cache / idle envelope instead.
    """
    report: dict[str, Any] | None = None
    stale: dict[str, Any] | None = None
    try:
        report = audit.read_cache(max_age_s=3600)
        if report is None:
            stale = audit.read_cache(max_age_s=7 * 24 * 3600)
    except Exception:
        report = None
        stale = None
    try:
        state = (
            audit.schedule_refresh(force=fresh)
            if fresh or report is None
            else audit.read_refresh_state()
        )
    except Exception:
        state = dict(_GRAPH_IDLE_REFRESH)
    if not isinstance(state, dict):
        state = dict(_GRAPH_IDLE_REFRESH)
    return report, stale, state


@router.get("/graph/v1")
async def remote_epics_graph(
    request: Request,
    fresh: bool = Query(False, description="Schedule a refresh instead of only serving the cache."),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Epics & Areas Relationship Map backing endpoint (#7295, M5 of #7177).

    ``?fresh=true`` starts the network audit, so only a caller the shared local
    guard accepts may ask for it; any other caller gets that guard's 403.
    """
    if fresh and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal

    def _load() -> dict[str, Any]:
        store = _store(ctx)
        report, stale, state = _graph_audit_inputs(fresh=fresh)

        streams_data = _load_issue_streams(ctx)
        audit_data = report if report is not None else (stale or {})
        # Membership is a trust decision even on a display graph (#8870): an
        # incomplete or unflagged (pre-P4, missing/non-True flag) audit must
        # not be read as if it certified ownership, so drop the membership
        # index instead of rendering under/over-reported epic counts.
        membership_complete = audit.membership_report_is_complete(audit_data)
        if membership_complete:
            effective_membership = audit_data.get("effective_membership") or {}
            open_issue_numbers = {int(n) for n in (audit_data.get("open_issue_numbers") or [])}
            open_issue_titles = {
                str(k): v for k, v in (audit_data.get("open_issue_titles") or {}).items()
            }
        else:
            effective_membership = {}
            open_issue_numbers = set()
            open_issue_titles = {}

        registry_status = registry_health_snapshot()["status"]
        projections = {str(row["stream_id"]): row for row in store.list_remote_projections()}
        now = utc_now()

        all_epic_numbers: set[int] = set()
        areas: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []

        for stream_id, spec in streams_data.items():
            if not isinstance(spec, dict):
                continue
            epics = [int(n) for n in (spec.get("epics") or [])]
            for e in epics:
                all_epic_numbers.add(e)
            area_title = _response_registry_text(spec.get("title")) or str(stream_id)
            areas.append(
                {
                    "id": f"area:{stream_id}",
                    "stream_id": stream_id,
                    "title": area_title,
                    "epic_count": len(epics),
                }
            )
            for epic_num in epics:
                edges.append(
                    {
                        "kind": "contains",
                        "from": f"area:{stream_id}",
                        "to": f"epic:{epic_num}",
                    }
                )

        open_by_epic: dict[int, list[int]] = {e: [] for e in all_epic_numbers}
        closed_by_epic: dict[int, list[int]] = {e: [] for e in all_epic_numbers}

        for issue_str, entry in effective_membership.items():
            if not isinstance(entry, dict):
                continue
            try:
                issue_num = int(issue_str)
            except (TypeError, ValueError):
                continue
            for e in entry.get("epics", []):
                try:
                    e_int = int(e)
                except (TypeError, ValueError):
                    continue
                if e_int not in open_by_epic:
                    continue
                if issue_num in open_issue_numbers:
                    open_by_epic[e_int].append(issue_num)
                else:
                    closed_by_epic[e_int].append(issue_num)

        epics_nodes: list[dict[str, Any]] = []
        issues_by_epic: dict[str, Any] = {}
        # Numbers and titles come from the audit, so links name the repository it read.
        repository = ascii_repo_slug(audit_data.get("repository"), strip=False)

        for stream_id, spec in streams_data.items():
            if not isinstance(spec, dict):
                continue
            epics = [int(n) for n in (spec.get("epics") or [])]
            for epic_num in epics:
                stream_key = f"epic:{epic_num}"
                row = projections.get(stream_key)
                lease_payload = None
                session_state = None
                if row is not None and row.get("lease_id") is not None:
                    lease = store._lease_from_row(row)
                    session_state = (
                        SessionState.EXPIRED.value if row.get("session_expired_at") else str(row["session_state"])
                    )
                    lease_payload = _lease_payload(
                        lease,
                        projection_state=str(row["state"]),
                        session_state=session_state,
                        now=now,
                    )
                digest = _digest_payload(store, stream_key, 3) if row is not None else {"pinned": [], "recent": []}
                latest = {entry["type"]: entry for entry in (*digest["pinned"], *digest["recent"])}
                reg_fields = (
                    _registry_fields(store, stream_key)
                    if row is not None
                    else {"registered": False, "stream_name": None, "title": None}
                )

                epic_title = reg_fields.get("title") or _response_registry_text(open_issue_titles.get(str(epic_num)))
                epic_reg_status = registry_status if reg_fields.get("registered") else "unregistered"

                # Membership-derived fields are unknown, not zero, when the cache is
                # incomplete (#8870 follow-up): a client reading `0` here cannot tell
                # "no open issues" from "we never verified this epic's membership".
                if membership_complete:
                    open_issues = sorted(open_by_epic.get(epic_num, []))
                    closed_issues = closed_by_epic.get(epic_num, [])
                    open_count: int | None = len(open_issues)
                    closed_count: int | None = len(closed_issues)
                else:
                    open_issues = []
                    open_count = None
                    closed_count = None

                epics_nodes.append(
                    {
                        "id": f"epic:{epic_num}",
                        "number": epic_num,
                        "area_id": stream_id,
                        "title": epic_title,
                        "registry_status": epic_reg_status,
                        "lease": lease_payload,
                        "session_state": session_state,
                        "last_state": latest.get(EntryType.STATE.value),
                        "last_decision": latest.get(EntryType.DECISION.value),
                        "last_next_action": latest.get(EntryType.NEXT_ACTION.value),
                        "open_issue_count": open_count,
                        "closed_issue_count": closed_count,
                    }
                )

                if membership_complete:
                    capped_items = open_issues[:50]
                    issues_by_epic[str(epic_num)] = {
                        "items": [
                            {
                                "number": n,
                                "title": " ".join(str(open_issue_titles.get(str(n)) or f"Issue #{n}").split()),
                                "state": "open",
                                "url": f"https://github.com/{repository}/issues/{n}" if repository else None,
                            }
                            for n in capped_items
                        ],
                        "total_open": open_count,
                        "truncated": open_count > 50,
                    }
                else:
                    issues_by_epic[str(epic_num)] = {
                        "items": None,
                        "total_open": None,
                        "truncated": None,
                    }

        payload: dict[str, Any] = {
            "schema": GRAPH_SCHEMA,
            "generated_at": isoformat_z(now),
            "nodes": {
                "areas": areas,
                "epics": epics_nodes,
            },
            "edges": edges,
            "issues_by_epic": issues_by_epic,
        }

        if report is None:
            if stale is not None:
                payload["stale"] = True
            else:
                payload["status"] = "no-cache"
                payload["ok"] = None

        if not membership_complete:
            payload["membership_complete"] = False
            payload["incomplete_nodes"] = sorted(audit.unread_membership_nodes(audit_data))

        refresh = audit.public_refresh_view(state)
        payload["refreshing"] = refresh["phase"] in {"scheduled", "running"}
        payload["refresh"] = refresh

        return payload

    try:
        payload = await asyncio.to_thread(_load)
        return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
    except Exception:
        return _server_error()


@router.get("/v1/{stream_id}")
def remote_epic_status(
    stream_id: str, limit: int = 20, ctx: MonitorContext = Depends(get_ctx)
) -> JSONResponse:
    try:
        stream_id = _epic_stream(stream_id)
        limit = _digest_limit(limit)
        return JSONResponse(
            content=_stream_response(_store(ctx), stream_id, limit), headers={"Cache-Control": "no-store"}
        )
    except NotFoundError:
        return _error(404, "epic stream not found")
    except (ValueError, ContentRejectedError):
        return _error(400, "invalid epic stream request")
    except Exception:
        return _server_error()


@router.post("/v1/{stream_id}/claim")
def remote_claim(
    stream_id: str, request: Request, body: dict[str, Any], ctx: MonitorContext = Depends(get_ctx)
) -> JSONResponse:
    denied = _check_mutation_peer(request)
    if denied is not None:
        return denied
    try:
        stream_id = _epic_stream(stream_id)
        session_id, lease_id, lineage_id, holder, ttl, limit = _claim_values({**body, "stream_id": stream_id})
        store = _store(ctx)
        claimed, outcome = store.claim_remote_session(
            stream_id=stream_id,
            holder=holder,
            lineage_id=lineage_id,
            ttl_seconds=ttl,
            session_id=session_id,
            lease_id=lease_id,
        )
        response = _stream_response(store, stream_id, limit, reveal_for=claimed)
        response["outcome"] = outcome
        return JSONResponse(content=response, headers={"Cache-Control": "no-store"})
    except TurnLeaseUnclearedError:
        # A verified occupancy conflict: the dispatcher reads only this detail prefix as "stream leased".
        detail = (
            f"{TURN_CONFLICT_PREFIX}: an active lease is never superseded when it or its successor is a dispatch "
            "turn; only the exact holder's release or an attributed force release clears it"
        )
        try:
            lease = _stream_response(store, stream_id, limit).get("lease")
        except Exception:
            lease = None
        if isinstance(lease, dict):
            raw_holder = lease.get("holder")
            current = raw_holder if isinstance(raw_holder, dict) else {}
            detail += (
                f"; current holder={current.get('agent', '?')}/{current.get('harness', '?')} "
                f"lease_digest={lease.get('lease_digest', '?')}; expires_at={lease.get('expires_at', '?')}"
            )
        return _error(409, detail)
    except LeaseConflictError:
        try:
            projection = _stream_response(store, stream_id, limit)
        except Exception:
            return _error(409, "lease conflict")
        lease = projection.get("lease")
        if not isinstance(lease, dict) or lease.get("state") != "active":
            return _error(409, "lease conflict")
        holder = lease.get("holder") or {}
        return _error(
            409,
            "epic stream already has live session; "
            f"current holder={holder.get('agent', '?')}/{holder.get('harness', '?')} "
            f"lease_digest={lease.get('lease_digest', '?')}; "
            f"expires_at={lease.get('expires_at', '?')}",
        )
    except (ValueError, ContentRejectedError):
        return _error(400, "invalid epic claim request")
    except (sqlite3.IntegrityError, LifecycleError):
        logger.exception("Remote epic claim rejected by a session-stream invariant")
        return _error(409, "epic claim rejected by a session-stream invariant")
    except Exception:
        return _server_error()


@router.post("/v1/{stream_id}/heartbeat")
def remote_heartbeat(
    stream_id: str, request: Request, body: dict[str, Any], ctx: MonitorContext = Depends(get_ctx)
) -> JSONResponse:
    denied = _check_mutation_peer(request)
    if denied is not None:
        return denied
    try:
        stream_id = _epic_stream(stream_id)
        lease = _lease_from_payload({**body, "stream_id": stream_id})
        if lease.stream_id != stream_id:
            raise ValueError("stream mismatch")
        store = _store(ctx)
        # State and session state come from the write transaction. A second
        # connection here only repeated setup and yielded the GIL (#935).
        renewed, projection_state, session_state = store.heartbeat_with_session_state(lease)
        return JSONResponse(
            content={
                "schema": SCHEMA,
                "lease": _lease_payload(
                    renewed,
                    projection_state=projection_state,
                    session_state=session_state,
                    now=utc_now(),
                    reveal_envelope=True,
                ),
            },
            headers={"Cache-Control": "no-store"},
        )
    except LeaseConflictError:
        return _error(409, "LEASE LOST")
    except (ValueError, ContentRejectedError):
        return _error(400, "invalid epic heartbeat request")
    except Exception:
        return _server_error()


@router.post("/v1/{stream_id}/handoff")
def remote_handoff(
    stream_id: str, request: Request, body: dict[str, Any], ctx: MonitorContext = Depends(get_ctx)
) -> JSONResponse:
    denied = _check_mutation_peer(request)
    if denied is not None:
        return denied
    try:
        stream_id = _epic_stream(stream_id)
        lease = _lease_from_payload({**body, "stream_id": stream_id})
        if lease.stream_id != stream_id:
            raise ValueError("stream mismatch")
        entry_type = EntryType(body.get("type"))
        body_text = body.get("body")
        if not isinstance(body_text, str):
            raise ValueError("body is invalid")
        # Idempotency-Key alias (#603 Phase 0b): a caller may supply the key via the
        # HTTP header instead of (or identically alongside) body.idempotency_key. A
        # header that disagrees with a supplied body value is refused outright rather
        # than silently preferring one — the two must name the same retry.
        header_key = request.headers.get("Idempotency-Key")
        body_key = body.get("idempotency_key")
        if header_key is not None and body_key is not None and header_key != body_key:
            raise ValueError("Idempotency-Key header conflicts with body.idempotency_key")
        idempotency_key = _token(header_key if header_key is not None else body_key, "idempotency_key")
        refs = []
        for ref in body.get("refs", []):
            if not isinstance(ref, dict) or ref.get("uri") is not None:
                raise ValueError("remote refs must use target_entry_id")
            refs.append(
                {
                    "kind": _token(ref.get("kind"), "reference kind"),
                    "target_entry_id": _integer(ref.get("target_entry_id"), "target_entry_id"),
                }
            )
        store = _store(ctx)
        appended = store.append_entry(
            lease,
            entry_type=entry_type,
            body=body_text,
            idempotency_key=idempotency_key,
            refs=tuple(EntryRef(**ref) for ref in refs),
        )
        limit = _digest_limit(body.get("digest_limit", 20))
        headers = {"Cache-Control": "no-store"}
        if appended.is_replay:
            headers["Idempotent-Replayed"] = "true"
        return JSONResponse(
            content={
                "schema": SCHEMA,
                "entry": _safe_entry(entry_as_dict(appended.entry)),
                "digest": _digest_payload(store, stream_id, limit),
            },
            headers=headers,
        )
    except (NotFoundError, LeaseConflictError):
        return _error(409, "LEASE LOST")
    except (ValueError, ContentRejectedError):
        return _error(400, "invalid epic handoff request")
    except Exception:
        return _server_error()


@router.post("/v1/{stream_id}/release")
def remote_release(
    stream_id: str, request: Request, body: dict[str, Any], ctx: MonitorContext = Depends(get_ctx)
) -> JSONResponse:
    denied = _check_mutation_peer(request)
    if denied is not None:
        return denied
    if "force" in body:
        # A loopback peer is any local process, not an operator: force release is an attributed operator
        # action and runs only through the session supervisor CLI on the Monitor host (machinery-infra#1659).
        return _error(403, FORCE_RELEASE_REFUSAL)
    try:
        stream_id = _epic_stream(stream_id)
        store = _store(ctx)
        lease = _lease_from_payload({**body, "stream_id": stream_id})
        if lease.stream_id != stream_id:
            raise ValueError("stream mismatch")
        released = store.release_remote_session(lease)
        return JSONResponse(
            content={
                "schema": SCHEMA,
                "outcome": "released",
                "lease": _lease_payload(
                    released, projection_state="released", session_state="closed", now=utc_now(), reveal_envelope=True
                ),
            },
            headers={"Cache-Control": "no-store"},
        )
    except LeaseConflictError:
        return _error(409, "LEASE LOST")
    except (ValueError, ContentRejectedError):
        return _error(400, "invalid epic release request")
    except Exception:
        return _server_error()
