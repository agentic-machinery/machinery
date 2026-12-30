"""SQLite WAL snapshot store and read-only HTTP serving for the Monitor API.

One collector process writes pre-rendered HTTP responses (body bytes, ETag,
collection timestamp and freshness metadata) into a single SQLite WAL store
under ``<batch_state_dir>/monitor-snapshots/snapshots.sqlite3``.

The serving process opens the store strictly read-only (``mode=ro``,
``PRAGMA query_only=ON``), serves pre-rendered bytes in O(1) without scanning task
records, SQLite stores, Git worktrees or GitHub, and computes true wall-clock age on
every response. A stale, missing or refused reading always reports its true state and
age; it is never presented as fresh, zero or green.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import weakref
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qsl, urlsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lu_machinery.api import panel_values
from lu_machinery.api.monitor_context import MonitorContext
from lu_machinery.api.telemetry import response as telemetry_response
from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.orchestration.fleet_repos import (
    FleetRepoError,
    load_fleet_repos,
    resolve_active_fleet_repo,
)
from lu_machinery.orientation_packet import PACKET_MAX_BYTES, json_bytes
from lu_machinery.telemetry import reader as telemetry_reader

if TYPE_CHECKING:
    from lu_machinery.api.state_helpers import PeriodicSnapshot

logger = logging.getLogger(__name__)

# Read once: the collector and the server must agree on every row until the Monitor restarts.
_SCHEDULE: Mapping[str, Any] = load_config_data("monitor_schedule.yaml")
ROUTING_BUDGET_MAX_AGE_S = float(_SCHEDULE["routing_budget"]["stale_after_s"])
VISIBILITY_FRESHNESS_BOUND_S = float(_SCHEDULE["visibility"]["stale_after_s"])
# The milestone source is healthy up to this age (also milestones_router.FRESHNESS_BOUND_SECONDS).
# This is the age of the data only: the visibility gate keeps its own bound.
MILESTONES_STALE_AFTER_S = float(_SCHEDULE["milestones"]["stale_after_s"])
_PAGES_KEY = "state:pages:v1"
_PAGE_RECHECKED = "x-page-rechecked-at"
SEAT_ENDED_KEY = "monitor:brief:v1:seat-ended"  # Internal only, with the brief's collection time.
_VISIBILITY_KEY = "visibility:current"
_CONFIRMED_PAIRS = "confirmed-public-pairs"
VISIBILITY_DIGEST_HEADER = "x-snapshot-visibility-digest"
VISIBILITY_OBSERVED_AT_HEADER = "x-snapshot-visibility-observed-at"
_VISIBILITY_FUTURE_SKEW_TOLERANCE_S = float(_SCHEDULE["visibility"]["future_skew_s"])

SNAPSHOT_MODE_ENV = "LU_MONITOR_SNAPSHOT_MODE"
SNAPSHOT_COLLECTOR_ENV = "LU_MONITOR_SNAPSHOT_COLLECTOR"
SNAPSHOT_DB_ENV = "LU_MONITOR_SNAPSHOT_DB"

SnapshotMode = Literal["snapshot", "legacy"]
CollectorLaunchMode = Literal["embedded", "external", "off"]
ScopeKind = Literal["public", "local_only", "caller_scoped"]

VALID_SNAPSHOT_MODES: frozenset[str] = frozenset({"snapshot", "legacy"})
VALID_COLLECTOR_MODES: frozenset[str] = frozenset({"embedded", "external", "off"})

STORE_DIR_NAME = "monitor-snapshots"
STORE_DB_NAME = "snapshots.sqlite3"
PUSHED_REPORTS_FILE = "pushed-reports.json"

# v3 invalidates pre-upgrade snapshots written before the two-field public coordinator roster and detail snapshot.
# v4 invalidates worker and occupancy snapshots that still list observers.
SNAPSHOT_SCHEMA_VERSION = 4
_READ_BUSY_TIMEOUT_MS = _SCHEDULE["store"]["read_busy_timeout_ms"]
_WRITE_BUSY_TIMEOUT_MS = _SCHEDULE["store"]["write_busy_timeout_ms"]
_EMPTY_RETRY_AFTER_S = _SCHEDULE["store"]["empty_retry_after_s"]
_MODEL_STATS_WINDOWS: tuple[str, ...] = ("24h", "7d", "30d", "90d", "all")
TELEMETRY_ERRORS_HOURS: tuple[int, ...] = (6, 24, 168, 336)  # not-a-parameter: the windows named in the snapshot keys
_TELEMETRY_DEFAULT_HOURS = 24  # not-a-parameter: the telemetry routes' own default window, which their keys leave out
_DELEGATE_TASKS_SNAPSHOT_LIMIT = 500  # not-a-parameter: the route's largest page, named in the snapshot key

_DDL = """
CREATE TABLE IF NOT EXISTS snapshots (
    key TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    status_code INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    body BLOB NOT NULL,
    etag TEXT NOT NULL,
    collected_at REAL NOT NULL,
    observed_at REAL,
    stale_after_s REAL NOT NULL,
    unavailable INTEGER NOT NULL DEFAULT 0,
    headers_json TEXT NOT NULL DEFAULT '{}',
    payload_bytes INTEGER NOT NULL DEFAULT 0,
    collect_ms REAL NOT NULL DEFAULT 0.0
);

-- Cover the parent metadata: even reading columns after a large body can walk its overflow pages.
CREATE INDEX IF NOT EXISTS page_metadata ON snapshots (
    key, schema_version, status_code, content_type, etag, collected_at, observed_at,
    stale_after_s, unavailable, headers_json, payload_bytes, collect_ms
) WHERE key = 'state:pages:v1';

CREATE TABLE IF NOT EXISTS page_views (
    name TEXT PRIMARY KEY,
    source_etag TEXT NOT NULL,
    body BLOB NOT NULL,
    etag TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_status (
    key TEXT PRIMARY KEY,
    last_attempt_at REAL NOT NULL,
    last_success_at REAL,
    last_error TEXT,
    last_duration_ms REAL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'idle'
);

CREATE TABLE IF NOT EXISTS collector_heartbeat (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    pid INTEGER NOT NULL,
    started_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    cycle_count INTEGER NOT NULL DEFAULT 0,
    rss_bytes INTEGER NOT NULL DEFAULT 0,
    cpu_seconds REAL NOT NULL DEFAULT 0.0,
    last_write_error TEXT
);
"""


class SnapshotStoreWriteError(RuntimeError):
    """Typed refusal when the snapshot store cannot be written (for example ENOSPC)."""


def _under_pytest() -> bool:
    return "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST") is not None


def resolve_snapshot_mode(
    ctx: MonitorContext,
    *,
    explicit: SnapshotMode | None = None,
) -> SnapshotMode:
    """Resolve the serving mode fail-closed.

    ``explicit`` or ``LU_MONITOR_SNAPSHOT_MODE`` wins and rejects invalid values.
    Unset defaults to ``snapshot`` for production contexts outside pytest, and
    ``legacy`` for fixture contexts and unit tests unless explicitly enabled.
    """
    if explicit is not None:
        if explicit not in VALID_SNAPSHOT_MODES:
            raise ValueError(f"invalid snapshot mode: {explicit!r}")
        return explicit
    raw = os.environ.get(SNAPSHOT_MODE_ENV)
    if raw is not None and raw.strip() != "":
        normalized = raw.strip().lower()
        if normalized not in VALID_SNAPSHOT_MODES:
            raise ValueError(f"invalid {SNAPSHOT_MODE_ENV}: {raw!r}; expected one of {sorted(VALID_SNAPSHOT_MODES)}")
        return normalized  # type: ignore[return-value]
    if ctx.root is not None or _under_pytest():
        return "legacy"
    return "snapshot"


def resolve_collector_launch_mode(
    mode: SnapshotMode,
    *,
    explicit: CollectorLaunchMode | None = None,
) -> CollectorLaunchMode:
    """Resolve how the snapshot collector runs, failing closed on invalid settings."""
    if explicit is not None:
        chosen = explicit
    else:
        raw = os.environ.get(SNAPSHOT_COLLECTOR_ENV)
        if raw is not None and raw.strip() != "":
            chosen_raw = raw.strip().lower()
            if chosen_raw not in VALID_COLLECTOR_MODES:
                raise ValueError(
                    f"invalid {SNAPSHOT_COLLECTOR_ENV}: {raw!r}; expected one of {sorted(VALID_COLLECTOR_MODES)}"
                )
            chosen = chosen_raw  # type: ignore[assignment]
        elif mode == "legacy":
            chosen = "off"
        elif _under_pytest():
            chosen = "external"
        else:
            chosen = "embedded"
    if chosen not in VALID_COLLECTOR_MODES:
        raise ValueError(f"invalid collector launch mode: {chosen!r}")
    if mode == "snapshot" and chosen == "off":
        raise ValueError(f"{SNAPSHOT_COLLECTOR_ENV}='off' is not valid when {SNAPSHOT_MODE_ENV}='snapshot'")
    return chosen


def is_snapshot_serve_mode(ctx: MonitorContext) -> bool:
    """Whether ``ctx`` is bound to snapshot serving mode."""
    return getattr(ctx.runtime, "_snapshot_mode", None) == "snapshot"


def mark_context_snapshot_mode(ctx: MonitorContext, mode: SnapshotMode) -> None:
    """Record the resolved serving mode on ``ctx.runtime`` for router lifespans."""
    ctx.runtime._snapshot_mode = mode  # type: ignore[attr-defined]


def snapshot_dir(ctx: MonitorContext) -> Path:
    """Directory holding the SQLite WAL snapshot store for ``ctx``."""
    override = os.environ.get(SNAPSHOT_DB_ENV)
    if override and ctx.root is None:
        return Path(override).expanduser().parent
    return ctx.roots.batch_state_dir / STORE_DIR_NAME


def snapshot_db_path(ctx: MonitorContext) -> Path:
    """Path to the SQLite WAL snapshot database for ``ctx``."""
    override = os.environ.get(SNAPSHOT_DB_ENV)
    if override and ctx.root is None:
        return Path(override).expanduser()
    return snapshot_dir(ctx) / STORE_DB_NAME


def _ensure_real_dir(directory: Path) -> Path:
    """Create ``directory`` if missing and refuse any symlink component."""
    directory.mkdir(parents=True, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise SnapshotStoreWriteError("snapshot_dir_not_directory")
    return directory


def _is_regular_or_missing(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode)


@dataclass(frozen=True)
class SnapshotRecord:
    """One persisted pre-rendered HTTP snapshot."""

    key: str
    schema_version: int
    status_code: int
    content_type: str
    body: bytes
    etag: str
    collected_at: float
    observed_at: float | None
    stale_after_s: float
    unavailable: bool
    headers: Mapping[str, str]
    payload_bytes: int
    collect_ms: float
    latest_visibility_digest: bytes | None = None
    latest_visibility_at: float | None = None
    page_view: str | None = None


@dataclass(frozen=True)
class CollectorHeartbeat:
    """Latest liveness and resource reading written by the collector process."""

    pid: int
    started_at: float
    heartbeat_at: float
    cycle_count: int
    rss_bytes: int
    cpu_seconds: float
    last_write_error: str | None


@dataclass(frozen=True)
class CollectorJobStatus:
    """Latest execution state of one collector job."""

    key: str
    last_attempt_at: float
    last_success_at: float | None
    last_error: str | None
    last_duration_ms: float | None
    consecutive_failures: int
    state: str


type PublicPairs = frozenset[tuple[str, str]]


def registry_public_pairs() -> PublicPairs | None:
    """Resolve the entire public registry or fail closed, including on a broken selector."""
    try:
        registry = load_fleet_repos()
        pairs = set()
        for key, repo in registry.items():
            if not (repo.role.startswith("public-") and repo.visibility in (None, "public")):
                continue
            active = resolve_active_fleet_repo(repo.key, repos=registry).active_github
            if not active.isascii():
                return None
            pairs.add((key, active.lower()))
        return frozenset(pairs)
    except (FleetRepoError, OSError, RuntimeError):
        return None


def _pairs_digest(pairs: PublicPairs) -> str:
    payload = json.dumps(sorted(pairs), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_registry_visibility_digest() -> str | None:
    """Fingerprint the live registry, returning None on any registry or selector failure."""
    pairs = registry_public_pairs()
    return None if pairs is None else _pairs_digest(pairs)


@dataclass(frozen=True)
class VisibilityProof:
    registry: PublicPairs
    confirmed: PublicPairs
    observed_at: float

    def matches(self, other: VisibilityProof | None) -> bool:
        """A refresh of the same public set does not invalidate a render or renew its original time."""
        return other is not None and self.registry == other.registry and self.confirmed == other.confirmed

    @property
    def digest(self) -> str:
        # Keep the registry half independently checkable in the serving process.
        return f"{_pairs_digest(self.registry)}:{_pairs_digest(self.confirmed)}"


def visibility_epoch_is_current(epoch: float, now: float) -> bool:
    return isinstance(epoch, (float, int)) and math.isfinite(epoch) and epoch > 0 and (
        -_VISIBILITY_FUTURE_SKEW_TOLERANCE_S <= now - epoch <= VISIBILITY_FRESHNESS_BOUND_S
    )


def visibility_is_current(
    record: SnapshotRecord,
    age_s: float,
    *,
    now: float | None = None,
) -> bool:
    """Require a current build and proof. Source age affects staleness only."""
    current = time.time() if now is None else float(now)
    if not visibility_epoch_is_current(record.collected_at, current):
        return False
    if record.latest_visibility_at is None or not visibility_epoch_is_current(record.latest_visibility_at, current):
        return False
    recorded_digest: str | None = None
    recorded_observed_raw: str | None = None
    for k, v in record.headers.items():
        lk = k.lower()
        if lk == VISIBILITY_DIGEST_HEADER:
            recorded_digest = v
        elif lk == VISIBILITY_OBSERVED_AT_HEADER:
            recorded_observed_raw = v
    if not recorded_digest or not recorded_observed_raw:
        return False
    try:
        recorded_observed_at = float(recorded_observed_raw)
    except ValueError:
        return False
    if not visibility_epoch_is_current(recorded_observed_at, current):
        return False
    if not recorded_digest.isascii() or record.latest_visibility_digest != recorded_digest.encode("ascii"):
        return False
    registry, separator, _ = recorded_digest.partition(":")
    return bool(separator) and registry == compute_registry_visibility_digest()


_PERIODIC_REFRESH_LOCKS_GUARD = threading.Lock()
_PERIODIC_REFRESH_LOCKS: weakref.WeakKeyDictionary[Any, threading.Lock] = weakref.WeakKeyDictionary()


def _periodic_refresh_lock(snap: Any) -> threading.Lock:
    with _PERIODIC_REFRESH_LOCKS_GUARD:
        lock = _PERIODIC_REFRESH_LOCKS.get(snap)
        if lock is None:
            lock = threading.Lock()
            _PERIODIC_REFRESH_LOCKS[snap] = lock
        return lock


def read_periodic_snapshot_in_snapshot_mode[T](
    ctx: MonitorContext,
    snap: PeriodicSnapshot[T],
) -> tuple[T, float]:
    """Read a ``PeriodicSnapshot``, refreshing under a lock in snapshot mode when empty or stale.

    Legacy mode delegates directly to ``snap.read()`` with unchanged lifespan semantics.
    Snapshot mode disables per-router background writers, so fall-through filtered queries
    refresh on demand whenever nothing is stored or the stored age reaches ``snap.interval``,
    coalescing concurrent readers onto one refresh.
    """
    if not is_snapshot_serve_mode(ctx):
        return snap.read()
    stored = snap.read_stored(wake=False)
    if stored is not None and stored[1] < snap.interval:
        return stored
    with _periodic_refresh_lock(snap):
        stored = snap.read_stored(wake=False)
        if stored is not None and stored[1] < snap.interval:
            return stored
        snap.refresh()
        return snap.read()


def compute_etag(body: bytes) -> str:
    """Strong ETag derived from exact UTF-8 response bytes."""
    return f'"{hashlib.sha256(body).hexdigest()[:16]}"'


@dataclass(frozen=True)
class PageBatch:
    index: bytes
    views: list[tuple[str, str, bytes, str]]
    source: bytes | None = None
    rechecked_at: str | None = None


def _page_source(snapshot: dict[str, Any]) -> bytes:
    """Compare every input to the projections, including prompts and history absent from the filter index."""
    metadata = {k: v for k, v in snapshot.items() if k not in {"pages", "collected_at"}}
    digest = hashlib.sha256(json.dumps(metadata, ensure_ascii=False).encode())
    # Bound temporary storage to one page, even with tens of MB of history.
    for item in snapshot["pages"].items():
        digest.update(json.dumps(item, ensure_ascii=False).encode())
    return digest.digest()


def collect_page_batch(ctx: MonitorContext, writer: SnapshotStoreWriter | None = None) -> PageBatch:
    """Prepare separate records in the collector thread. No HTTP response carries the combined histories."""
    from lu_machinery.api import opsec_sanitize, page_life  # noqa: PLC0415  # lazy-ok: page_life uses the store

    snapshot = page_life.collect_page_life_snapshot(ctx)
    source = None
    stamp = snapshot.get("collected_at")
    if writer and snapshot.get("availability") == "ok" and isinstance(stamp, str):
        source = _page_source(snapshot)
        if (index := writer.unchanged_pages(source)) is not None:
            return PageBatch(index, [], source, opsec_sanitize.sanitize_text(stamp))
    snapshot = opsec_sanitize.sanitize_document(snapshot)
    index = bytes(JSONResponse(page_life.page_filter_index(snapshot)).body)
    views = _page_views(snapshot, compute_etag(index)) if snapshot.get("availability") == "ok" else []
    return PageBatch(index, views, source)


def _page_views(snapshot: dict[str, Any], etag: str) -> list[tuple[str, str, bytes, str]]:
    """Materialize only the local pages record, before acquiring the SQLite write lock."""
    from lu_machinery.api import page_life, seat_view  # noqa: PLC0415  # lazy-ok: both use the store

    rows = []

    def add(name: str, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        rows.append((name, etag, body, compute_etag(body)))

    add("list", page_life.project_dashboard_list(snapshot))
    add("attention", seat_view.page_attention(snapshot))
    pages = snapshot.get("pages")
    if isinstance(pages, dict):
        for name in pages:
            kind, _, slug = name.partition("/")
            if page_life.valid_kind(kind) and page_life.valid_slug(slug):
                detail = page_life.project_detail_response(snapshot, kind=kind, slug=slug)
                if detail is not None:
                    add(name, detail)
    return rows


class SnapshotStoreWriter:
    """Single-writer handle for ``snapshots.sqlite3`` (WAL mode)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._page_source: tuple[bytes, int] | None = None

    def unchanged_pages(self, source: bytes) -> bytes | None:
        """Only reuse this writer's own committed projections. Any other writer invalidates the proof."""
        with self._lock:
            conn = self._conn
            if conn is None or self._page_source != (source, conn.execute("PRAGMA data_version").fetchone()[0]):
                return None
            row = conn.execute("SELECT body FROM snapshots WHERE key = ?", (_PAGES_KEY,)).fetchone()
            return row[0] if row else None

    def open(self) -> None:
        with self._lock:
            self._ensure_open()

    def _ensure_open(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        _ensure_real_dir(self.db_path.parent)
        if not _is_regular_or_missing(self.db_path):
            raise SnapshotStoreWriteError("snapshot_db_not_regular")
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=_WRITE_BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA wal_autocheckpoint=100")
            conn.executescript(_DDL)
        except (OSError, sqlite3.Error) as exc:
            raise SnapshotStoreWriteError(f"snapshot_store_open_failed:{type(exc).__name__}") from exc
        self._conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
                    self._page_source = None

    def publish_visibility(self, proof: VisibilityProof | None) -> None:
        """Publish the latest decision before rendering. Never replace last-good view bytes on failure."""
        self.write_snapshot(
            key=_VISIBILITY_KEY, status_code=200 if proof else 503, content_type="application/octet-stream",
            body=proof.digest.encode("ascii") if proof else b"", collected_at=time.time(),
            headers={_CONFIRMED_PAIRS: json.dumps(sorted(proof.confirmed))} if proof else {},
            observed_at=proof.observed_at if proof else None, stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
            unavailable=proof is None,
        )

    def write_snapshot(
        self,
        *,
        key: str,
        status_code: int,
        content_type: str,
        body: bytes,
        collected_at: float,
        stale_after_s: float,
        observed_at: float | None = None,
        unavailable: bool = False,
        headers: Mapping[str, str] | None = None,
        collect_ms: float = 0.0,
        schema_version: int = SNAPSHOT_SCHEMA_VERSION,
        visibility_digest: str | None = None,
        visibility_observed_at: float | None = None,
        page_batch: PageBatch | None = None,
        seat_ended: list[dict[str, Any]] | None = None,
    ) -> str:
        """Atomically store one pre-rendered snapshot and return its ETag."""
        etag = compute_etag(body)
        views = []
        if body and (content_type == "application/json" or content_type.endswith("+json")):
            try:
                parsed = json_depth.loads(body, max_depth=512)
                if key == _PAGES_KEY and isinstance(parsed, dict) and not unavailable:
                    views = page_batch.views if page_batch is not None else _page_views(parsed, etag)
            except (ValueError, RecursionError) as exc:
                raise SnapshotStoreWriteError("invalid_snapshot_json") from exc
        merged_headers = dict(headers or {})
        rechecked_at = page_batch.rechecked_at if key == _PAGES_KEY and page_batch else None
        rechecked = rechecked_at is not None
        if rechecked_at is not None:
            merged_headers[_PAGE_RECHECKED] = rechecked_at
        if visibility_digest is not None:
            merged_headers[VISIBILITY_DIGEST_HEADER] = visibility_digest
        if visibility_observed_at is not None and math.isfinite(float(visibility_observed_at)):
            merged_headers[VISIBILITY_OBSERVED_AT_HEADER] = f"{float(visibility_observed_at):.6f}"
        headers_json = json.dumps(merged_headers, separators=(",", ":"), sort_keys=True)
        entries = [(key, body, etag)]
        if key == "monitor:brief:v1" and seat_ended is not None:
            history = json.dumps({"items": seat_ended}, ensure_ascii=False, separators=(",", ":")).encode()
            entries.append((SEAT_ENDED_KEY, history, compute_etag(history)))
        with self._lock:
            conn = self._ensure_open()
            try:
                conn.execute("BEGIN IMMEDIATE")
                page_source = None
                if key == _PAGES_KEY and page_batch and page_batch.source and not unavailable:
                    page_source = (page_batch.source, conn.execute("PRAGMA data_version").fetchone()[0])
                if rechecked and (page_source is None or self._page_source != page_source):
                    raise sqlite3.IntegrityError("page store changed during collection")
                for name, payload, digest in entries:
                    if rechecked or name in {"coordinators:trusted", "coordinators:details:trusted"}:
                        # Keep the payload and its strong ETag. Even identical bytes get the new age and status.
                        if conn.execute(
                            """UPDATE snapshots SET collected_at=?, observed_at=?, stale_after_s=?, headers_json=?,
                                      collect_ms=?, unavailable=?, status_code=?, content_type=?
                               WHERE key=? AND schema_version=? AND etag=? AND body=?""",
                            (collected_at, observed_at, stale_after_s, headers_json, collect_ms, int(unavailable),
                             status_code, content_type, name, schema_version, digest, payload),
                        ).rowcount:
                            continue
                        if rechecked:
                            raise sqlite3.IntegrityError("page index changed during collection")
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO snapshots (
                            key, schema_version, status_code, content_type, body,
                            etag, collected_at, observed_at, stale_after_s, unavailable,
                            headers_json, payload_bytes, collect_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            name,
                            schema_version,
                            int(status_code),
                            content_type,
                            sqlite3.Binary(payload),
                            digest,
                            float(collected_at),
                            float(observed_at) if observed_at is not None else None,
                            float(stale_after_s),
                            1 if unavailable else 0,
                            headers_json,
                            len(payload),
                            float(collect_ms),
                        ),
                    )
                if key == "monitor:brief:v1" and seat_ended is None:
                    conn.execute("DELETE FROM snapshots WHERE key = ?", (SEAT_ENDED_KEY,))
                if key == _PAGES_KEY and not rechecked:
                    conn.execute("DELETE FROM page_views")
                    conn.executemany("INSERT INTO page_views (name, source_etag, body, etag) VALUES (?, ?, ?, ?)", views)
                conn.execute("COMMIT")
                if key == _PAGES_KEY:
                    self._page_source = page_source
            except (OSError, sqlite3.Error) as exc:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise SnapshotStoreWriteError(f"snapshot_write_failed:{type(exc).__name__}") from exc
        return etag

    def has_good_snapshot(self, key: str, *, schema_version: int = SNAPSHOT_SCHEMA_VERSION) -> bool:
        """True when ``key`` already holds a non-unavailable snapshot of the current schema."""
        with self._lock:
            conn = self._ensure_open()
            row = conn.execute(
                "SELECT unavailable FROM snapshots WHERE key = ? AND schema_version = ?",
                (key, schema_version),
            ).fetchone()
            return row is not None and int(row[0]) == 0

    def record_job_status(
        self,
        *,
        key: str,
        attempt_at: float,
        state: str,
        duration_ms: float | None = None,
        error: str | None = None,
        succeeded: bool = False,
    ) -> None:
        """Record per-job attempt/error metadata without touching stored snapshot bytes."""
        with self._lock:
            conn = self._ensure_open()
            try:
                conn.execute("BEGIN IMMEDIATE")
                prev = conn.execute(
                    "SELECT last_success_at, consecutive_failures FROM collector_status WHERE key = ?",
                    (key,),
                ).fetchone()
                prev_success = float(prev[0]) if prev and prev[0] is not None else None
                prev_failures = int(prev[1]) if prev else 0
                last_success = attempt_at if succeeded else prev_success
                failures = 0 if succeeded else prev_failures + 1
                conn.execute(
                    """
                    INSERT OR REPLACE INTO collector_status (
                        key, last_attempt_at, last_success_at, last_error,
                        last_duration_ms, consecutive_failures, state
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        float(attempt_at),
                        last_success,
                        None if succeeded else (error[:240] if error else "unknown_error"),
                        float(duration_ms) if duration_ms is not None else None,
                        failures,
                        state,
                    ),
                )
                conn.execute("COMMIT")
            except (OSError, sqlite3.Error) as exc:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise SnapshotStoreWriteError(f"collector_status_write_failed:{type(exc).__name__}") from exc

    def write_heartbeat(
        self,
        *,
        pid: int,
        started_at: float,
        heartbeat_at: float,
        cycle_count: int,
        rss_bytes: int,
        cpu_seconds: float,
        last_write_error: str | None = None,
    ) -> None:
        with self._lock:
            conn = self._ensure_open()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO collector_heartbeat (
                        id, pid, started_at, heartbeat_at, cycle_count,
                        rss_bytes, cpu_seconds, last_write_error
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(pid),
                        float(started_at),
                        float(heartbeat_at),
                        int(cycle_count),
                        int(rss_bytes),
                        float(cpu_seconds),
                        last_write_error[:240] if last_write_error else None,
                    ),
                )
                conn.execute("COMMIT")
            except (OSError, sqlite3.Error) as exc:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise SnapshotStoreWriteError(f"heartbeat_write_failed:{type(exc).__name__}") from exc

    def checkpoint(self) -> None:
        """Keep the WAL bounded without blocking readers."""
        with self._lock:
            if self._conn is None:
                return
            with suppress(sqlite3.Error):
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def demand_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".reads")


def _note_read(db_path: Path, key: str) -> None:
    """One atomic hint. Never wait for a collector, a free slot or a database lock."""
    with suppress(OSError):
        fd = os.open(demand_path(db_path), os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                os.write(fd, key.encode() + b"\n")
        finally:
            os.close(fd)


class SnapshotStoreReader:
    """Strictly read-only SQLite WAL reader with per-thread connection reuse.

    Never creates or writes the database. Reconnects cleanly when the underlying
    file inode changes (for example after an empty-store startup or rotation).
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._local = threading.local()
        self._all_conns_lock = threading.Lock()
        self._all_conns: list[sqlite3.Connection] = []

    def _connection(self) -> sqlite3.Connection | None:
        try:
            info = os.stat(self.db_path)
        except OSError:
            self._close_thread_conn()
            return None
        if not stat.S_ISREG(info.st_mode):
            self._close_thread_conn()
            return None
        identity = (info.st_dev, info.st_ino)
        cached: tuple[tuple[int, int], sqlite3.Connection] | None = getattr(self._local, "entry", None)
        if cached is not None and cached[0] == identity:
            return cached[1]
        self._close_thread_conn()
        try:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=_READ_BUSY_TIMEOUT_MS / 1000.0)
            conn.execute("PRAGMA query_only=ON")
        except (OSError, sqlite3.Error):
            return None
        self._local.entry = (identity, conn)
        with self._all_conns_lock:
            self._all_conns.append(conn)
        return conn

    def _close_thread_conn(self) -> None:
        cached = getattr(self._local, "entry", None)
        if cached is None:
            return
        self._local.entry = None
        conn = cached[1]
        with self._all_conns_lock:
            if conn in self._all_conns:
                self._all_conns.remove(conn)
        with suppress(sqlite3.Error):
            conn.close()

    def close(self) -> None:
        self._close_thread_conn()
        with self._all_conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            with suppress(sqlite3.Error):
                conn.close()

    def read_snapshot(
        self,
        key: str,
        *,
        schema_version: int = SNAPSHOT_SCHEMA_VERSION,
    ) -> SnapshotRecord | None:
        if key in SNAPSHOT_SPECS_BY_KEY:
            _note_read(self.db_path, key)
        conn = self._connection()
        if conn is None:
            return None
        try:
            row = conn.execute(
                """
                SELECT s.key, s.schema_version, s.status_code, s.content_type, s.body,
                       s.etag, s.collected_at, s.observed_at, s.stale_after_s, s.unavailable,
                       s.headers_json, s.payload_bytes, s.collect_ms, proof.body, proof.observed_at
                FROM snapshots AS s
                LEFT JOIN snapshots AS proof
                  ON proof.key = ? AND proof.schema_version = s.schema_version AND NOT proof.unavailable
                WHERE s.key = ? AND s.schema_version = ?
                """,
                (_VISIBILITY_KEY, key, schema_version),
            ).fetchone()
        except sqlite3.Error:
            self._close_thread_conn()
            return None
        if row is None:
            return None
        return self._record(row)

    def read_page_view(self, name: str) -> SnapshotRecord | None:
        """Read a projection and its canonical metadata in a single WAL snapshot."""
        _note_read(self.db_path, _PAGES_KEY)
        conn = self._connection()
        if conn is None:
            return None
        try:
            row = conn.execute(
                """
                SELECT s.key, s.schema_version, s.status_code, s.content_type, v.body,
                       v.etag, s.collected_at, s.observed_at, s.stale_after_s, s.unavailable,
                       s.headers_json, length(v.body), s.collect_ms, NULL, NULL
                FROM snapshots AS s INDEXED BY page_metadata
                JOIN page_views AS v ON v.source_etag = s.etag
                WHERE s.key = 'state:pages:v1' AND s.schema_version = ? AND v.name = ?
                """,
                (SNAPSHOT_SCHEMA_VERSION, name),
            ).fetchone()
        except sqlite3.Error:
            # A pre-upgrade writer has neither the table nor the index.
            row = None
        if row is not None and isinstance(row[4], bytes) and compute_etag(row[4]) == row[5]:
            return self._record(row, page_view=name)
        return self.read_snapshot(_PAGES_KEY)

    @staticmethod
    def _record(row: tuple[Any, ...], *, page_view: str | None = None) -> SnapshotRecord:
        try:
            raw_headers = json_depth.loads(row[10], max_depth=16) if row[10] else {}
            headers = (
                {k: v for k, v in raw_headers.items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(raw_headers, dict)
                else {}
            )
        except (ValueError, RecursionError):
            headers = {}
        return SnapshotRecord(
            key=str(row[0]),
            schema_version=int(row[1]),
            status_code=int(row[2]),
            content_type=str(row[3]),
            body=bytes(row[4]),
            etag=str(row[5]),
            collected_at=float(row[6]),
            observed_at=float(row[7]) if row[7] is not None else None,
            stale_after_s=float(row[8]),
            unavailable=bool(row[9]),
            headers={str(k): str(v) for k, v in headers.items()},
            payload_bytes=int(row[11]),
            collect_ms=float(row[12]),
            latest_visibility_digest=row[13],
            latest_visibility_at=row[14],
            page_view=page_view,
        )

    def current_visibility(self) -> VisibilityProof | None:
        """Read the pair set and its digest atomically. Legacy digest-only rows cannot authorize a query."""
        record = self.read_snapshot(_VISIBILITY_KEY)
        if record is None or record.unavailable or record.status_code != 200 or record.observed_at is None:
            return None
        if not visibility_epoch_is_current(record.observed_at, time.time()):
            return None
        registry = registry_public_pairs()
        if registry is None:
            return None
        try:
            pairs = json_depth.loads(record.headers[_CONFIRMED_PAIRS], max_depth=3)
        except (KeyError, ValueError, RecursionError):
            return None
        if not isinstance(pairs, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair)
            for pair in pairs
        ):
            return None
        confirmed = frozenset((key, slug) for key, slug in pairs)
        proof = VisibilityProof(registry, confirmed, record.observed_at)
        if not confirmed <= registry or proof.digest.encode("ascii") != record.body:
            return None
        return proof

    def read_heartbeat(self) -> CollectorHeartbeat | None:
        conn = self._connection()
        if conn is None:
            return None
        try:
            row = conn.execute(
                """
                SELECT pid, started_at, heartbeat_at, cycle_count,
                       rss_bytes, cpu_seconds, last_write_error
                FROM collector_heartbeat
                WHERE id = 1
                """
            ).fetchone()
        except sqlite3.Error:
            self._close_thread_conn()
            return None
        if row is None:
            return None
        return CollectorHeartbeat(
            pid=int(row[0]),
            started_at=float(row[1]),
            heartbeat_at=float(row[2]),
            cycle_count=int(row[3]),
            rss_bytes=int(row[4]),
            cpu_seconds=float(row[5]),
            last_write_error=str(row[6]) if row[6] is not None else None,
        )

    def read_statuses(self) -> list[CollectorJobStatus]:
        conn = self._connection()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                """
                SELECT key, last_attempt_at, last_success_at, last_error,
                       last_duration_ms, consecutive_failures, state
                FROM collector_status
                ORDER BY key
                """
            ).fetchall()
        except sqlite3.Error:
            self._close_thread_conn()
            return []
        return [
            CollectorJobStatus(
                key=str(row[0]),
                last_attempt_at=float(row[1]),
                last_success_at=float(row[2]) if row[2] is not None else None,
                last_error=str(row[3]) if row[3] is not None else None,
                last_duration_ms=float(row[4]) if row[4] is not None else None,
                consecutive_failures=int(row[5]),
                state=str(row[6]),
            )
            for row in rows
        ]


# --- Pushed in-memory store sidecars (one writer = serving POST, reader = collector) ----------


def _atomic_write_json(path: Path, payload: object) -> None:
    try:
        _ensure_real_dir(path.parent)
        tmp = path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        with open(tmp, "wb") as stream:
            stream.write(encoded)
        os.replace(tmp, path)
    except (OSError, SnapshotStoreWriteError) as exc:
        logger.warning("snapshot sidecar write skipped: %s", type(exc).__name__)


def mirror_pushed_reports(ctx: MonitorContext, store: Mapping[str, Any] | None) -> None:
    """Persist live pushed host reports for the collector process when in snapshot mode."""
    if store is None or not is_snapshot_serve_mode(ctx):
        return
    now_mono = time.monotonic()
    now_epoch = time.time()
    rows: list[dict[str, Any]] = []
    for row in list(store.values()):
        remaining = row.expires_at_mono - now_mono
        if remaining <= 0:
            continue
        rows.append({
            "host_id": row.host_id,
            "document": row.document,
            "received_at_epoch": now_epoch - max(0.0, now_mono - row.received_at_mono),
            "expires_at_epoch": now_epoch + remaining,
            "collected_at": row.collected_at.isoformat(),
            "workers_status": row.workers_status,
        })
    _atomic_write_json(snapshot_dir(ctx) / PUSHED_REPORTS_FILE, {"rows": rows})


def load_pushed_reports(
    ctx: MonitorContext,
    store: dict[str, Any] | None,
    *,
    report_cls: Callable[..., Any],
) -> None:
    """Load non-expired pushed host reports mirrored by the serving process."""
    if store is None:
        return
    path = snapshot_dir(ctx) / PUSHED_REPORTS_FILE
    try:
        raw = json_depth.loads(path.read_bytes().decode("utf-8"), max_depth=64)
    except (OSError, ValueError, RecursionError):
        return
    if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
        return
    now_mono = time.monotonic()
    now_epoch = time.time()
    fresh: dict[str, Any] = {}
    for item in raw["rows"]:
        if not isinstance(item, dict):
            continue
        try:
            expires_epoch = float(item["expires_at_epoch"])
            if expires_epoch <= now_epoch:
                continue
            received_epoch = float(item["received_at_epoch"])
            collected_at = datetime.fromisoformat(str(item["collected_at"]))
            host_id = str(item["host_id"])
            document = item["document"]
            if not isinstance(document, dict):
                continue
            fresh[host_id] = report_cls(
                host_id=host_id,
                document=document,
                received_at_mono=now_mono - max(0.0, now_epoch - received_epoch),
                expires_at_mono=now_mono + (expires_epoch - now_epoch),
                collected_at=collected_at,
                workers_status=str(item.get("workers_status") or "unreported"),
            )
        except (KeyError, TypeError, ValueError):
            continue
    store.clear()
    store.update(fresh)


# --- Declarative route snapshot registry -------------------------------------------------------


@dataclass(frozen=True)
class SnapshotSpec:
    """Declarative contract shared by collector and read-only server."""

    key: str
    path: str
    # From the snapshot's row in monitor_schedule.yaml.
    interval_s: float
    stale_after_s: float
    timeout_s: float
    query: str = ""
    scope: ScopeKind = "public"
    warming_detail: str = "snapshot not ready"
    # Optional key of a lightweight dynamic aging hook applied on read.
    aging_kind: str | None = None
    # Collector wave: 0 = core fast local, 1 = medium local/DB, 2 = heavy analytics,
    # 3 = visibility-gated / GitHub (synchronized with PR visibility read), 4 = composite views.
    wave: int = 1
    # True when response content depends on confirmed_public_by_key (210 s bound + live registry).
    visibility_gated: bool = False

    @property
    def request_target(self) -> str:
        return f"{self.path}?{self.query}" if self.query else self.path


# Preserve the original keys and schedules for loopback polling. Only the separate
# public renders run in the GitHub wave, before the 210 s proof bound expires.
_AUDIENCE_PATHS = frozenset({
    "/api/delegate/active", "/api/delegate/recent", "/api/delegate/tasks", "/api/fleet/model-stats",
})
_COORDINATOR_DETAIL_PREFIX = "/api/session-streams/v1/coordinators/"
_PAGE_LIFE_DETAIL_PREFIX = "/api/state/page/v1/"
# Served as the ``subscriptions`` section of the stored routing budget: only the collector's process holds the
# readings that need a sign-in (Claude, AGY b), and the pages read that section.
_SUBSCRIPTIONS_PATH = "/api/runtime/subscriptions"
_COORDINATOR_ID_RE = re.compile(r"^(?:cto|epic:[1-9][0-9]*|area:[a-z0-9][a-z0-9-]{0,63})$")


def _row(key: str) -> dict[str, Any]:
    """The schedule of one snapshot; a shared stale bound is named by its section."""
    row = _SCHEDULE["snapshots"][key]
    stale = row["stale_after_s"]
    return {
        "interval_s": float(row["interval_s"]),
        "stale_after_s": float(_SCHEDULE[stale]["stale_after_s"] if isinstance(stale, str) else stale),
        "timeout_s": float(row["timeout_s"]),
    }


def _spec(key: str, path: str, **fields: Any) -> SnapshotSpec:
    return SnapshotSpec(key, path, **_row(key), **fields)


def _build_snapshot_specs() -> tuple[SnapshotSpec, ...]:
    specs: list[SnapshotSpec] = [
        # Wave 0: fast core local readings (seconds to warm, highest caller frequency)
        _spec("ops:alerts", "/api/ops/v1/alerts", aging_kind="alerts", wave=0),
        _spec("ops:disk", "/api/ops/v1/disk", wave=0),
        _spec("ops:tool-readiness", "/api/ops/v1/tool-readiness", wave=0),
        _spec("comms:metrics", "/api/comms/v1/metrics", wave=0),
        _spec("fleet:seats", "/api/fleet/seats", wave=0),
        _spec("fleet:deliveries", "/api/fleet/deliveries", wave=0),
        _spec("fleet:deliveries:25", "/api/fleet/deliveries", query="limit=25", wave=0),
        _spec("fleet:deliveries:queued", "/api/fleet/deliveries", query="limit=1&state=queued&since=all", wave=0),
        _spec("fleet:deliveries:running", "/api/fleet/deliveries", query="limit=1&state=running&since=all", wave=0),
        _spec("comms:dead-letters", "/api/comms/v1/dead-letters", wave=0),
        _spec(
            "comms:dead-letters:delivery:25", "/api/comms/v1/dead-letters",
            query="since=7d&subject_kind=delivery&limit=25", wave=0,
        ),
        _spec(
            "comms:dead-letters:job:25", "/api/comms/v1/dead-letters", query="since=7d&subject_kind=job&limit=25",
            wave=0,
        ),
        _spec("epics:v1", "/api/epics/v1", wave=0),
        _spec("runtime:logins", "/api/runtime/logins", aging_kind="logins", wave=0),
        _spec("runtime:agents", "/api/runtime/agents", wave=0),
        _spec("owner-waits:default", "/api/state/owner-waits/v1", scope="local_only", wave=0),
        _spec("owner-waits:monitor", "/api/state/owner-waits/v1", query="view=monitor", scope="local_only", wave=0),
        _spec("owner-orders:default", "/api/state/owner-orders/v1", scope="local_only", wave=0),
        _spec("owner-orders:monitor", "/api/state/owner-orders/v1", query="view=monitor", scope="local_only", wave=0),
        _spec("cto:retros", "/api/cto/retros", scope="local_only", wave=0),
        _spec(
            "journal:monitor:24h:100", "/api/journal", query="since=24h&limit=100&view=monitor", scope="local_only",
            wave=0,
        ),
        _spec("journal:monitor", "/api/journal", query="view=monitor", scope="local_only", wave=0),
        _spec("journal:default", "/api/journal", scope="local_only", wave=0),
        _spec("delegate:active", "/api/delegate/active", wave=0),
        _spec("delegate:active:monitor", "/api/delegate/active", query="view=monitor", wave=0),
        _spec("fleet:workers", "/api/fleet/workers/v1", wave=0),
        _spec("coordinators:trusted", "/api/session-streams/v1/coordinators", scope="caller_scoped", wave=3),
        _spec("coordinators:details:trusted", "/api/session-streams/v1/coordinators", query="view=details", scope="local_only", wave=3),
        # Wave 1: task-store, routing-budget, worktrees, server health, ACP
        _spec(
            "routing-budget:dispatch", "/api/state/routing-budget",
            warming_detail="routing budget warming", aging_kind="routing_budget", wave=1,
        ),
        _spec(
            "routing-budget:dispatch:subs", "/api/state/routing-budget", query="include_subscriptions=true",
            warming_detail="routing budget warming", aging_kind="routing_budget", wave=1,
        ),
        _spec(
            "routing-budget:acp", "/api/state/routing-budget", query="transport=acp",
            warming_detail="routing budget warming", aging_kind="routing_budget", wave=1,
        ),
        _spec("state:pace:v1", "/api/state/pace/v1", scope="local_only", aging_kind="pace", wave=1),
        _spec("state:pages:v1", "/api/state/pages/v1", query="view=snapshot", scope="local_only", wave=1),
        _spec("ai-accounts:v1", "/api/ai-accounts/v1", warming_detail="AI account figures warming", wave=1),
        _spec("provider-limits:v1", "/api/provider-limits/v1", warming_detail="provider limits warming",
              aging_kind="provider_limits", wave=1),
        _spec("delegate:recent", "/api/delegate/recent", wave=1),
        _spec("delegate:tasks:all:500", "/api/delegate/tasks", query="status=all&limit=500", wave=1),
        _spec("fleet:acp:conversations", "/api/fleet/acp/conversations", wave=1),
        _spec("runtime:routing", "/api/runtime/routing", aging_kind="runtime_routing", wave=1),
        _spec("worktrees", "/api/worktrees", wave=1),
        # Event windows travel with the trusted report so the child opens the log only once.
        _spec("telemetry:tasks:trusted", "/api/telemetry/v1/tasks", scope="caller_scoped", wave=2),
        _spec("telemetry:errors:trusted", "/api/telemetry/v1/errors", scope="caller_scoped", wave=2),
        _spec(
            "telemetry:errors:monitor:trusted", "/api/telemetry/v1/errors", query="view=monitor", scope="caller_scoped",
            wave=2,
        ),
        *(
            spec
            for hours in TELEMETRY_ERRORS_HOURS
            if hours != _TELEMETRY_DEFAULT_HOURS
            for spec in (
                _spec(
                    f"telemetry:errors:{hours}h:trusted", "/api/telemetry/v1/errors",
                    query=f"hours={hours}", scope="caller_scoped", wave=2,
                ),
                _spec(
                    f"telemetry:errors:{hours}h:monitor:trusted", "/api/telemetry/v1/errors",
                    query=f"hours={hours}&view=monitor", scope="caller_scoped", wave=2,
                ),
            )
        ),
        _spec("telemetry:capacity:trusted", "/api/telemetry/v1/capacity", scope="caller_scoped", wave=2),
        _spec("telemetry:servers:trusted", "/api/telemetry/v1/servers", scope="caller_scoped", wave=1),
        # Wave 2: heavy analytics (model-stats + trusted process report), isolated from wave 3 visibility gate
        _spec(
            "telemetry:process-report:trusted", "/api/telemetry/v1/process-report", scope="caller_scoped",
            aging_kind="process_report", wave=2,
        ),
        # Wave 3: ALL visibility-gated specs, synchronized on 120 s cadence right after synchronous PR prep
        _spec(
            "coordinators:public", "/api/session-streams/v1/coordinators", scope="caller_scoped",
            wave=3, visibility_gated=True,
        ),
        _spec(
            "telemetry:tasks:public", "/api/telemetry/v1/tasks", scope="caller_scoped", wave=3, visibility_gated=True,
        ),
        _spec(
            "telemetry:errors:public", "/api/telemetry/v1/errors", scope="caller_scoped", wave=3, visibility_gated=True,
        ),
        _spec(
            "telemetry:errors:monitor:public", "/api/telemetry/v1/errors", query="view=monitor", scope="caller_scoped",
            wave=3, visibility_gated=True,
        ),
        *(
            spec
            for hours in TELEMETRY_ERRORS_HOURS
            if hours != _TELEMETRY_DEFAULT_HOURS
            for spec in (
                _spec(
                    f"telemetry:errors:{hours}h:public", "/api/telemetry/v1/errors",
                    query=f"hours={hours}", scope="caller_scoped", wave=3, visibility_gated=True,
                ),
                _spec(
                    f"telemetry:errors:{hours}h:monitor:public", "/api/telemetry/v1/errors",
                    query=f"hours={hours}&view=monitor", scope="caller_scoped", wave=3, visibility_gated=True,
                ),
            )
        ),
        _spec(
            "telemetry:capacity:public", "/api/telemetry/v1/capacity", scope="caller_scoped",
            wave=3, visibility_gated=True,
        ),
        _spec(
            "telemetry:servers:public", "/api/telemetry/v1/servers", scope="caller_scoped",
            wave=3, visibility_gated=True,
        ),
        _spec(
            "telemetry:process-report:public", "/api/telemetry/v1/process-report", scope="caller_scoped",
            wave=3, visibility_gated=True,
        ),
        _spec("releases:v1:p1", "/api/releases/v1", wave=3, visibility_gated=True),
        _spec("git:pull-requests", "/api/git/pull-requests", wave=3, visibility_gated=True),
        _spec(
            "git:pull-requests:monitor", "/api/git/pull-requests", query="view=monitor", wave=3, visibility_gated=True,
        ),
        _spec("milestones:default", "/api/milestones", aging_kind="milestones", wave=3, visibility_gated=True),
        _spec(
            # Renders stored collections only; the live worker count in it is good for 60 s.
            "milestones:monitor", "/api/milestones", query="view=monitor",
            aging_kind="milestones", wave=3, visibility_gated=True,
        ),
        _spec("model-stats:planning", "/api/fleet/model-stats/planning", wave=3, visibility_gated=True),
        _spec(
            "model-stats:planning:monitor", "/api/fleet/model-stats/planning", query="view=monitor",
            wave=3, visibility_gated=True,
        ),
        # Wave 4: composite views built after waves 0-3 warm all prerequisites
        _spec("monitor:brief:v1", "/api/monitor/brief/v1", scope="local_only", aging_kind="monitor_brief", wave=4),
        _spec(
            "orient:steering", "/api/orient", query="lean=true&view=steering&cache_only=true", scope="local_only",
            wave=4,
        ),
        _spec("orient:full", "/api/orient", aging_kind="orient", wave=4),
        _spec("orient:lean", "/api/orient", query="lean=true", aging_kind="orient", wave=4),
    ]
    for window in _MODEL_STATS_WINDOWS:
        for view in ("page", "full", "samples"):
            specs.append(
                _spec(
                    f"model-stats:{window}:{view}",
                    "/api/fleet/model-stats",
                    query=f"window={window}&view={view}",
                    aging_kind="model_stats",
                    wave=2,
                )
            )
    for index, spec in enumerate(tuple(specs)):
        if spec.path in _AUDIENCE_PATHS:
            specs[index] = replace(spec, scope="caller_scoped")
            specs.append(replace(
                spec, key=f"{spec.key}:public", scope="caller_scoped", wave=3, visibility_gated=True,
                **_row(f"{spec.key}:public"),
            ))
    return tuple(specs)


SNAPSHOT_SPECS: tuple[SnapshotSpec, ...] = _build_snapshot_specs()
SNAPSHOT_SPECS_BY_KEY: Mapping[str, SnapshotSpec] = {spec.key: spec for spec in SNAPSHOT_SPECS}
SNAPSHOTTED_PATHS: frozenset[str] = frozenset({_SUBSCRIPTIONS_PATH, *(spec.path for spec in SNAPSHOT_SPECS)})

# Prometheus heavy-collector exposition snapshots (merged with live in-process HTTP + process metrics).
METRICS_PUBLIC_KEY = "metrics:public"
METRICS_LOCAL_KEY = "metrics:local"
METRICS_SNAPSHOT_STALE_AFTER_S = float(_SCHEDULE["metrics"]["stale_after_s"])


def _normalized_query(request: Request) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for key, value in parse_qsl(request.url.query, keep_blank_values=True):
        grouped.setdefault(key, []).append(value)
    return grouped


def _single_param(params: Mapping[str, list[str]], name: str, default: str | None = None) -> tuple[bool, str | None]:
    values = params.get(name)
    if not values:
        return True, default
    if len(values) > 1:
        return False, None
    return True, values[0]


def _bool_param(raw: str | None, default: bool) -> tuple[bool, bool]:
    if raw is None:
        return True, default
    low = raw.strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True, True
    if low in {"0", "false", "no", "off"}:
        return True, False
    return False, default


def resolve_request_snapshot(
    request: Request,
    *,
    is_trusted: bool = True,
) -> tuple[SnapshotSpec, dict[str, Any]] | None:
    """Map an incoming GET request to its ``SnapshotSpec`` and extra serving options, or ``None``."""
    path = request.url.path
    if path.startswith(_COORDINATOR_DETAIL_PREFIX):
        coord_id = path.removeprefix(_COORDINATOR_DETAIL_PREFIX)
        return None if _normalized_query(request) or not _COORDINATOR_ID_RE.fullmatch(coord_id) else (SNAPSHOT_SPECS_BY_KEY["coordinators:details:trusted"], {"coordinator_detail_id": coord_id})
    if path.startswith(_PAGE_LIFE_DETAIL_PREFIX):
        from lu_machinery.api import page_life  # noqa: PLC0415  # lazy-ok: avoid import cycle

        rest = path.removeprefix(_PAGE_LIFE_DETAIL_PREFIX)
        if _normalized_query(request) or rest.count("/") != 1:
            return None
        kind_raw, slug_raw = rest.split("/", 1)
        if page_life.valid_kind(kind_raw) is None or page_life.valid_slug(slug_raw) is None:
            return None
        return SNAPSHOT_SPECS_BY_KEY["state:pages:v1"], {"page_life_detail": {"kind": kind_raw, "slug": slug_raw}}
    if path == _SUBSCRIPTIONS_PATH:
        return None if _normalized_query(request) else (SNAPSHOT_SPECS_BY_KEY["routing-budget:dispatch:subs"], {"section": "subscriptions"})
    if path not in SNAPSHOTTED_PATHS:
        return None
    params = _normalized_query(request)
    trust_suffix = "trusted" if is_trusted else "public"
    audience = "" if is_trusted else ":public"

    # Routes with zero query parameters on their snapshotted variant
    if path in {
        "/api/ops/v1/alerts",
        "/api/ops/v1/disk",
        "/api/ops/v1/tool-readiness",
        "/api/fleet/seats",
        "/api/epics/v1",
        "/api/runtime/logins",
        "/api/runtime/agents",
        "/api/cto/retros",
        "/api/delegate/recent",
        "/api/ai-accounts/v1",
        "/api/provider-limits/v1",
        "/api/runtime/routing",
        "/api/worktrees",
        "/api/state/pace/v1",
        "/api/monitor/brief/v1",
    }:
        if params:
            return None
        key_map = {
            "/api/ops/v1/alerts": "ops:alerts",
            "/api/ops/v1/disk": "ops:disk",
            "/api/ops/v1/tool-readiness": "ops:tool-readiness",
            "/api/fleet/seats": "fleet:seats",
            "/api/epics/v1": "epics:v1",
            "/api/runtime/logins": "runtime:logins",
            "/api/runtime/agents": "runtime:agents",
            "/api/cto/retros": "cto:retros",
            "/api/delegate/recent": f"delegate:recent{audience}",
            "/api/ai-accounts/v1": "ai-accounts:v1",
            "/api/provider-limits/v1": "provider-limits:v1",
            "/api/runtime/routing": "runtime:routing",
            "/api/worktrees": "worktrees",
            "/api/state/pace/v1": "state:pace:v1",
            "/api/monitor/brief/v1": "monitor:brief:v1",
        }
        return SNAPSHOT_SPECS_BY_KEY[key_map[path]], {}

    if path == "/api/session-streams/v1/coordinators":
        return (SNAPSHOT_SPECS_BY_KEY[f"coordinators:{trust_suffix}"], {}) if not params else (SNAPSHOT_SPECS_BY_KEY["coordinators:details:trusted"], {}) if params == {"view": ["details"]} else None

    if path == "/api/comms/v1/metrics":
        if set(params) - {"include_agent_success"}:
            return None
        ok, raw = _single_param(params, "include_agent_success")
        ok_b, flag = _bool_param(raw, False)
        return (SNAPSHOT_SPECS_BY_KEY["comms:metrics"], {}) if ok and ok_b and not flag else None

    if path == "/api/fleet/workers/v1":
        if set(params) - {"host_id"}:
            return None
        ok, host = _single_param(params, "host_id")
        return (SNAPSHOT_SPECS_BY_KEY["fleet:workers"], {}) if ok and host is None else None

    if path == "/api/fleet/acp/conversations":
        if set(params) - {"limit"}:
            return None
        ok, lim = _single_param(params, "limit", "50")
        return (SNAPSHOT_SPECS_BY_KEY["fleet:acp:conversations"], {}) if ok and lim == "50" else None

    if path == "/api/releases/v1":
        if set(params) - {"page"}:
            return None
        ok, page = _single_param(params, "page", "1")
        return (SNAPSHOT_SPECS_BY_KEY["releases:v1:p1"], {}) if ok and page == "1" else None

    if path == "/api/delegate/active":
        if set(params) - {"view"}:
            return None
        ok, view = _single_param(params, "view")
        if not ok:
            return None
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY[f"delegate:active{audience}"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY[f"delegate:active:monitor{audience}"], {}
        return None

    if path == "/api/delegate/tasks":
        if set(params) - {"status", "limit"}:
            return None
        ok_s, status = _single_param(params, "status", "all")
        ok_l, lim_raw = _single_param(params, "limit", "50")
        if not (ok_s and ok_l and status == "all" and lim_raw is not None):
            return None
        try:
            limit = int(lim_raw)
        except ValueError:
            return None
        if not 1 <= limit <= _DELEGATE_TASKS_SNAPSHOT_LIMIT:
            return None
        return SNAPSHOT_SPECS_BY_KEY[f"delegate:tasks:all:500{audience}"], {"slice_tasks_limit": limit}

    if path == "/api/comms/v1/dead-letters":
        allowed = {"since", "limit", "offset", "include_cleanup", "subject_kind"}
        if set(params) - allowed:
            return None
        ok_si, since = _single_param(params, "since", "7d")
        ok_li, lim = _single_param(params, "limit", "50")
        ok_of, off = _single_param(params, "offset", "0")
        ok_cl, cl_raw = _single_param(params, "include_cleanup")
        ok_cl_b, cl = _bool_param(cl_raw, False)
        ok_sk, sk = _single_param(params, "subject_kind")
        if not (ok_si and ok_li and ok_of and ok_cl and ok_cl_b and ok_sk and since == "7d" and off == "0" and not cl):
            return None
        if sk is None and lim == "50":
            return SNAPSHOT_SPECS_BY_KEY["comms:dead-letters"], {}
        if sk == "delivery" and lim == "25":
            return SNAPSHOT_SPECS_BY_KEY["comms:dead-letters:delivery:25"], {}
        if sk == "job" and lim == "25":
            return SNAPSHOT_SPECS_BY_KEY["comms:dead-letters:job:25"], {}
        return None

    if path == "/api/fleet/deliveries":
        allowed = {"since", "window_by", "limit", "offset", "state"}
        if set(params) - allowed:
            return None
        ok_si, since = _single_param(params, "since", "7d")
        ok_wb, wb = _single_param(params, "window_by", "created")
        ok_li, lim = _single_param(params, "limit", "50")
        ok_of, off = _single_param(params, "offset", "0")
        ok_st, state = _single_param(params, "state")
        if not (ok_si and ok_wb and ok_li and ok_of and ok_st and wb == "created" and off == "0"):
            return None
        if state is None and since == "7d" and lim == "50":
            return SNAPSHOT_SPECS_BY_KEY["fleet:deliveries"], {}
        if state is None and since == "7d" and lim == "25":
            return SNAPSHOT_SPECS_BY_KEY["fleet:deliveries:25"], {}
        if state == "queued" and since == "all" and lim == "1":
            return SNAPSHOT_SPECS_BY_KEY["fleet:deliveries:queued"], {}
        if state == "running" and since == "all" and lim == "1":
            return SNAPSHOT_SPECS_BY_KEY["fleet:deliveries:running"], {}
        return None

    if path == "/api/state/pages/v1":
        from lu_machinery.api import page_life  # noqa: PLC0415  # lazy-ok: avoid import cycle

        if set(params) - {"kind", "missing"}:
            return None
        ok_k, kind_val = _single_param(params, "kind")
        ok_m, missing_val = _single_param(params, "missing")
        if not (ok_k and ok_m):
            return None
        if kind_val is not None and page_life.valid_kind(kind_val) is None:
            return None
        if missing_val is not None and missing_val not in {"any", "true", "1"} and page_life.valid_step_id(missing_val) is None:
            return None
        return SNAPSHOT_SPECS_BY_KEY["state:pages:v1"], {"page_life_list": {"kind": kind_val, "missing": missing_val}}

    if path == "/api/state/owner-waits/v1":
        if set(params) - {"view"}:
            return None
        ok, view = _single_param(params, "view")
        if not ok:
            return None
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY["owner-waits:default"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY["owner-waits:monitor"], {}
        return None

    if path == "/api/state/owner-orders/v1":
        if set(params) - {"view"}:
            return None
        ok, view = _single_param(params, "view")
        if not ok:
            return None
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY["owner-orders:default"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY["owner-orders:monitor"], {}
        return None

    if path == "/api/journal":
        allowed = {"since", "limit", "offset", "view"}
        if set(params) - allowed:
            return None
        ok_s, since = _single_param(params, "since", "7d")
        ok_l, lim = _single_param(params, "limit", "50")
        ok_o, off = _single_param(params, "offset", "0")
        ok_v, view = _single_param(params, "view")
        if not (ok_s and ok_l and ok_o and ok_v and off == "0"):
            return None
        if view is None and since == "7d" and lim == "50":
            return SNAPSHOT_SPECS_BY_KEY["journal:default"], {}
        if view == "monitor" and since == "7d" and lim == "50":
            return SNAPSHOT_SPECS_BY_KEY["journal:monitor"], {}
        if view == "monitor" and since == "24h" and lim == "100":
            return SNAPSHOT_SPECS_BY_KEY["journal:monitor:24h:100"], {}
        return None

    if path == "/api/git/pull-requests":
        if set(params) - {"view"}:
            return None
        ok, view = _single_param(params, "view")
        if not ok:
            return None
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY["git:pull-requests"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY["git:pull-requests:monitor"], {}
        return None

    if path == "/api/milestones":
        if set(params) - {"view"}:
            return None
        ok, view = _single_param(params, "view")
        if not ok:
            return None
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY["milestones:default"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY["milestones:monitor"], {}
        return None

    if path == "/api/fleet/model-stats/planning":
        if set(params) - {"view"}:
            return None
        ok, view = _single_param(params, "view")
        if not ok:
            return None
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY["model-stats:planning"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY["model-stats:planning:monitor"], {}
        return None

    if path == "/api/fleet/model-stats":
        if set(params) - {"window", "view"}:
            return None
        ok_w, window = _single_param(params, "window", "7d")
        ok_v, view = _single_param(params, "view", "full")
        if ok_w and ok_v and window in _MODEL_STATS_WINDOWS and view in {"page", "full", "samples"}:
            return SNAPSHOT_SPECS_BY_KEY[f"model-stats:{window}:{view}{audience}"], {}
        return None

    if path == "/api/state/routing-budget":
        if set(params) - {"fresh_codexbar", "transport", "include_subscriptions"}:
            return None
        ok_f, f_raw = _single_param(params, "fresh_codexbar")
        ok_fb, fresh = _bool_param(f_raw, False)
        ok_t, transport = _single_param(params, "transport", "dispatch")
        ok_s, s_raw = _single_param(params, "include_subscriptions")
        ok_sb, inc_subs = _bool_param(s_raw, False)
        if not (ok_f and ok_fb and ok_t and ok_s and ok_sb):
            return None
        # Only the collector owns usage probes. Refresh readers need the same
        # generation as ordinary readers, behind the same local-only guard.
        options = {"local_refresh": True} if fresh else {}
        if transport == "dispatch":
            key = "routing-budget:dispatch:subs" if inc_subs else "routing-budget:dispatch"
            return SNAPSHOT_SPECS_BY_KEY[key], options
        if transport == "acp" and not inc_subs:
            return SNAPSHOT_SPECS_BY_KEY["routing-budget:acp"], options
        return None

    if path in {
        "/api/telemetry/v1/tasks",
        "/api/telemetry/v1/capacity",
        "/api/telemetry/v1/servers",
        "/api/telemetry/v1/process-report",
    }:
        if path in {"/api/telemetry/v1/tasks", "/api/telemetry/v1/capacity"}:
            if set(params) - {"hours"}:
                return None
            ok_h, hours = _single_param(params, "hours", str(_TELEMETRY_DEFAULT_HOURS))
            if not (ok_h and hours == str(_TELEMETRY_DEFAULT_HOURS)):
                return None
        elif params:
            return None
        base_map = {
            "/api/telemetry/v1/tasks": "telemetry:tasks",
            "/api/telemetry/v1/capacity": "telemetry:capacity",
            "/api/telemetry/v1/servers": "telemetry:servers",
            "/api/telemetry/v1/process-report": "telemetry:process-report",
        }
        return SNAPSHOT_SPECS_BY_KEY[f"{base_map[path]}:{trust_suffix}"], {}

    if path == "/api/telemetry/v1/errors":
        if set(params) - {"view", "hours"}:
            return None
        ok_h, hours_raw = _single_param(params, "hours", str(_TELEMETRY_DEFAULT_HOURS))
        ok_v, view = _single_param(params, "view")
        if not (ok_h and ok_v and hours_raw is not None):
            return None
        try:
            hours_val = int(hours_raw)
        except ValueError:
            return None
        if hours_val not in TELEMETRY_ERRORS_HOURS:
            return None
        suffix = "" if hours_val == _TELEMETRY_DEFAULT_HOURS else f":{hours_val}h"
        if view is None:
            return SNAPSHOT_SPECS_BY_KEY[f"telemetry:errors{suffix}:{trust_suffix}"], {}
        if view == "monitor":
            return SNAPSHOT_SPECS_BY_KEY[f"telemetry:errors{suffix}:monitor:{trust_suffix}"], {}
        return None

    if path == "/api/orient":
        if set(params) == {"lean", "view", "cache_only"}:
            ok_l, l_raw = _single_param(params, "lean")
            ok_lb, lean = _bool_param(l_raw, False)
            ok_v, view = _single_param(params, "view")
            ok_c, c_raw = _single_param(params, "cache_only")
            ok_cb, cache_only = _bool_param(c_raw, False)
            if ok_l and ok_lb and lean and ok_v and view == "steering" and ok_c and ok_cb and cache_only:
                return SNAPSHOT_SPECS_BY_KEY["orient:steering"], {}
        allowed = {"lean", "view", "fresh", "cache_only", "session"}
        if set(params) - allowed:
            return None
        ok_l, l_raw = _single_param(params, "lean")
        ok_lb, lean = _bool_param(l_raw, False)
        ok_f, f_raw = _single_param(params, "fresh")
        ok_fb, fresh = _bool_param(f_raw, False)
        ok_c, c_raw = _single_param(params, "cache_only")
        ok_cb, cache_only = _bool_param(c_raw, False)
        ok_v, view = _single_param(params, "view", "default")
        ok_s, _session = _single_param(params, "session")
        if not (ok_l and ok_lb and ok_f and ok_fb and ok_c and ok_cb and ok_v and ok_s):
            return None
        if fresh or cache_only or view != "default":
            return None
        spec_key = "orient:lean" if lean else "orient:full"
        return SNAPSHOT_SPECS_BY_KEY[spec_key], {"orient_lean": lean}

    return None


# --- Dynamic aging & HTTP response construction ------------------------------------------------


def _true_age_s(record: SnapshotRecord, now: float) -> float:
    anchor = record.collected_at
    if record.observed_at is not None:
        anchor = min(anchor, record.observed_at)
    return max(0.0, now - anchor)


def _etag_matches(request: Request, etag: str) -> bool:
    inm = request.headers.get("if-none-match")
    if not inm:
        return False
    for token in inm.split(","):
        cleaned = token.strip()
        if cleaned == "*" or cleaned == etag or cleaned.removeprefix("W/") == etag:
            return True
    return False


def _sample_age(stamp: object, now: float) -> float | None:
    value = panel_values.timestamp(stamp)
    source = datetime.fromisoformat(value) if value else None
    if source is None or source.tzinfo is None or source.timestamp() > now:
        return None
    return now - source.timestamp()


def _age_stored_accounts(budget: dict[str, Any], *, now: float, expired: bool) -> None:
    """Age each bound sample by its own clock, independent of the collector's task scan."""
    from lu_machinery.api import claude_account_usage, subscriptions  # noqa: PLC0415  # lazy-ok: import cycle

    ttl = claude_account_usage._codexbar_cache_ttl_s()
    rows = panel_values.mapping(budget.get("claude_accounts"))
    for key, row in rows.items():
        if not isinstance(row, dict) or row.get("status") not in ("ok", "stale"):
            continue
        elapsed = _sample_age(row.get("updated"), now)
        age = panel_values.number(row.get("age_s"))
        if elapsed is None or age is None or age < 0:
            row.update(status="unknown", stale=True, age_s=None, reason_code="bad_timestamp")
        else:
            age = max(age, elapsed)
            row["age_s"] = round(age, 1)
            if not expired and age < ttl and row["status"] == "ok" and row.get("stale") is False:
                continue
            row.update(status="stale", stale=True, reason_code=row.get("reason_code") or "expired")
        if key == f"claude:{budget.get('preferred_claude_account')}":
            budget.update(preferred_claude_account=None, preferred_claude_account_reason="budget_stale")

    # The collector can sample these projections at different instants. A matching
    # row can veto freshness, but never supplies another observation's clock.
    def age_copy(copy: dict[str, Any], stamp: object, row: dict[str, Any]) -> bool:
        """Update the displayed age and report whether this copy must be stale."""
        age = _sample_age(stamp, now)
        prior = panel_values.number(copy.get("age_s", 0))
        copy["age_s"] = round(age, 1) if age is not None else None
        if expired or age is None or age >= ttl or prior is None or not 0 <= prior < ttl:
            return True
        same_sample = panel_values.timestamp(stamp) == panel_values.timestamp(row.get("updated"))
        return same_sample and (row.get("status") != "ok" or row.get("stale") is not False)

    host = panel_values.mapping(rows.get(claude_account_usage.row_key(claude_account_usage.DEFAULT_CLAUDE_ACCOUNT)))
    lane = panel_values.mapping(panel_values.mapping(budget.get("agents")).get("claude"))
    probe = panel_values.mapping(lane.get("codexbar"))
    diagnostics = panel_values.mapping(budget.get("diagnostics"))
    freshness = panel_values.mapping(diagnostics.get("codexbar_freshness"))
    stale_sources = panel_values.mapping(diagnostics.get("codexbar_stale_sources"))
    if probe.get("freshness") in ("fresh", "stale_last_good", "stale") or lane.get("freshness") == "fresh":
        stale = age_copy(probe, probe.get("fetched_at"), host)
        lane_age = panel_values.number(lane.get("age_s", 0))
        lane["age_s"] = probe["age_s"]
        if (
            stale or probe.get("freshness") != "fresh" or probe.get("stale") is not False
            or lane.get("freshness", "fresh") != "fresh" or lane.get("stale", False) is not False
            or lane_age is None or not 0 <= lane_age < ttl
            or freshness.get("claude", "fresh") != "fresh" or "claude" in stale_sources
        ):
            probe.update(freshness="stale_last_good", stale=True)
            lane["freshness"] = "stale_last_good"
            if "stale" in lane:
                lane["stale"] = True
            if "claude" in freshness:
                freshness["claude"] = "stale_last_good"
            if "claude" in freshness or "claude" in stale_sources:
                diagnostics["codexbar_stale_sources"] = {**stale_sources, "claude": probe["age_s"]}
    subs = panel_values.mapping(budget.get("subscriptions"))
    for provider in panel_values.rows(subs.get("providers"), 16):
        if provider.get("provider") != "claude":
            continue
        for item in panel_values.rows(provider.get("accounts"), 16):
            name = panel_values.choice(item.get("account"), subscriptions.POOL_IDS)
            row = panel_values.mapping(rows.get(subscriptions.POOL_IDS[name])) if name else {}
            reading = panel_values.mapping(item.get("reading"))
            if reading.get("status") in ("fresh", "stale"):
                if age_copy(reading, reading.get("read_at"), row) or reading.get("stale", False) is not False:
                    reading["status"] = "stale"
                if "stale" in reading:
                    reading["stale"] = reading["status"] == "stale"


def _withdraw_stale_routing_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail closed on a routing-budget snapshot older than ``ROUTING_BUDGET_MAX_AGE_S``.

    Mirrors ``state_router._withdraw_routing_authorization`` without importing
    the state router so ``snapshot_store`` stays an acyclic leaf module.
    """
    recommendation = payload.get("recommendation")
    if isinstance(recommendation, dict):
        recommendation = dict(recommendation)
        recommendation["primary_agent_for_code"] = None
        warnings = list(recommendation.get("warnings") or [])
        note = "snapshot older than the stale threshold; recommendation withdrawn"
        if note not in warnings:
            warnings.append(note)
        recommendation["warnings"] = warnings
        recommendation["rationale"] = "Snapshot is past the stale threshold and cannot authorize a lane."
        payload["recommendation"] = recommendation
    agents = payload.get("agents")
    if isinstance(agents, dict):
        rewritten: dict[str, Any] = {}
        for lane, info in agents.items():
            if not isinstance(info, dict):
                rewritten[str(lane)] = info
                continue
            updated = dict(info)
            if "eligible" in updated:
                updated["eligible"] = False
            if "status" in updated:
                updated["status"] = "unknown"
            health = updated.get("health")
            if isinstance(health, dict) and "eligible" in health:
                health = dict(health)
                health["eligible"] = False
                updated["health"] = health
            rewritten[str(lane)] = updated
        payload["agents"] = rewritten
    if isinstance(payload.get("ranked_by_headroom"), list):
        payload["ranked_by_headroom"] = []
    if isinstance(payload.get("pools"), dict):
        # Lazy: readers that never serve a budget stay light.
        from lu_machinery.api import subscriptions  # noqa: PLC0415

        no_forecast = subscriptions._headroom("unknown", "stale")
        payload["pools"] = {
            pool: {
                **panel_values.mapping(row),
                "status": "unknown",
                "stale": True,
                "target_verdict": "unknown",
                "spend_allowed": False,
                "used_pct": None,
                "required_burn_pct_per_hour": None,
                "credit_balance": None,
                "extra_workers": None,
                "unspent_headroom": no_forecast,
                "projected_left_at_target_pct": None,
                "burn_pct_per_hour": None,
            }
            for pool, row in payload["pools"].items()
        }
    if payload.get("preferred_claude_account") is not None:
        payload["preferred_claude_account"] = None
    if "preferred_claude_account_reason" in payload:
        payload["preferred_claude_account_reason"] = "budget_stale"
    return payload


def _forecast_over(now: float, read_at: object, reset: object, deadline: object) -> str | None:
    """Why a stored forecast no longer holds: its reading is too old, or the time it runs to has passed."""
    from lu_machinery.api import subscriptions  # noqa: PLC0415  # lazy-ok: readers that never serve a budget stay light

    if _sample_age(reset, now) is not None:  # only a time in the past has an age
        return "reset_passed"
    age = _sample_age(read_at, now)
    too_old = age is not None and age > subscriptions.STALE_AFTER_S
    return "stale" if too_old or _sample_age(deadline, now) is not None else None


def _age_stored_pace(data: dict[str, Any], now: float) -> bool:
    """Withdraw the forecasts of a current pace copy that no longer hold; whether there was one."""
    from lu_machinery.api import subscriptions  # noqa: PLC0415  # lazy-ok: readers that never serve a budget stay light

    changed = False
    for row in panel_values.rows(data.get("accounts"), 32):
        read_at = panel_values.mapping(row.get("reading")).get("read_at")
        # An older Monitor's row has no sentence: its projection comes from the whole week, not from a measured speed.
        reason = (_forecast_over(now, read_at, row.get("resets_at"), row.get("deadline_at"))
                  or (None if "forecast" in row else "recent_use_unknown"))
        if reason is not None:
            changed = True
            row.update(verdict="unknown", verdict_label="unknown", word="unknown", word_kind="unknown", projected_expire_pct=None,
                       required_burn_pp_per_h=None, held_by_line=False, full_speed=False,
                       status="unknown", status_reason="stale_reading" if reason == "stale" else reason, exhausted=False,
                       burn_pp_per_h=None, affordable_pp_per_h=None, headroom_pp_per_h=None, headroom_workers=None,
                       projected_at_reset_pct=None, projected_unused_pct=None, runs_out_at=None, runs_out_before_reset_s=None,
                       forecast=subscriptions._headroom("unknown", reason)["text"])
    return changed


def _age_stored_forecasts(budget: dict[str, Any], now: float) -> None:
    """Withdraw a pool's forecast that no longer holds, or that an older Monitor stored."""
    from lu_machinery.api import subscriptions  # noqa: PLC0415  # lazy-ok: readers that never serve a budget stay light

    for row in panel_values.mapping(budget.get("pools")).values():
        if not isinstance(row, dict) or "unspent_headroom" not in row:
            continue
        by_plan = panel_values.mapping(row["unspent_headroom"]).get("ends_with") == "plan"
        reason = _forecast_over(now, row.get("meter_read_at"), row.get("weekly_resets_at"),
                                row.get("drain_deadline_at") if by_plan else None)
        if reason is not None:
            row["unspent_headroom"] = subscriptions._headroom("unknown", reason)
            row.update(burn_pct_per_hour=None, projected_left_at_target_pct=None)
        else:
            row["unspent_headroom"] = subscriptions.public_forecast(row["unspent_headroom"])
        why = row["unspent_headroom"]["reason"]
        if why in ("stale", "reset_passed", "recent_use_unknown"):
            row.update(runs_out_at=None, runs_out_in_s=None)
            if str(row.get("pace_reason")).startswith("runs_out_before"):
                row["pace_reason"] = "too_early_in_window" if why == "recent_use_unknown" else "stale_reading"


def _copy_forecasts_to_accounts(budget: dict[str, Any]) -> None:
    """Give the account rows beside the pools the pools' forecasts, so one answer never holds two."""
    from lu_machinery.api import subscriptions  # noqa: PLC0415  # lazy-ok: readers that never serve a budget stay light

    pools = panel_values.mapping(budget.get("pools"))
    for provider in panel_values.rows(panel_values.mapping(budget.get("subscriptions")).get("providers"), 16):
        for account in panel_values.rows(provider.get("accounts"), 16):
            if "unspent_headroom" in account:
                pool = panel_values.mapping(pools.get(subscriptions.POOL_IDS.get(str(account.get("account")), "")))
                account["unspent_headroom"] = subscriptions.public_forecast(pool.get("unspent_headroom"))


def _load_json_dict(body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json_depth.loads(body, max_depth=512)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _github_url_confirmed(url: object, public_slugs: set[str]) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    parts = [part for part in parsed.path.split("/") if part]
    return (
        parsed.scheme.lower() in {"http", "https"}
        and (parsed.hostname or "").lower() == "github.com"
        and len(parts) >= 2
        and f"{parts[0]}/{parts[1]}".lower() in public_slugs
    )


def _withhold_unconfirmed_new_journal(brief: dict[str, Any], confirmed: PublicPairs) -> bool:
    """Drop ``new_since_yesterday`` journal rows whose repository or GitHub link is not currently confirmed public."""
    section = brief.get("new_since_yesterday")
    if not isinstance(section, dict) or not isinstance(items := section.get("items"), list):
        return False
    public_keys = {key for key, _slug in confirmed}
    public_slugs = {slug.lower() for _key, slug in confirmed}
    kept: list[Any] = []
    removed = 0
    for item in items:
        if not isinstance(item, dict) or item.get("kind") != "journal":
            kept.append(item)
            continue
        repo = item.get("repository")
        repo_ok = repo is None or (isinstance(repo, str) and repo in public_keys)
        if repo_ok and _github_url_confirmed(item.get("url"), public_slugs):
            kept.append(item)
        else:
            removed += 1
    if not removed:
        return False
    orig_journal = sum(1 for row in items if isinstance(row, dict) and row.get("kind") == "journal")
    section["items"] = kept
    if isinstance(jt := section.get("journal_total"), int) and not isinstance(jt, bool):
        section["journal_total"] = max(0, jt - removed) if jt <= orig_journal else None
    if isinstance(tot := section.get("total"), int) and not isinstance(tot, bool):
        section["total"] = max(0, tot - removed) if tot <= len(items) else None
    return True


def _withhold_unconfirmed_blocked_prs(brief: dict[str, Any], confirmed: PublicPairs) -> bool:
    """Drop PR/issue rows in stored ``blocked`` (including legacy ``home_repairs``) and ``delivered`` when confirmation lapses."""
    public_keys = {key for key, _slug in confirmed}
    public_slugs = {slug.lower() for _key, slug in confirmed}
    changed = False
    for sec_name, list_key, kinds in (
        ("blocked", "items", {"pull_request", "issue"}),
        ("blocked", "home_repairs", {"pull_request", "issue"}),
        ("delivered", "items", {"pr"}),
    ):
        sec = brief.get(sec_name)
        if not isinstance(sec, dict) or not isinstance(rows := sec.get(list_key), list):
            continue
        kept: list[Any] = []
        removed = 0
        for row in rows:
            if not isinstance(row, dict) or row.get("kind") not in kinds:
                kept.append(row)
                continue
            repo = row.get("repository")
            repo_ok = repo is None or (isinstance(repo, str) and repo in public_keys)
            if repo_ok and _github_url_confirmed(row.get("url"), public_slugs):
                kept.append(row)
            else:
                removed += 1
        if removed:
            sec[list_key] = kept
            changed = True
    return changed


def _withhold_unconfirmed_titles(brief: dict[str, Any], confirmed: PublicPairs) -> bool:
    """Drop the titles, project names, progress, results, unallowed areas, unconfirmed PRs/journal rows and alert
    repository subjects of a stored brief that ``confirmed``, GitHub's latest decision, no longer covers.

    True when any entry was masked.
    """
    from lu_machinery.api import ops_router, orient_steering  # noqa: PLC0415  # lazy-ok: other readers stay light

    sections = [section for name in ("running", "ended", "cloud") if isinstance(section := brief.get(name), dict)]
    public = {key for key, _slug in confirmed}
    public_areas = orient_steering._public_area_names()
    dropped = False
    for item in (row for section in sections for row in section.get("items") or ()):
        repo = item.get("repository")
        is_private = item.get("private") is True
        repo_confirmed = isinstance(repo, str) and repo in public
        titled = item.get("title") is not None
        has_progress = item.get("progress") is not None
        has_results = bool(item.get("results"))
        if is_private:
            updates: dict[str, Any] = {}
            if titled:
                updates["title"] = None
                updates["title_withheld"] = bool(item.get("title_withheld"))
            if not repo_confirmed and (titled or has_progress or has_results or repo is not None):
                updates["title"] = None
                updates["title_withheld"] = bool(item.get("title_withheld"))
                updates["repository"] = None
                updates["project"] = None
            if has_progress and "progress" in item:
                updates["progress"] = None
            if has_results and "results" in item:
                updates["results"] = []
            if "area" in item and item["area"] is not None and item["area"] not in public_areas:
                updates["area"] = None
            if updates:
                item.update(updates)
                dropped = True
            continue
        if repo_confirmed:
            continue
        if titled or has_progress or has_results or repo is not None:
            updates = {
                "title": None,
                "title_withheld": titled or item.get("title_withheld"),
                "repository": None,
                "project": None,
            }
            if "progress" in item:
                updates["progress"] = None
            if "results" in item:
                updates["results"] = []
            item.update(updates)
            dropped = True
    return (
        dropped
        | ops_router.redact_unconfirmed_brief_alert_repos(brief, confirmed)
        | _withhold_unconfirmed_new_journal(brief, confirmed)
        | _withhold_unconfirmed_blocked_prs(brief, confirmed)
    )


def _apply_dynamic_aging(
    spec: SnapshotSpec,
    record: SnapshotRecord,
    age_s: float,
    options: Mapping[str, Any],
    now: float,
) -> tuple[bytes, str, bool]:
    """Return ``(body, etag, force_stale)`` after any contract-required aging."""
    slice_limit = options.get("slice_tasks_limit")
    if isinstance(slice_limit, int) and slice_limit < _DELEGATE_TASKS_SNAPSHOT_LIMIT:
        data = _load_json_dict(record.body)
        if data is not None and isinstance(data.get("tasks"), list):
            sliced = {"total": data.get("total"), "tasks": data["tasks"][:slice_limit]}
            body = json.dumps(sliced, separators=(",", ":")).encode("utf-8")
            return body, compute_etag(body), False

    if spec.aging_kind is None:
        return record.body, record.etag, False

    if spec.aging_kind == "routing_budget":
        expired = age_s > ROUTING_BUDGET_MAX_AGE_S
        data = _load_json_dict(record.body)
        if data is None:
            return record.body, record.etag, expired
        _age_stored_accounts(data, now=now, expired=expired or record.unavailable or age_s > record.stale_after_s)
        if expired:
            diag = dict(data["diagnostics"]) if isinstance(data.get("diagnostics"), dict) else {}
            diag["data_age_s"] = round(age_s, 1)
            diag["stale"] = True
            data["diagnostics"] = diag
            data = _withdraw_stale_routing_budget(data)
        else:
            _age_stored_forecasts(data, now)
        _copy_forecasts_to_accounts(data)
        # Lazy: readers that never serve a budget stay light.
        from lu_machinery.api import pool_burn_attribution  # noqa: PLC0415

        pool_burn_attribution.serve_rows(data, named=options.get("trusted") is True, now=now, expired=expired)
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), expired

    if spec.aging_kind == "monitor_brief":
        data = _load_json_dict(record.body)
        if data is None or not _withhold_unconfirmed_titles(data, options.get("confirmed_public") or frozenset()):
            return record.body, record.etag, False
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), False

    if spec.aging_kind == "alerts":
        from lu_machinery.api import ops_router  # noqa: PLC0415  # lazy-ok: other readers stay light

        data = _load_json_dict(record.body)
        if data is None or not ops_router.redact_unconfirmed_alert_repos(data, options.get("confirmed_public") or frozenset()):
            return record.body, record.etag, False
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), False

    if spec.aging_kind == "logins":
        from lu_machinery.api import account_logins  # noqa: PLC0415  # lazy-ok: other readers stay light

        data = _load_json_dict(record.body)
        if data is None or not account_logins.expire(data, datetime.fromtimestamp(now, UTC)):
            return record.body, record.etag, False
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), True

    if spec.aging_kind == "provider_limits":
        from lu_machinery.api import provider_limits  # noqa: PLC0415  # lazy-ok: other readers stay light

        data = _load_json_dict(record.body)
        if data is None:
            return record.body, record.etag, True
        withdrawn = provider_limits.expire(data, datetime.fromtimestamp(now, UTC))
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), withdrawn

    if spec.aging_kind == "pace":
        data = _load_json_dict(record.body)
        if data is None:
            return record.body, record.etag, age_s > spec.stale_after_s
        if age_s <= spec.stale_after_s:
            if not _age_stored_pace(data, now):
                return record.body, record.etag, False
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            return body, compute_etag(body), False
        data["age_s"] = round(age_s, 1)
        data["state"] = "stale"
        data["reason"] = "stale_reading"
        if isinstance(data.get("accounts"), list):
            withdrawn_accounts: list[dict[str, Any]] = []
            for item in data["accounts"]:
                if not isinstance(item, dict):
                    continue
                row = dict(item)
                row.update(
                    verdict="unknown",
                    verdict_label="unknown",
                    word="unknown",
                    word_kind="unknown",
                    announced_reset_at=None,
                    projected_expire_pct=None,
                    required_burn_pp_per_h=None,
                    held_by_line=False,
                    full_speed=False,
                    routing_held_reason=None,
                    reset_credits=None,
                    status="unknown",
                    status_reason="stale_reading",
                    exhausted=False,
                    used_pct=None,
                    target_used_pct=None,
                    burn_pp_per_h=None,
                    affordable_pp_per_h=None,
                    headroom_pp_per_h=None,
                    headroom_workers=None,
                    recent_burn_pp_per_h=None,
                    recent_avg_workers=None,
                    in_flight=None,
                    projected_at_reset_pct=None,
                    projected_unused_pct=None,
                    runs_out_at=None,
                    runs_out_before_reset_s=None,
                    forecast="no forecast: the reading is too old",
                    resets_at=None,
                    resets_in_s=None,
                    target_at=None,
                    deadline_at=None,
                    sign_in={"status": "unknown", "logged_in": None, "expires_at": None, "problem": False,
                             "reason": "stale_reading"},
                )
                fh = row.get("five_hour")
                if isinstance(fh, dict) and fh.get("status") != "none":
                    row["five_hour"] = {
                        "status": "unknown",
                        "used_pct": None,
                        "resets_at": None,
                        "resets_in_s": None,
                        "reset_passed": False,
                        "reason": "stale_reading",
                    }
                cl = row.get("credits_left")
                if isinstance(cl, dict) and cl.get("status") != "none":
                    row["credits_left"] = {
                        "status": "unknown",
                        "balance": None,
                        "unit": cl.get("unit") or "credits",
                        "reason": "stale_reading",
                    }
                rd = dict(row["reading"]) if isinstance(row.get("reading"), dict) else {}
                rd["status"] = "stale"
                rd["reason"] = "stale_reading"
                if isinstance(rd.get("age_s"), (int, float)):
                    rd["age_s"] = round(float(rd["age_s"]) + max(0.0, now - record.collected_at), 1)
                row["reading"] = rd
                withdrawn_accounts.append(row)
            data["accounts"] = withdrawn_accounts
        if isinstance(data.get("credit_pools"), list):
            withdrawn_credits: list[dict[str, Any]] = []
            for entry in data["credit_pools"]:
                if not isinstance(entry, dict):
                    continue
                cp = dict(entry)
                for fig_key in ("left", "spent"):
                    fig = cp.get(fig_key)
                    if isinstance(fig, dict):
                        aged_fig = dict(fig)
                        aged_fig["value"] = None
                        aged_fig["source"] = "unknown"
                        if isinstance(aged_fig.get("age_s"), (int, float)):
                            aged_fig["age_s"] = round(float(aged_fig["age_s"]) + max(0.0, now - record.collected_at), 1)
                        cp[fig_key] = aged_fig
                withdrawn_credits.append(cp)
            data["credit_pools"] = withdrawn_credits
        if isinstance(data.get("other_server_sign_ins"), list):
            data["other_server_sign_ins"] = [
                {
                    **item,
                    "sign_in": {
                        "status": "unknown",
                        "logged_in": None,
                        "expires_at": None,
                        "problem": False,
                        "reason": "stale_reading",
                    },
                }
                for item in data["other_server_sign_ins"]
                if isinstance(item, dict)
            ]
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), True

    if spec.aging_kind == "runtime_routing":
        if age_s <= spec.stale_after_s:
            return record.body, record.etag, False
        data = _load_json_dict(record.body)
        if data is not None and isinstance(data.get("recent"), dict):
            recent = dict(data["recent"])
            recent["age_s"] = round(age_s, 3)
            data["recent"] = recent
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            return body, compute_etag(body), True
        return record.body, record.etag, True

    if spec.aging_kind == "process_report":
        if age_s < spec.interval_s:
            return record.body, record.etag, False
        data = _load_json_dict(record.body)
        if data is not None and isinstance(data.get("freshness"), dict):
            freshness = dict(data["freshness"])
            freshness["report_stale"] = True
            data["freshness"] = freshness
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            return body, compute_etag(body), True
        return record.body, record.etag, True

    if spec.aging_kind == "milestones":
        stale = age_s > spec.stale_after_s
        has_status = b'"project_status"' in record.body
        data = _load_json_dict(record.body) if stale or has_status else None
        if data is None:
            return record.body, record.etag, stale
        expired = False
        if has_status:
            # Lazy: project_status imports this module for the snapshot bound.
            from lu_machinery.api import project_status  # noqa: PLC0415

            # Its readings keep their own clocks, so one can expire inside a current snapshot.
            data["project_status"], expired = project_status.expire(
                data.get("project_status"), datetime.fromtimestamp(now, UTC))
        if not stale and not expired:
            return record.body, record.etag, False
        if stale:
            data["age_seconds"] = round(age_s, 1)
            data["stale"] = True
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return body, compute_etag(body), stale

    if spec.aging_kind == "model_stats":
        data = _load_json_dict(record.body)
        if data is not None and "age_seconds" in data:
            data["age_seconds"] = round(age_s, 1)
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            return body, compute_etag(body), age_s > spec.stale_after_s
        return record.body, record.etag, age_s > spec.stale_after_s

    if spec.aging_kind == "orient":
        is_stale = age_s > spec.stale_after_s
        telemetry_opt = options.get("orient_telemetry")
        telemetry_enabled = False
        telemetry_payload: Any = None
        if isinstance(telemetry_opt, tuple) and len(telemetry_opt) == 2 and bool(telemetry_opt[0]):
            telemetry_enabled = True
            telemetry_payload = telemetry_opt[1]
        has_stray_telemetry = not telemetry_enabled and b'"_telemetry"' in record.body
        if not is_stale and not telemetry_enabled and not has_stray_telemetry:
            return record.body, record.etag, False
        data = _load_json_dict(record.body)
        if data is None:
            return record.body, record.etag, is_stale
        if is_stale and isinstance(data.get("meta"), dict):
            data["meta"] = {
                sec_key: ({**sec_meta, "stale": True} if isinstance(sec_meta, dict) else sec_meta)
                for sec_key, sec_meta in data["meta"].items()
            }
        if telemetry_enabled and telemetry_payload is not None:
            data["_telemetry"] = telemetry_payload
        else:
            data.pop("_telemetry", None)
        body = json_bytes(data)
        cap_fn = options.get("cap_lean_orient")
        if options.get("orient_lean") and telemetry_enabled and callable(cap_fn) and len(body) > PACKET_MAX_BYTES:
            data = cap_fn(data)
            body = json_bytes(data)
        return body, compute_etag(body), is_stale

    return record.body, record.etag, False


def build_warming_response(spec: SnapshotSpec, *, reason: str = "snapshot_not_ready") -> JSONResponse:
    """Immediate fail-closed response when the store has no servable snapshot for ``spec``."""
    if spec.warming_detail in {"routing budget warming", "AI account figures warming"}:
        content: dict[str, Any] = {"detail": spec.warming_detail}
    else:
        content = {
            "detail": spec.warming_detail,
            "status": "unavailable",
            "availability": "unavailable",
            "reason": reason,
        }
    return JSONResponse(
        status_code=503,
        content=content,
        headers={
            **panel_values.snapshot_headers(None, spec.stale_after_s, unavailable=True),
            "Retry-After": str(_EMPTY_RETRY_AFTER_S),
            "X-Snapshot-Source": "store-empty",
        },
    )


def build_snapshot_response(
    request: Request,
    spec: SnapshotSpec,
    record: SnapshotRecord,
    *,
    options: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> Response:
    """Build the HTTP response from a persisted ``SnapshotRecord`` with true wall-clock age."""
    current = time.time() if now is None else now
    age_s = _true_age_s(record, current)
    if spec.visibility_gated and not visibility_is_current(record, age_s, now=current):
        return build_warming_response(spec, reason="visibility_unconfirmed")
    if spec.key == "releases:v1:p1" and age_s > min(spec.stale_after_s, record.stale_after_s):
        return build_warming_response(spec, reason="visibility_unconfirmed")
    if isinstance(coord_id := (options or {}).get("coordinator_detail_id"), str):
        data = _load_json_dict(record.body) or {}
        aliases, details = data.get("aliases"), data.get("details")
        detail = (details.get(coord_id) or (details.get(aliases[coord_id]) if isinstance(aliases, dict) and isinstance(aliases.get(coord_id), str) else None)) if isinstance(details, dict) else None
        if not isinstance(detail, dict):
            return JSONResponse(status_code=404, content={"detail": "coordinator not found"}, headers={"Cache-Control": "no-store", "X-Snapshot-Source": "store"})
        body, etag, force_stale = (raw := json.dumps(detail, separators=(",", ":")).encode("utf-8")), compute_etag(raw), False
    elif record.page_view is not None:
        projected = _load_json_dict(record.body) or {}
        if _PAGE_RECHECKED in record.headers:
            projected["collected_at"] = record.headers[_PAGE_RECHECKED]
        force_stale = not record.unavailable and age_s > record.stale_after_s
        projected.update(
            age_s=None if record.unavailable else round(age_s, 1),
            stale=force_stale,
            stale_after_s=record.stale_after_s,
        )
        body = json.dumps(projected, ensure_ascii=record.page_view != "list", separators=(",", ":")).encode()
        etag = compute_etag(body)
    elif isinstance(pl_list := (options or {}).get("page_life_list"), Mapping):
        from lu_machinery.api import page_life  # noqa: PLC0415  # lazy-ok: avoid import cycle

        data = _load_json_dict(record.body) or {}
        expired = not record.unavailable and age_s > record.stale_after_s
        if _PAGE_RECHECKED in record.headers:
            data["collected_at"] = record.headers[_PAGE_RECHECKED]
        projected = page_life.project_dashboard_list(
            data,
            kind=pl_list.get("kind"),
            missing=pl_list.get("missing"),
            age_s=None if record.unavailable else age_s,
            stale=expired,
            stale_after_s=record.stale_after_s,
        )
        body = json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag, force_stale = compute_etag(body), expired
    elif isinstance(pl_detail := (options or {}).get("page_life_detail"), Mapping):
        from lu_machinery.api import page_life  # noqa: PLC0415  # lazy-ok: avoid import cycle

        data = _load_json_dict(record.body) or {}
        expired = not record.unavailable and age_s > record.stale_after_s
        kind_str = str(pl_detail.get("kind") or "")
        slug_str = str(pl_detail.get("slug") or "")
        if f"{kind_str}/{slug_str}" in data.get("page_index", {}):
            # Listed, but the detail row is missing or damaged. Never serve a summary as proof.
            return build_warming_response(spec, reason="page_detail_unavailable")
        projected_detail = page_life.project_detail_response(
            data,
            kind=kind_str,
            slug=slug_str,
            age_s=None if record.unavailable else age_s,
            stale=expired,
            stale_after_s=record.stale_after_s,
            include_prompts=True,
        )
        if projected_detail is None:
            freshness = panel_values.snapshot_headers(
                None if record.unavailable else age_s,
                record.stale_after_s,
                unavailable=record.unavailable,
                stale=expired,
            )
            return JSONResponse(
                status_code=404,
                content={"detail": f"page not found: {kind_str}/{slug_str}"},
                headers={"Cache-Control": "no-store", "X-Snapshot-Source": "store", **freshness},
            )
        body = json.dumps(projected_detail, separators=(",", ":")).encode("utf-8")
        etag, force_stale = compute_etag(body), expired
    else:
        body, etag, force_stale = _apply_dynamic_aging(spec, record, age_s, options or {}, current)
        if isinstance(name := (options or {}).get("section"), str):
            section = (_load_json_dict(body) or {}).get(name)
            if not isinstance(section, dict):
                return build_warming_response(spec)
            body = json.dumps(section, separators=(",", ":")).encode("utf-8")
            etag = compute_etag(body)
            # One account without a fresh reading makes the whole answer stale, never empty.
            force_stale = force_stale or any(
                panel_values.mapping(account.get("reading")).get("status") != "fresh"
                for provider in panel_values.rows(section.get("providers"), 16)
                for account in panel_values.rows(provider.get("accounts"), 16)
                if not panel_values.mapping(account.get("plan")).get("ended") and account.get("watch_only") is not True)
    freshness = panel_values.snapshot_headers(
        None if record.unavailable else age_s,
        record.stale_after_s,
        unavailable=record.unavailable,
        stale=force_stale or (not record.unavailable and age_s > record.stale_after_s),
    )
    headers: dict[str, str] = {}
    for k, v in record.headers.items():
        lk = k.lower()
        if lk in {
            "content-length",
            "content-encoding",
            "content-type",
            "etag",
            "x-snapshot-age-s",
            "x-snapshot-stale-after-s",
            "x-snapshot-state",
            "x-snapshot-served-at",
            "x-request-duration-ms",
            VISIBILITY_DIGEST_HEADER,
            VISIBILITY_OBSERVED_AT_HEADER,
            _PAGE_RECHECKED,
        }:
            continue
        headers[k] = v
    headers.update(freshness)
    if spec.key == "milestones:monitor":
        headers["X-Snapshot-Served-At"] = panel_values.isoformat_z(datetime.fromtimestamp(current, UTC))
    headers["ETag"] = etag
    headers["X-Snapshot-Source"] = "store"

    if record.status_code == 200 and not record.unavailable and _etag_matches(request, etag):
        return Response(status_code=304, headers=headers)

    return Response(
        content=body,
        status_code=record.status_code,
        media_type=record.content_type,
        headers=headers,
    )


def get_snapshot_reader(ctx: MonitorContext) -> SnapshotStoreReader:
    """Context-scoped read-only snapshot store reader (closed automatically on app exit)."""
    reader: SnapshotStoreReader = ctx.runtime.get_or_create_resource(
        "monitor-snapshot-reader",
        lambda: SnapshotStoreReader(snapshot_db_path(ctx)),
    )
    return reader


@dataclass(frozen=True)
class _SnapshotRouteLabel:
    """Minimal route stand-in so ``resilience.route_template`` records the exact path label."""

    path: str


async def _resolve_orient_session_telemetry(request: Request) -> tuple[bool, dict[str, Any] | None]:
    """Compute only the session-dependent ``_telemetry`` block on the request path."""
    if not telemetry_response.telemetry_footer_enabled():
        return False, None
    session_id = telemetry_response.session_id_from_request(request)
    payload = await asyncio.to_thread(telemetry_response.build_telemetry_payload, session_id)
    return True, payload


def _page_response(
    reader: SnapshotStoreReader, request: Request, spec: SnapshotSpec, options: Mapping[str, Any],
) -> Response:
    """Only after the local-only guard. Keep even legacy and filtered projections off the event loop."""
    if detail := options.get("page_life_detail"):
        record = reader.read_page_view(f"{detail['kind']}/{detail['slug']}")
    elif any(options["page_life_list"].values()):
        record = reader.read_snapshot(spec.key)
    else:
        record = reader.read_page_view("list")
    if record is None:
        return build_warming_response(spec)
    if record.content_type == "application/json" or record.content_type.endswith("+json"):
        request.state.snapshot_json_prevalidated = True
    return build_snapshot_response(request, spec, record, options=options)


class SnapshotServeMiddleware:
    """Innermost ASGI middleware serving snapshotted GET routes from the SQLite WAL store.

    Runs inside ``MonitorResponseHeadersMiddleware``, ``PrometheusMetricsMiddleware``,
    ``opsec_path_sanitizer_middleware``, ``resilience_middleware``,
    ``MonitorBrowserRequestMiddleware`` and ``MonitorRequestBodyLimitMiddleware`` so
    every security, OPSEC, resilience and Prometheus contract stays identical.
    Non-snapshotted methods, paths or query variants fall straight through to FastAPI.
    Never mutates shared module-level routers, so snapshot and legacy apps can coexist
    in one process.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        ctx: MonitorContext,
        local_access_refusal: Callable[[Request], str | None],
        local_refusal_response: Callable[[Request], JSONResponse | None],
        cap_lean_orient: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.app = app
        self._ctx = ctx
        self._local_access_refusal = local_access_refusal
        self._local_refusal_response = local_refusal_response
        self._cap_lean_orient = cap_lean_orient

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "GET":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if (
            path not in SNAPSHOTTED_PATHS
            and not path.startswith(_COORDINATOR_DETAIL_PREFIX)
            and not path.startswith(_PAGE_LIFE_DETAIL_PREFIX)
        ):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        is_trusted = self._local_access_refusal(request) is None
        matched = resolve_request_snapshot(request, is_trusted=is_trusted)
        if matched is None:
            # Unknown or repeated parameters must never fall through to a local-only cache.
            if not is_trusted and request.url.path in _AUDIENCE_PATHS:
                current = get_snapshot_reader(self._ctx).current_visibility
                proof = await asyncio.to_thread(current)
                denied = JSONResponse({"reason": "visibility_unconfirmed"}, status_code=503)
                if proof is None:
                    await denied(scope, receive, send)
                    return
                revoked = False

                async def checked_send(message: Message) -> None:
                    nonlocal revoked
                    # A filtered task scan or token computation can outlive its proof.
                    if message["type"] == "http.response.start" and not proof.matches(await asyncio.to_thread(current)):
                        revoked = True
                        await denied(scope, receive, send)
                    if not revoked:
                        await send(message)

                with telemetry_reader.public_visibility(proof.confirmed):
                    await self.app(scope, receive, checked_send)
                return
            await self.app(scope, receive, send)
            return
        spec, options = matched
        scope["route"] = _SnapshotRouteLabel(
            "/api/session-streams/v1/coordinators/{coordinator_id}" if "coordinator_detail_id" in options
            else "/api/state/page/v1/{kind}/{slug}" if "page_life_detail" in options
            else request.url.path if "section" in options
            else spec.path
        )
        if spec.scope == "local_only" or options.get("local_refresh"):
            refusal = self._local_refusal_response(request)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        reader = get_snapshot_reader(self._ctx)
        if spec.key == _PAGES_KEY:
            response = await asyncio.to_thread(_page_response, reader, request, spec, options)
            await response(scope, receive, send)
            return
        record = reader.read_snapshot(spec.key)
        if record is None:
            response = build_warming_response(
                spec, reason="visibility_unconfirmed" if spec.visibility_gated and spec.path in _AUDIENCE_PATHS
                else "snapshot_not_ready",
            )
        else:
            extra_options = {**options, "trusted": is_trusted}
            if spec.aging_kind in {"monitor_brief", "alerts"}:
                decided = reader.current_visibility()  # None: GitHub confirms nothing now, so unconfirmed names are withheld
                extra_options["confirmed_public"] = decided.confirmed if decided is not None else frozenset()
            injected_telemetry = False
            if spec.aging_kind == "orient":
                orient_telemetry = await _resolve_orient_session_telemetry(request)
                extra_options["orient_telemetry"] = orient_telemetry
                if self._cap_lean_orient is not None:
                    extra_options["cap_lean_orient"] = self._cap_lean_orient
                injected_telemetry = orient_telemetry[0] and orient_telemetry[1] is not None
            if (
                not injected_telemetry
                and (record.content_type == "application/json" or record.content_type.endswith("+json"))
            ):
                request.state.snapshot_json_prevalidated = True
            response = build_snapshot_response(request, spec, record, options=extra_options)
        await response(scope, receive, send)


def parse_observed_at_epoch(payload: object) -> float | None:
    """Extract the oldest valid observation timestamp from a JSON payload when present."""
    if not isinstance(payload, Mapping):
        return None
    for field_name in ("observed_at", "as_of", "computed_at", "generated_at"):
        raw = payload.get(field_name)
        parsed = panel_values.parse_iso_datetime(raw) if isinstance(raw, str) else None
        if parsed is not None:
            return parsed.astimezone(UTC).timestamp()
    recent = payload.get("recent")
    if isinstance(recent, Mapping):
        raw = recent.get("as_of")
        parsed = panel_values.parse_iso_datetime(raw) if isinstance(raw, str) else None
        if parsed is not None:
            return parsed.astimezone(UTC).timestamp()
    return None
