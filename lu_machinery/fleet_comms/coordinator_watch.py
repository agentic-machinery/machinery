"""Deterministic coordinator reporting, routine mail triage, and owned PR/CI watching (#2953).

Reuses existing Fleet Comms authority, the registered stream roster, coordinator reporting
policy, and ``seat_wait`` routine-mail rules. Makes zero model calls and holds zero approval
or merge authority: it observes authoritative state, synthesizes ``coordinator-report.v1``
status reports, files typed routine mail via the canonical ``lu-driver-state`` wrapper, and
delivers at most one deduplicated wake to the current eligible coordinator on a genuine
blocking exception, gate change, or telemetry outage.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import sqlite3
import stat
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import store as task_store
from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
from lu_machinery.fleet_comms.authority import (
    DURABLE_CTO_RECIPIENT,
    RECIPIENT_NOT_REGISTERED_REASON,
    RECIPIENT_SETTLED_REASON,
    AuthorityService,
    AuthorityServiceError,
    pending_delivery_snapshot,
)
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root
from lu_machinery.fleet_comms.seat_wait import (
    ClockFn,
    JournalWriter,
    SeatWaitConfig,
    UtcNowFn,
    WorkerWatcherError,
    _read_strict_task_file,
    _utc_now,
    default_journal_writer,
    sweep_routine_mail,
)
from lu_machinery.orchestration import task_record_store
from lu_machinery.orchestration.dispatch_admission import WRITE_CAPABLE_MODES, orchestrator_stream
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.secret_redactor import redact_text
from lu_machinery.session_streams.db import SessionStreamDatabase, default_database_path
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS, SessionStreamStore

WATCH_SCHEMA_VERSION = "coordinator-watch.v1"
REPORT_SCHEMA_VERSION = "coordinator-report.v1"
WAKE_SCHEMA_VERSION = "coordinator-wake.v1"
WATCHER_SENDER = "coordinator-watch"
DEFAULT_CADENCE_SECONDS = 3600.0
DEFAULT_STALE_AFTER_SECONDS = 180.0
DEFAULT_WINDOW_SECONDS = 86400.0
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
_STATE_DIRNAME = "coordinator_watch_state"
_MAX_EMITTED_HISTORY = 2000
_REPORT_MAX_LEN = 320

# Match session_streams_router._report_text exactly so deterministic reports always render in Monitor.
_TEXT_LINK_OR_PATH = re.compile(r"[/\\%@]|\b[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}\b")
_CONTROL_ID = re.compile(r"\b(?:[a-f0-9]{32,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b", re.IGNORECASE)
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_PR_REF = re.compile(r"^(?:([\w.-]+/[\w.-]+))?#([1-9][0-9]*)$", re.ASCII)
_FAILED_TASK_STATUSES = frozenset({"failed", "timeout", "rate_limited", "crashed", "no_deliverable"})
_BLOCKING_CI_STATES = frozenset({"failure", "error"})
_BLOCKING_REVIEW_STATES = frozenset({"failure", "error"})
_BLOCKING_QUEUE_STATES = frozenset({"unmergeable", "failed"})
_UNHEALTHY_RECIPIENT_REASONS = frozenset({RECIPIENT_NOT_REGISTERED_REASON, RECIPIENT_SETTLED_REASON})


@dataclass(frozen=True)
class RegisteredStream:
    """One registered coordination stream loaded from the canonical stream registry and policy."""

    anchor: str
    name: str
    milestone: str
    repository: str
    stream_ids: tuple[str, ...]
    silence_minutes: int = 60


@dataclass(frozen=True)
class PrTelemetrySnapshot:
    """Typed observation of Monitor PR/CI state; missing or stale telemetry is explicit, never green."""

    available: bool
    state: str  # "fresh" | "stale" | "lost" | "unknown"
    reason: str | None
    observed_at: str | None
    repositories: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class WatchEvent:
    """One deterministic wake-worthy event bound to a stream and stable deduplication key."""

    stream: str
    event_kind: str
    event_key: str
    summary: str
    pr_number: int | None = None
    repository: str | None = None
    task_id: str | None = None


LeaseLoader = Callable[[], list[dict[str, Any]] | None]
PrSnapshotLoader = Callable[[], PrTelemetrySnapshot]
RosterLoader = Callable[[], tuple[dict[str, RegisteredStream], bool, bool]]


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def sanitize_report_sentence(text: str) -> str:
    """Normalize plain-English report copy so Monitor's ``_report_text`` contract always accepts it."""
    if not text:
        return ""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text)
    cleaned = _CONTROL_ID.sub("id", cleaned)
    cleaned = _TEXT_LINK_OR_PATH.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _REPORT_MAX_LEN:
        cleaned = cleaned[: _REPORT_MAX_LEN - 1].rstrip() + "."
    if cleaned and (scan_text(cleaned) or redact_text(cleaned) != cleaned):
        return "Status updated; see Fleet journal."
    return cleaned


def load_registered_streams() -> tuple[dict[str, RegisteredStream], bool, bool]:
    """Load the registered stream roster and reporting policy from canonical config files."""
    raw_roster: dict[str, dict[str, Any]] = {}
    try:
        for repository in ("public", "machinery"):
            for name, epics in load_registry(repo=repository).items():
                if not epics:
                    continue
                display = name.replace("-", " ").capitalize()
                if name == "epics":
                    display = "Machinery epics" if repository == "machinery" else "Curriculum epics"
                raw_roster[f"epic:{epics[0]}"] = {
                    "name": display,
                    "milestone": display,
                    "repository": repository,
                    "stream_ids": tuple(f"epic:{epic}" for epic in epics),
                    "silence_minutes": 60,
                }
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return {}, False, False

    anchors = {stream_id: anchor for anchor, spec in raw_roster.items() for stream_id in spec["stream_ids"]}
    policy_available = True
    try:
        policy = load_config_data("coordinator_reporting.yaml")
        overrides: dict[str, dict[str, Any]] = {}
        for row in policy["streams"]:
            stream_id = f"epic:{row['epic']}"
            anchor = anchors[stream_id]
            name_text = sanitize_report_sentence(str(row["name"]))
            milestone_text = sanitize_report_sentence(str(row["milestone"]))
            if not name_text or not milestone_text or anchor in overrides:
                policy_available = False
                break
            silence_raw = row.get("silence_minutes", 60)
            silence = int(silence_raw) if isinstance(silence_raw, int) and not isinstance(silence_raw, bool) and silence_raw > 0 else 60
            overrides[anchor] = {
                "name": name_text,
                "milestone": milestone_text,
                "silence_minutes": silence,
            }
        if policy_available:
            for anchor, override in overrides.items():
                raw_roster[anchor] = {**raw_roster[anchor], **override}
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        policy_available = False

    streams = {
        anchor: RegisteredStream(
            anchor=anchor,
            name=str(spec["name"]),
            milestone=str(spec["milestone"]),
            repository=str(spec["repository"]),
            stream_ids=tuple(spec["stream_ids"]),
            silence_minutes=int(spec["silence_minutes"]),
        )
        for anchor, spec in sorted(raw_roster.items())
    }
    return streams, True, policy_available


def _load_leases_from_db(session_streams_db: Path | None) -> list[dict[str, Any]] | None:
    db_path = session_streams_db
    if db_path is None:
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            db_path = default_database_path()
    if db_path is None or not db_path.is_file():
        return None
    try:
        store = SessionStreamStore(SessionStreamDatabase(db_path))
        return store.list_remote_projections()
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None


def _monitor_base_url(monitor_url: str | None) -> str:
    raw = (monitor_url or os.environ.get("AB_MONITOR_URL") or "http://127.0.0.1:8765").strip().rstrip("/")
    if raw.endswith("/api"):
        raw = raw[: -len("/api")].rstrip("/")
    return raw


def fetch_pr_telemetry_from_monitor(
    monitor_url: str | None = None,
    *,
    timeout_seconds: float = 3.0,
) -> PrTelemetrySnapshot:
    """Read Monitor's ``/api/git/pull-requests`` snapshot fail-closed without mutating GitHub."""
    url = f"{_monitor_base_url(monitor_url)}/api/git/pull-requests"
    parsed_url = urlsplit(url)
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
        return PrTelemetrySnapshot(
            available=False,
            state="lost",
            reason="invalid_monitor_url",
            observed_at=None,
            repositories=(),
        )
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected
            header_state = (resp.headers.get("X-Snapshot-State") or "").strip().lower()
            body = resp.read().decode("utf-8")
        payload = json_depth.loads(body, max_depth=128)
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        ValueError,
        RecursionError,
        OSError,
    ) as exc:
        return PrTelemetrySnapshot(
            available=False,
            state="lost",
            reason=f"monitor_unreachable:{type(exc).__name__}",
            observed_at=None,
            repositories=(),
        )
    if not isinstance(payload, dict):
        return PrTelemetrySnapshot(
            available=False,
            state="lost",
            reason="pr_telemetry_non_object",
            observed_at=None,
            repositories=(),
        )
    observed_at = payload.get("observed_at") if isinstance(payload.get("observed_at"), str) else None
    repos_raw = payload.get("repositories")
    repos = tuple(r for r in repos_raw if isinstance(r, dict)) if isinstance(repos_raw, list) else ()
    if header_state == "stale":
        # Monitor sets X-Snapshot-State: stale when any one fleet repository failed to load even while
        # readable repositories are current. Keep readable repositories available for per-repo checks
        # when payload status is ok and at least one repository loaded; _evaluate_pr_telemetry still
        # rejects stale observed_at timestamps.
        if payload.get("status") == "ok" and any(r.get("status") == "ok" for r in repos):
            return PrTelemetrySnapshot(
                available=True,
                state="partial",
                reason="pr_telemetry_partial",
                observed_at=observed_at,
                repositories=repos,
            )
        return PrTelemetrySnapshot(
            available=False,
            state="stale",
            reason="pr_telemetry_stale",
            observed_at=observed_at,
            repositories=repos,
        )
    if header_state and header_state != "fresh":
        return PrTelemetrySnapshot(
            available=False,
            state="lost",
            reason=f"pr_telemetry_{header_state}",
            observed_at=observed_at,
            repositories=repos,
        )
    if payload.get("status") != "ok":
        return PrTelemetrySnapshot(
            available=False,
            state="lost",
            reason=str(payload.get("reason") or "pr_telemetry_unavailable"),
            observed_at=observed_at,
            repositories=repos,
        )
    return PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=observed_at,
        repositories=repos,
    )


def _evaluate_pr_telemetry(
    snapshot: PrTelemetrySnapshot,
    *,
    now: datetime,
    stale_after_seconds: float,
    prior_observed_at: str | None,
) -> tuple[PrTelemetrySnapshot, bool]:
    """Validate freshness and replay monotonicity; returns ``(effective_snapshot, is_replayed)``."""
    obs_dt = _parse_iso_utc(snapshot.observed_at)
    prior_dt = _parse_iso_utc(prior_observed_at)
    replayed = bool(obs_dt is not None and prior_dt is not None and obs_dt < prior_dt)
    if not snapshot.available:
        return snapshot, replayed
    if obs_dt is None:
        return (
            PrTelemetrySnapshot(
                available=False,
                state="stale",
                reason="pr_telemetry_missing_observed_at",
                observed_at=None,
                repositories=snapshot.repositories,
            ),
            replayed,
        )
    age_s = (now - obs_dt).total_seconds()
    if age_s > stale_after_seconds:
        return (
            PrTelemetrySnapshot(
                available=False,
                state="stale",
                reason="pr_telemetry_stale",
                observed_at=snapshot.observed_at,
                repositories=snapshot.repositories,
            ),
            replayed,
        )
    return snapshot, replayed


def _scan_relevant_hot_tasks(
    tasks_dir: Path,
    *,
    known_irrelevant: Mapping[str, tuple[int, int, int]],
) -> tuple[list[dict[str, Any]], dict[str, tuple[int, int, int]]]:
    """Scan hot task records outside any lock, caching unchanged non-coordinator/non-child files."""
    try:
        dir_stat = tasks_dir.stat()
    except FileNotFoundError as exc:
        raise WorkerWatcherError("task_store_missing") from exc
    except OSError as exc:
        raise WorkerWatcherError("task_store_io_error") from exc
    if not stat.S_ISDIR(dir_stat.st_mode):
        raise WorkerWatcherError("task_store_missing")

    relevant: list[dict[str, Any]] = []
    next_irrelevant: dict[str, tuple[int, int, int]] = {}
    try:
        with os.scandir(tasks_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".json") or name.endswith(task_record_store._DISPATCHER_SIDECAR_SUFFIXES):
                    continue
                try:
                    lst = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise WorkerWatcherError("task_store_io_error") from exc
                if stat.S_ISLNK(lst.st_mode):
                    try:
                        st = os.stat(entry.path)
                    except FileNotFoundError as exc:
                        raise WorkerWatcherError("task_record_corrupt") from exc
                    except OSError as exc:
                        raise WorkerWatcherError("task_store_io_error") from exc
                else:
                    st = lst
                if not stat.S_ISREG(st.st_mode):
                    raise WorkerWatcherError("task_record_corrupt")
                fp = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
                if known_irrelevant.get(name) == fp:
                    next_irrelevant[name] = fp
                    continue
                parsed, existed = _read_strict_task_file(Path(entry.path))
                if not existed:
                    continue
                if parsed is None:
                    next_irrelevant[name] = fp
                    continue
                is_relevant = bool(
                    "orchestrator" in parsed
                    or parsed.get("parent_task_id")
                    or parsed.get("parent_stream")
                    or parsed.get("status") in task_store.ACTIVE
                    or parsed.get("delivery_pr")
                    or parsed.get("delivery_prs")
                )
                if is_relevant:
                    relevant.append(parsed)
                else:
                    next_irrelevant[name] = fp
    except FileNotFoundError as exc:
        raise WorkerWatcherError("task_store_missing") from exc
    except OSError as exc:
        raise WorkerWatcherError("task_store_io_error") from exc
    return relevant, next_irrelevant


def _resolve_task_stream(
    task: Mapping[str, Any],
    by_identity: Mapping[tuple[str, str], Mapping[str, Any]],
) -> str | None:
    """Resolve the owning registered stream of a child task through its parent chain."""
    if "orchestrator" in task:
        return None
    curr: Mapping[str, Any] = task
    visited: set[tuple[str, str]] = set()
    tid, tn = task.get("task_id"), task.get("run_nonce")
    if isinstance(tid, str) and tid and isinstance(tn, str) and tn:
        visited.add((tid, tn))
    seen_streams: set[str] = set()
    for _ in range(8):
        parent_id = curr.get("parent_task_id")
        parent_stream = curr.get("parent_stream")
        if not parent_id:
            if isinstance(parent_stream, str) and parent_stream.startswith("epic:"):
                return parent_stream
            return None
        parent_nonce = curr.get("parent_run_nonce")
        if not isinstance(parent_id, str) or not parent_id:
            return None
        if isinstance(parent_stream, str) and parent_stream:
            seen_streams.add(parent_stream)
        parent: Mapping[str, Any] | None = None
        if isinstance(parent_nonce, str) and parent_nonce:
            key = (parent_id, parent_nonce)
            if key in visited:
                return None
            visited.add(key)
            parent = by_identity.get(key)
        else:
            matches = [rec for (rtid, _), rec in by_identity.items() if rtid == parent_id]
            if len(matches) == 1:
                parent = matches[0]
        if parent is None:
            if len(seen_streams) == 1:
                only = next(iter(seen_streams))
                return only if only.startswith("epic:") else None
            return None
        if "orchestrator" in parent:
            try:
                owner_stream = orchestrator_stream(dict(parent))
            except ValueError:
                return None
            if owner_stream and (not seen_streams or seen_streams == {owner_stream}):
                return owner_stream
            return None
        curr = parent
    return None


def _extract_pr_numbers(task: Mapping[str, Any]) -> list[int]:
    numbers: list[int] = []
    raw_refs = task.get("delivery_prs")
    candidates: list[Any]
    if isinstance(raw_refs, list) and raw_refs:
        candidates = raw_refs
    elif task.get("delivery_pr"):
        candidates = [task["delivery_pr"]]
    else:
        candidates = []
    for raw in candidates:
        if isinstance(raw, str):
            match = _PR_REF.fullmatch(raw.strip())
            if match:
                numbers.append(int(match.group(2)))
        elif type(raw) is int and raw > 0:
            numbers.append(raw)
    return sorted(set(numbers))


def _is_live_lease(lease: Mapping[str, Any], now: datetime) -> bool:
    expires = _parse_iso_utc(lease.get("expires_at"))
    return lease.get("state") == "active" and expires is not None and expires > now


def _recipient_standing_eligible(
    recipient: str,
    *,
    plane_root: Path,
    tasks_dir: Path | None = None,
) -> bool:
    """Confirm recipient is eligible (active task in ``tasks_dir`` or registered non-settled slot)."""
    if tasks_dir is not None:
        try:
            rec = task_store.read(recipient, missing_ok=True, tasks_root=tasks_dir)
        except (OSError, ValueError):
            rec = None
        if isinstance(rec, dict) and rec.get("task_id") == recipient:
            status = rec.get("status")
            if status in task_store.ACTIVE:
                return True
            if status in task_store.TERMINAL:
                return False
    snapshot = pending_delivery_snapshot(recipient, root=plane_root, limit=1)
    return snapshot.get("reason") not in _UNHEALTHY_RECIPIENT_REASONS


def _watch_state_path(plane_root: Path, tasks_dir: Path) -> Path:
    try:
        resolved_tasks = str(tasks_dir.resolve())
    except (OSError, RuntimeError) as exc:
        raise WorkerWatcherError("task_store_io_error") from exc
    tasks_digest = hashlib.sha256(resolved_tasks.encode("utf-8")).hexdigest()[:16]
    return plane_root / _STATE_DIRNAME / f"watch-{tasks_digest}.json"


class _WatchStateStore:
    """Atomic, short-lock durable state for report cadence, PR transitions, and wake dedup."""

    def __init__(self, state_path: Path, *, lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS) -> None:
        self._state_path = state_path
        self._lock_path = state_path.with_suffix(".lock")
        self._lock_timeout_s = max(0.01, float(lock_timeout_seconds))

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorkerWatcherError("watcher_state_io_error") from exc
        lock = FileLock(str(self._lock_path), timeout=self._lock_timeout_s)
        try:
            with lock:
                yield
        except FileLockTimeout as exc:
            raise WorkerWatcherError("watcher_lock_timeout") from exc
        except OSError as exc:
            raise WorkerWatcherError("watcher_state_io_error") from exc

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "version": 1,
            "reports": {},
            "owners": {},
            "pr_states": {},
            "emitted_wakes": {},
            "degraded_sources": {},
            "last_pr_observed_at": None,
            "irrelevant_task_fps": {},
        }

    def load(self) -> dict[str, Any]:
        with self._lock():
            if not self._state_path.exists():
                return self._empty_state()
            try:
                raw = self._state_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise WorkerWatcherError("watcher_state_io_error") from exc
            try:
                data = json_depth.loads(raw, max_depth=16)
            except (ValueError, RecursionError) as exc:
                raise WorkerWatcherError("watcher_state_malformed") from exc
            if not isinstance(data, dict) or data.get("version") != 1:
                raise WorkerWatcherError("watcher_state_malformed")
            state = self._empty_state()
            for dict_field in (
                "reports",
                "owners",
                "pr_states",
                "emitted_wakes",
                "degraded_sources",
                "irrelevant_task_fps",
            ):
                val = data.get(dict_field)
                if val is not None:
                    if not isinstance(val, dict):
                        raise WorkerWatcherError("watcher_state_malformed")
                    state[dict_field] = val
            last_obs = data.get("last_pr_observed_at")
            if last_obs is not None and not isinstance(last_obs, str):
                raise WorkerWatcherError("watcher_state_malformed")
            state["last_pr_observed_at"] = last_obs
            return state

    def save(self, state: dict[str, Any]) -> None:
        # Bound emitted_wakes history cleanly.
        emitted = state.get("emitted_wakes")
        if isinstance(emitted, dict) and len(emitted) > _MAX_EMITTED_HISTORY:
            ordered = sorted(
                emitted.items(),
                key=lambda item: str((item[1] or {}).get("emitted_at") or ""),
            )
            state["emitted_wakes"] = dict(ordered[-_MAX_EMITTED_HISTORY:])
        with self._lock():
            try:
                self._state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = self._state_path.with_name(f".{self._state_path.name}.{os.getpid()}.tmp")
                tmp_path.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
                os.replace(tmp_path, self._state_path)
            except OSError as exc:
                raise WorkerWatcherError("watcher_state_io_error") from exc


def build_coordinator_report(
    *,
    stream: RegisteredStream,
    owner_status: str,
    evidence_state: str,
    stale_sources: list[str],
    unknown_sources: list[str],
    landed_prs: list[int],
    active_children_count: int,
    open_prs: list[dict[str, Any]],
    blocking_events: list[WatchEvent],
    needs_cto_decision: str = "",
) -> dict[str, str]:
    """Deterministically synthesize a Monitor-compatible ``coordinator-report.v1`` JSON object."""
    if landed_prs:
        pr_list = ", ".join(f"PR #{num}" for num in sorted(set(landed_prs))[:6])
        extra = f" and {len(set(landed_prs)) - 6} more" if len(set(landed_prs)) > 6 else ""
        landed = sanitize_report_sentence(f"Merged {pr_list}{extra}.")
    else:
        landed = ""

    moving_parts: list[str] = []
    stuck_parts: list[str] = []

    if unknown_sources:
        label = ", ".join(sorted(set(unknown_sources)))
        moving_parts.append(f"Evidence unknown for {label}.")
        stuck_parts.append(f"Evidence unknown for {label}.")
    if stale_sources:
        label = ", ".join(sorted(set(stale_sources)))
        moving_parts.append(f"Evidence stale for {label}.")
        stuck_parts.append(f"Evidence stale for {label}.")

    if not unknown_sources and not stale_sources:
        if active_children_count > 0:
            worker_word = "worker" if active_children_count == 1 else "workers"
            pr_suffix = f"; {len(open_prs)} open PRs" if len(open_prs) > 1 else ("; 1 open PR" if open_prs else "")
            moving_parts.append(f"{active_children_count} active {worker_word}{pr_suffix}.")
        elif open_prs and not blocking_events:
            pr_nums = ", ".join(f"PR #{pr['number']}" for pr in open_prs[:4] if pr.get("number"))
            if pr_nums:
                moving_parts.append(f"Waiting on CI and review for {pr_nums}.")
            else:
                moving_parts.append(f"Waiting on {len(open_prs)} open PRs.")
        elif open_prs and blocking_events:
            moving_parts.append(f"Attention needed on {len(open_prs)} open PRs.")
        elif owner_status == "unavailable":
            moving_parts.append(f"No active coordinator turn for {stream.name}.")
        else:
            moving_parts.append("Quiet cycle; no active workers or open PRs.")

    for event in blocking_events:
        if event.event_kind != "telemetry_degraded":
            stuck_parts.append(event.summary)

    moving = sanitize_report_sentence(" ".join(moving_parts))
    stuck = sanitize_report_sentence(" ".join(dict.fromkeys(stuck_parts)))
    need = sanitize_report_sentence(needs_cto_decision) if needs_cto_decision else ""
    return {
        "schema": REPORT_SCHEMA_VERSION,
        "landed": landed,
        "moving": moving,
        "stuck": stuck,
        "need": need,
    }


def classify_pr_ci_events(
    *,
    stream_anchor: str,
    open_prs: list[dict[str, Any]],
    prior_pr_states: Mapping[str, Mapping[str, Any]],
) -> tuple[list[WatchEvent], dict[str, dict[str, Any]]]:
    """Classify owned open PRs into normal traffic (no wake) vs genuine blocking/gate events.

    Uses per-PR condition transition state with monotonic occurrence counters rather than
    relying on fields absent from Monitor's served ``/api/git/pull-requests`` payload:
    - An unchanged active failure keeps its occurrence ID across ``merge_state`` changes (no replay).
    - Clearing a condition and failing again increments the occurrence ID (new wake delivered).
    - Queue ejection stays active while the PR remains out of the queue until it re-enters or closes,
      so a failed publish on one cycle retries cleanly on the next healthy cycle.
    """
    events: list[WatchEvent] = []
    next_pr_states: dict[str, dict[str, Any]] = {}
    for pr in open_prs:
        number = pr.get("number")
        repo = str(pr.get("repository") or "")
        if type(number) is not int or number < 1 or not repo:
            continue
        pr_key = f"{repo.lower()}#{number}"
        draft = pr.get("draft") is True
        ci = pr.get("ci")
        review = pr.get("review")
        merge_state = pr.get("merge_state")
        queue = pr.get("queue") if isinstance(pr.get("queue"), dict) else None
        queue_state = str(queue.get("state") or "queued") if queue is not None else None

        prior = prior_pr_states.get(pr_key) or {}
        prior_in_queue = prior.get("in_queue") is True
        raw_prior_conds = prior.get("conditions")
        prior_conds: Mapping[str, Any] = raw_prior_conds if isinstance(raw_prior_conds, Mapping) else {}

        def _prior_cond(kind: str, conds: Mapping[str, Any] = prior_conds) -> tuple[bool, int]:
            entry = conds.get(kind)
            if isinstance(entry, Mapping):
                active = entry.get("active") is True
                occ_raw = entry.get("occurrence")
                occ = occ_raw if type(occ_raw) is int and occ_raw >= 0 else 0
                return active, occ
            return False, 0

        if draft:
            # Clear active states for drafts while preserving occurrence counters.
            cleared_conds = {
                kind: {"active": False, "occurrence": _prior_cond(kind)[1]}
                for kind in (
                    "pr_ci_failed",
                    "pr_review_failed",
                    "pr_merge_conflict",
                    "pr_gate_blocked",
                    "pr_queue_ejected",
                )
            }
            next_pr_states[pr_key] = {
                "in_queue": queue is not None and queue_state not in _BLOCKING_QUEUE_STATES,
                "queue_state": queue_state,
                "ci": ci,
                "review": review,
                "merge_state": merge_state,
                "conditions": cleared_conds,
            }
            continue

        prior_ejected_active, _ = _prior_cond("pr_queue_ejected")
        healthy_in_queue = queue is not None and queue_state not in _BLOCKING_QUEUE_STATES
        merge_state_unknown = merge_state in (None, "", "unknown")
        # None means indeterminate (carry prior active/occurrence forward without clearing or incrementing).
        condition_specs: tuple[tuple[str, bool | None, str], ...] = (
            ("pr_ci_failed", ci in _BLOCKING_CI_STATES, f"PR #{number} CI {ci}."),
            ("pr_review_failed", review in _BLOCKING_REVIEW_STATES, f"PR #{number} review gate {review}."),
            (
                "pr_merge_conflict",
                None if merge_state_unknown else (merge_state == "dirty"),
                f"PR #{number} has merge conflicts.",
            ),
            (
                "pr_gate_blocked",
                False
                if (ci != "success" or review != "success")
                else (None if merge_state_unknown else (merge_state == "blocked")),
                f"PR #{number} merge gate blocked despite green CI and review.",
            ),
            (
                "pr_queue_ejected",
                (queue is None and prior_in_queue)
                or (queue_state in _BLOCKING_QUEUE_STATES)
                or (prior_ejected_active and not healthy_in_queue),
                f"PR #{number} left or failed in the merge queue.",
            ),
        )

        next_conds: dict[str, dict[str, Any]] = {}
        for kind, state_val, summary in condition_specs:
            was_active, prev_occ = _prior_cond(kind)
            if state_val is None:
                # Transient unknown mergeability is missing evidence, not proof that a block cleared.
                next_conds[kind] = {"active": was_active, "occurrence": prev_occ}
            elif state_val:
                occ = prev_occ if (was_active and prev_occ >= 1) else (prev_occ + 1)
                next_conds[kind] = {"active": True, "occurrence": occ}
                events.append(
                    WatchEvent(
                        stream=stream_anchor,
                        event_kind=kind,
                        event_key=f"pr:{pr_key}:{kind}:occ{occ}",
                        summary=summary,
                        pr_number=number,
                        repository=repo,
                    )
                )
            else:
                next_conds[kind] = {"active": False, "occurrence": prev_occ}

        next_pr_states[pr_key] = {
            "in_queue": healthy_in_queue,
            "queue_state": queue_state,
            "ci": ci,
            "review": review,
            "merge_state": merge_state,
            "conditions": next_conds,
        }
    return events, next_pr_states


def _report_digest(stream_anchor: str, turn_key: str | None, report: Mapping[str, str]) -> str:
    payload = json.dumps(
        {"stream": stream_anchor, "turn": turn_key, "report": dict(report)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _publish_authority_message(
    *,
    plane_root: Path,
    sender: str,
    recipient: str,
    kind: str,
    body: str,
    correlation_id: str,
    idempotency_key: str,
    provenance: dict[str, str],
) -> tuple[str | None, str | None, str | None]:
    """Publish one idempotent message through Fleet Comms authority; returns ``(msg_id, deliv_id, error)``."""
    try:
        with AuthorityService(root=plane_root) as service:
            result = service.publish_message(
                sender=sender,
                body=body,
                recipients=(recipient,),
                kind=kind,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                provenance=provenance,
            )
            delivery_id = result.delivery_ids[0] if result.delivery_ids else None
            return result.message_id, delivery_id, None
    except (AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error) as exc:
        if isinstance(exc, AuthorityServiceError) and str(exc) == "idempotency_key_reused_with_different_payload":
            return None, None, "idempotency_key_conflict"
        return None, None, f"publish_failed:{type(exc).__name__}"


def run_coordinator_watch_cycle(
    *,
    root: Path | None = None,
    tasks_dir: Path | None = None,
    session_streams_db: Path | None = None,
    monitor_url: str | None = None,
    fallback_recipient: str = DURABLE_CTO_RECIPIENT,
    extra_mail_recipients: tuple[str, ...] = (),
    apply: bool = False,
    publish_reports: bool = True,
    emit_wakes: bool = True,
    file_routine_mail: bool = True,
    cadence_seconds: float | None = None,
    stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    seat_wait_config: SeatWaitConfig | None = None,
    seat_worker_id: str | None = None,
    journal_writer: JournalWriter | None = None,
    roster_loader: RosterLoader | None = None,
    lease_loader: LeaseLoader | None = None,
    pr_snapshot_loader: PrSnapshotLoader | None = None,
    clock: ClockFn | None = None,
    utc_now: UtcNowFn | None = None,
) -> tuple[dict[str, Any], bool]:
    """Execute one deterministic coordinator watch cycle (zero model calls, no approval/merge writes).

    Returns ``(payload, ok)``. ``ok`` is False only when the plane root or watcher state itself
    cannot be verified; stream/telemetry degradation is explicitly labeled in the output so
    operators and coordinators observe stale or lost telemetry without hiding it.
    """
    try:
        plane_root = validate_plane_root(root) if root is not None else validate_plane_root(default_plane_root())
    except PlaneRootAnchorError as exc:
        return (
            {
                "schema_version": WATCH_SCHEMA_VERSION,
                "content_included": False,
                "applied": apply,
                "model_calls": 0,
                "ok": False,
                "reason": str(exc),
            },
            False,
        )

    resolved_tasks_dir = tasks_dir if tasks_dir is not None else default_tasks_dir()
    state_store = _WatchStateStore(
        _watch_state_path(plane_root, resolved_tasks_dir),
        lock_timeout_seconds=lock_timeout_seconds,
    )
    try:
        state = state_store.load()
    except WorkerWatcherError as exc:
        return (
            {
                "schema_version": WATCH_SCHEMA_VERSION,
                "content_included": False,
                "applied": apply,
                "model_calls": 0,
                "ok": False,
                "reason": exc.cause,
            },
            False,
        )

    resolved_journal_writer = default_journal_writer if journal_writer is None else journal_writer
    resolved_roster_loader = load_registered_streams if roster_loader is None else roster_loader
    resolved_clock = monotonic if clock is None else clock
    resolved_utc_now = _utc_now if utc_now is None else utc_now

    now = resolved_utc_now()
    now_iso = _iso_utc(now)
    cutoff = now - timedelta(seconds=max(60.0, window_seconds))

    streams, registry_available, policy_available = resolved_roster_loader()

    # Load authoritative leases.
    leases_raw = lease_loader() if lease_loader is not None else _load_leases_from_db(session_streams_db)
    leases_available = leases_raw is not None
    leases_by_stream: dict[str, dict[str, Any]] = {}
    for row in leases_raw or ():
        if isinstance(row, dict) and isinstance(row.get("stream_id"), str):
            leases_by_stream[row["stream_id"]] = row

    # Scan relevant hot tasks outside any state lock.
    raw_fps = state.get("irrelevant_task_fps") or {}
    known_irrelevant: dict[str, tuple[int, int, int]] = {}
    for name, vals in raw_fps.items():
        if (
            isinstance(name, str)
            and isinstance(vals, list)
            and len(vals) == 3
            and all(type(v) is int and v >= 0 for v in vals)
        ):
            known_irrelevant[name] = (vals[0], vals[1], vals[2])

    tasks_available = True
    tasks_reason: str | None = None
    relevant_tasks: list[dict[str, Any]] = []
    next_irrelevant: dict[str, tuple[int, int, int]] = dict(known_irrelevant)
    try:
        relevant_tasks, next_irrelevant = _scan_relevant_hot_tasks(
            resolved_tasks_dir,
            known_irrelevant=known_irrelevant,
        )
    except WorkerWatcherError as exc:
        tasks_available = False
        tasks_reason = exc.cause

    # Index tasks by (task_id, run_nonce) and by task_id for PR attribution.
    by_identity: dict[tuple[str, str], dict[str, Any]] = {}
    by_task_id: dict[str, list[dict[str, Any]]] = {}
    for rec in relevant_tasks:
        tid, nonce = rec.get("task_id"), rec.get("run_nonce")
        if isinstance(tid, str) and tid:
            by_task_id.setdefault(tid, []).append(rec)
            if isinstance(nonce, str) and nonce:
                by_identity[(tid, nonce)] = rec

    # Map every stream_id alias to its canonical anchor.
    stream_to_anchor = {sid: anchor for anchor, spec in streams.items() for sid in spec.stream_ids}

    # Attribute active children, landed PRs, and failed children to registered stream anchors.
    active_children_by_anchor: dict[str, list[dict[str, Any]]] = {anchor: [] for anchor in streams}
    landed_prs_by_anchor: dict[str, list[int]] = {anchor: [] for anchor in streams}
    failed_children_by_anchor: dict[str, list[dict[str, Any]]] = {anchor: [] for anchor in streams}
    if tasks_available:
        for rec in relevant_tasks:
            if "orchestrator" in rec:
                continue
            owner_stream = _resolve_task_stream(rec, by_identity)
            anchor = stream_to_anchor.get(owner_stream or "")
            if anchor is None:
                continue
            status = rec.get("status")
            if status in task_store.ACTIVE:
                active_children_by_anchor[anchor].append(rec)
                continue
            fin_dt = _parse_iso_utc(rec.get("finished_at")) or _parse_iso_utc(rec.get("started_at"))
            if fin_dt is not None and fin_dt < cutoff:
                continue
            if status == "done":
                merge_sha = rec.get("delivery_merge_sha")
                mode = rec.get("mode")
                if (
                    isinstance(merge_sha, str)
                    and _SHA40.fullmatch(merge_sha)
                    and mode != "read-only"
                    and (
                        (isinstance(mode, str) and mode in WRITE_CAPABLE_MODES)
                        or bool(rec.get("delivery_pr") or rec.get("delivery_prs"))
                    )
                ):
                    landed_prs_by_anchor[anchor].extend(_extract_pr_numbers(rec))
            elif status in _FAILED_TASK_STATUSES:
                failed_children_by_anchor[anchor].append(rec)

    # Load and validate PR/CI telemetry snapshot.
    raw_pr_snapshot = (
        pr_snapshot_loader()
        if pr_snapshot_loader is not None
        else fetch_pr_telemetry_from_monitor(monitor_url)
    )
    pr_snapshot, pr_replayed = _evaluate_pr_telemetry(
        raw_pr_snapshot,
        now=now,
        stale_after_seconds=stale_after_seconds,
        prior_observed_at=state.get("last_pr_observed_at"),
    )
    if pr_snapshot.available and pr_snapshot.observed_at and not pr_replayed:
        state["last_pr_observed_at"] = pr_snapshot.observed_at

    # Attribute open PRs to streams and detect per-repo PR read failures.
    open_prs_by_anchor: dict[str, list[dict[str, Any]]] = {anchor: [] for anchor in streams}
    unhealthy_repos: dict[str, str] = {}
    if pr_snapshot.available:
        for repo_row in pr_snapshot.repositories:
            repo_key = str(repo_row.get("key") or "")
            repo_slug = str(repo_row.get("repository") or "")
            if repo_row.get("status") != "ok":
                if repo_key:
                    unhealthy_repos[repo_key] = str(repo_row.get("reason") or "repo_pr_unavailable")
                continue
            for pr in repo_row.get("pull_requests") or ():
                if not isinstance(pr, dict):
                    continue
                task_ref = pr.get("task_reference")
                if not isinstance(task_ref, str) or not task_ref:
                    continue
                candidates = by_task_id.get(task_ref) or []
                matched_anchor: str | None = None
                for cand in candidates:
                    owner_stream = _resolve_task_stream(cand, by_identity)
                    if owner_stream and owner_stream in stream_to_anchor:
                        matched_anchor = stream_to_anchor[owner_stream]
                        break
                if matched_anchor is not None:
                    open_prs_by_anchor[matched_anchor].append({**pr, "repository": repo_slug, "repo_key": repo_key})

    # Determine stream owners, reports, and wake events.
    prior_owners: dict[str, str | None] = dict(state.get("owners") or {})
    prior_reports: dict[str, dict[str, Any]] = dict(state.get("reports") or {})
    prior_pr_states: dict[str, dict[str, Any]] = dict(state.get("pr_states") or {})
    emitted_wakes: dict[str, dict[str, Any]] = dict(state.get("emitted_wakes") or {})
    degraded_sources: dict[str, Any] = dict(state.get("degraded_sources") or {})

    next_owners: dict[str, str | None] = dict(prior_owners)
    next_pr_states: dict[str, dict[str, Any]] = dict(prior_pr_states)
    stream_summaries: list[dict[str, Any]] = []
    reports_published: list[dict[str, Any]] = []
    wakes_emitted: list[dict[str, Any]] = []
    errors: list[str] = []
    eligible_owner_recipients: list[str] = []
    stream_owners: dict[str, tuple[str, str | None]] = {}

    def _update_degraded_source(
        source_key: str,
        *,
        is_degraded: bool,
        deg_state: str,
        deg_reason: str,
    ) -> tuple[bool, int]:
        raw_entry = degraded_sources.get(source_key)
        was_active = False
        prev_occ = 0
        if isinstance(raw_entry, Mapping):
            was_active = raw_entry.get("active") is True
            occ_raw = raw_entry.get("occurrence")
            prev_occ = occ_raw if type(occ_raw) is int and occ_raw >= 0 else 0
        elif isinstance(raw_entry, str) and raw_entry:
            was_active = True
            prev_occ = 1
        if is_degraded:
            # Keep the same occurrence across one continuous outage even if its label flickers (lost/stale).
            occ = prev_occ if (was_active and prev_occ >= 1) else (prev_occ + 1)
            degraded_sources[source_key] = {
                "active": True,
                "state": deg_state,
                "reason": deg_reason,
                "occurrence": occ,
            }
            return True, occ
        if raw_entry is not None:
            degraded_sources[source_key] = {
                "active": False,
                "state": "ok",
                "reason": "",
                "occurrence": prev_occ,
            }
        return False, prev_occ

    def _emit_wake(
        *,
        stream_label: str,
        stream_name: str,
        target_recipient: str,
        owner_status_label: str,
        routed_to_fallback: bool,
        event: WatchEvent,
        affected_streams: list[str] | None = None,
    ) -> dict[str, Any] | None:
        dedupe_key = f"{event.event_key}@{target_recipient}"
        if dedupe_key in emitted_wakes:
            return None
        if not _recipient_standing_eligible(target_recipient, plane_root=plane_root, tasks_dir=resolved_tasks_dir):
            errors.append(f"{stream_label}:wake_recipient_ineligible:{target_recipient}")
            return None
        body_payload: dict[str, Any] = {
            "schema": WAKE_SCHEMA_VERSION,
            "stream": stream_label,
            "stream_name": stream_name,
            "event_kind": event.event_kind,
            "event_key": event.event_key,
            "owner_status": owner_status_label,
            "routed_to_fallback": routed_to_fallback,
            "summary": sanitize_report_sentence(event.summary),
            "authority": "advisory_wake_only",
        }
        if affected_streams is not None:
            body_payload["affected_streams"] = affected_streams
        wake_body = json.dumps(body_payload, sort_keys=True, separators=(",", ":"))
        wake_record: dict[str, Any] = {
            "stream": stream_label,
            "recipient": target_recipient,
            "owner_status": owner_status_label,
            "routed_to_fallback": routed_to_fallback,
            "event_kind": event.event_kind,
            "event_key": event.event_key,
            "summary": sanitize_report_sentence(event.summary),
            "delivered": False,
        }
        if affected_streams is not None:
            wake_record["affected_streams"] = affected_streams
        if apply and emit_wakes:
            idem_hash = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:24]
            msg_id, deliv_id, wake_err = _publish_authority_message(
                plane_root=plane_root,
                sender=WATCHER_SENDER,
                recipient=target_recipient,
                kind="request",
                body=wake_body,
                correlation_id=f"coordinator-watch:{stream_label}:{event.event_kind}",
                idempotency_key=f"coord-watch:{idem_hash}",
                provenance={"Source": WATCHER_SENDER, "Via": "deterministic-event-wake"},
            )
            if wake_err is not None:
                errors.append(f"{stream_label}:wake:{wake_err}")
                wake_record["error"] = wake_err
            else:
                wake_record["delivered"] = True
                wake_record["message_id"] = msg_id
                wake_record["delivery_id"] = deliv_id
                emitted_wakes[dedupe_key] = {
                    "emitted_at": now_iso,
                    "recipient": target_recipient,
                    "stream": stream_label,
                    "event_kind": event.event_kind,
                    "message_id": msg_id,
                }
        return wake_record

    for anchor, spec in streams.items():
        # Pick the best lease across all stream IDs belonging to this registered stream.
        lease_choices = [(sid, leases_by_stream.get(sid, {})) for sid in spec.stream_ids]
        active_sid, lease = max(
            lease_choices,
            key=lambda pair: (_is_live_lease(pair[1], now), str(pair[1].get("heartbeat_at") or "")),
        )
        live_lease = _is_live_lease(lease, now)
        is_turn = lease.get("holder_harness") == TURN_HOLDER_HARNESS
        turn_record: dict[str, Any] | None = None
        if live_lease and is_turn and tasks_available:
            htid, hnonce = lease.get("holder_task_id"), lease.get("holder_instance_id")
            if isinstance(htid, str) and isinstance(hnonce, str):
                candidate_turn = by_identity.get((htid, hnonce))
                if candidate_turn is None:
                    with contextlib.suppress(OSError, ValueError):
                        loaded = task_store.read(htid, hnonce, missing_ok=True, tasks_root=resolved_tasks_dir)
                        if isinstance(loaded, dict):
                            candidate_turn = loaded
                if (
                    candidate_turn is not None
                    and candidate_turn.get("task_id") == htid
                    and candidate_turn.get("run_nonce") == hnonce
                    and candidate_turn.get("status") in task_store.ACTIVE
                    and candidate_turn.get("liveness") != "dead"
                    and orchestrator_stream(candidate_turn) == active_sid
                ):
                    turn_record = candidate_turn

        prior_owner = prior_owners.get(anchor)
        current_owner: str | None = None
        if not leases_available or not tasks_available:
            owner_status = "unknown"
        elif turn_record is not None:
            cand_id = str(turn_record["task_id"])
            if _recipient_standing_eligible(cand_id, plane_root=plane_root, tasks_dir=resolved_tasks_dir):
                current_owner = cand_id
                owner_status = "replaced" if (prior_owner and prior_owner != cand_id) else "eligible"
                eligible_owner_recipients.append(cand_id)
            else:
                owner_status = "unavailable"
        else:
            owner_status = "unavailable"

        stream_owners[anchor] = (owner_status, current_owner)
        if current_owner is not None:
            next_owners[anchor] = current_owner

        if (
            apply
            and turn_record is not None
            and turn_record.get("status") == "running"
            and not turn_record.get("settling_at")
            and isinstance(turn_record.get("task_id"), str)
            and isinstance(turn_record.get("run_nonce"), str)
        ):
            try:
                if resolved_tasks_dir.resolve() == task_store.tasks_dir().resolve():
                    from lu_machinery.orchestration import coordinator_handoff

                    decision = coordinator_handoff.check(
                        turn_record["task_id"],
                        turn_record["run_nonce"],
                        now=now.timestamp(),
                    )
                    if decision.get("action") == "handoff" and not decision.get("duplicate") and emit_wakes:
                        coordinator_handoff.notify_handoff(decision["request"], plane_root=plane_root)
            except (OSError, ValueError):
                pass

        stale_sources: list[str] = []
        unknown_sources: list[str] = []
        if not tasks_available:
            unknown_sources.append("task store")
        if not leases_available:
            unknown_sources.append("stream leases")
        if not pr_snapshot.available:
            if pr_snapshot.state == "stale":
                stale_sources.append("PR status")
            else:
                unknown_sources.append("PR status")
        elif pr_replayed:
            stale_sources.append("PR status")
        elif spec.repository in unhealthy_repos:
            unknown_sources.append("PR status")

        if unknown_sources and stale_sources:
            evidence_state = "partial"
        elif unknown_sources:
            evidence_state = "unknown"
        elif stale_sources:
            evidence_state = "stale"
        else:
            evidence_state = "fresh"

        stream_events: list[WatchEvent] = []
        if pr_snapshot.available and not pr_replayed and open_prs_by_anchor[anchor]:
            pr_events, updated_pr_states = classify_pr_ci_events(
                stream_anchor=anchor,
                open_prs=open_prs_by_anchor[anchor],
                prior_pr_states=prior_pr_states,
            )
            stream_events.extend(pr_events)
            next_pr_states.update(updated_pr_states)

        for failed in failed_children_by_anchor[anchor]:
            ftid = str(failed.get("task_id") or "")
            fnonce = str(failed.get("run_nonce") or "")
            fstatus = str(failed.get("status") or "failed")
            if ftid and fnonce:
                stream_events.append(
                    WatchEvent(
                        stream=anchor,
                        event_kind="child_task_failed",
                        event_key=f"child:{ftid}:{fnonce}:{fstatus}",
                        summary=f"Worker ended with status {fstatus}.",
                        task_id=ftid,
                    )
                )

        # Deterministic hourly status reports keep need empty (AC-01/AC-02) because deduplicated
        # coordinator-wake.v1 requests carry every blocking escalation without waking the CTO hourly.
        report = build_coordinator_report(
            stream=spec,
            owner_status=owner_status,
            evidence_state=evidence_state,
            stale_sources=stale_sources,
            unknown_sources=unknown_sources,
            landed_prs=landed_prs_by_anchor[anchor],
            active_children_count=len(active_children_by_anchor[anchor]),
            open_prs=open_prs_by_anchor[anchor],
            blocking_events=stream_events,
            needs_cto_decision="",
        )

        turn_key = (
            f"{turn_record['task_id']}:{turn_record['run_nonce']}"
            if turn_record is not None
            else None
        )
        effective_cadence = (
            float(cadence_seconds)
            if cadence_seconds is not None
            else float(max(60, spec.silence_minutes * 60))
        )
        digest = _report_digest(anchor, turn_key, report)
        prior_rep = prior_reports.get(anchor) or {}
        last_pub_dt = _parse_iso_utc(prior_rep.get("published_at"))
        last_digest = prior_rep.get("digest")
        cadence_elapsed = (
            True
            if last_pub_dt is None
            else (now - last_pub_dt).total_seconds() >= effective_cadence
        )
        is_identical_within_cadence = (last_digest == digest) and not cadence_elapsed

        report_action = "quiet_repeat"
        published_msg_id: str | None = None
        if not is_identical_within_cadence:
            report_action = "publish" if apply and publish_reports else "planned_publish"
            if apply and publish_reports:
                # Always attribute deterministic reports to coordinator-watch (never impersonate a turn ID).
                report_sender = WATCHER_SENDER
                cadence_bucket = int(now.timestamp() // max(1.0, effective_cadence))
                idem_key = f"coord-report:{anchor}:{cadence_bucket}:{digest[:16]}"
                msg_id, deliv_id, pub_err = _publish_authority_message(
                    plane_root=plane_root,
                    sender=report_sender,
                    recipient=fallback_recipient,
                    kind="status",
                    body=json.dumps(report, separators=(",", ":"), sort_keys=True),
                    correlation_id=f"coordinator-report:{anchor}",
                    idempotency_key=idem_key,
                    provenance={"Source": WATCHER_SENDER, "Via": "deterministic-hourly-status"},
                )
                if pub_err is not None:
                    errors.append(f"{anchor}:report:{pub_err}")
                    report_action = "publish_failed"
                else:
                    published_msg_id = msg_id
                    prior_reports[anchor] = {
                        "digest": digest,
                        "published_at": now_iso,
                        "sender": report_sender,
                        "message_id": msg_id,
                    }
                    reports_published.append({
                        "stream": anchor,
                        "sender": report_sender,
                        "recipient": fallback_recipient,
                        "message_id": msg_id,
                        "delivery_id": deliv_id,
                        "digest": digest[:16],
                    })

        # Route each per-stream blocking event to the current eligible coordinator (or fallback if unavailable).
        stream_wakes: list[dict[str, Any]] = []
        target_recipient = current_owner if current_owner is not None else fallback_recipient
        routed_to_fallback = current_owner is None
        for event in stream_events:
            wake_record = _emit_wake(
                stream_label=anchor,
                stream_name=spec.name,
                target_recipient=target_recipient,
                owner_status_label=owner_status,
                routed_to_fallback=routed_to_fallback,
                event=event,
            )
            if wake_record is not None:
                stream_wakes.append(wake_record)
                wakes_emitted.append(wake_record)

        stream_summaries.append({
            "stream": anchor,
            "name": spec.name,
            "repository": spec.repository,
            "owner_status": owner_status,
            "owner_recipient": current_owner,
            "evidence_state": evidence_state,
            "stale_sources": stale_sources,
            "unknown_sources": unknown_sources,
            "active_children": len(active_children_by_anchor[anchor]),
            "open_prs": len(open_prs_by_anchor[anchor]),
            "landed_prs": sorted(set(landed_prs_by_anchor[anchor])),
            "report": report,
            "report_action": report_action,
            "report_message_id": published_msg_id,
            "wakes": stream_wakes,
        })

    # Coalesced telemetry outage notifications (one wake per degraded source and recipient per occurrence).
    def _emit_coalesced_outage(
        *,
        source_key: str,
        is_degraded: bool,
        deg_state: str,
        deg_reason: str,
        affected_anchors: list[str],
        label_prefix: str,
    ) -> None:
        active_deg, occ = _update_degraded_source(
            source_key,
            is_degraded=is_degraded,
            deg_state=deg_state,
            deg_reason=deg_reason,
        )
        if not active_deg or not affected_anchors:
            return
        by_recipient: dict[str, list[str]] = {}
        for anc in affected_anchors:
            _, owner_rec = stream_owners.get(anc, ("unavailable", None))
            recip = owner_rec if owner_rec is not None else fallback_recipient
            by_recipient.setdefault(recip, []).append(anc)
        for recip, anchors_for_recip in sorted(by_recipient.items()):
            routed_fb = recip == fallback_recipient and all(
                stream_owners.get(anc, ("unavailable", None))[1] is None for anc in anchors_for_recip
            )
            owner_lbl = (
                "unavailable"
                if routed_fb
                else stream_owners.get(anchors_for_recip[0], ("eligible", recip))[0]
            )
            stream_lbl = anchors_for_recip[0] if len(anchors_for_recip) == 1 else "fleet"
            event = WatchEvent(
                stream=stream_lbl,
                event_kind="telemetry_degraded",
                event_key=f"telemetry:{source_key}:occ{occ}",
                summary=(
                    f"{label_prefix} {deg_state} affecting {len(anchors_for_recip)} "
                    f"{'stream' if len(anchors_for_recip) == 1 else 'streams'}."
                ),
            )
            wake_record = _emit_wake(
                stream_label=stream_lbl,
                stream_name="Fleet" if stream_lbl == "fleet" else streams[stream_lbl].name,
                target_recipient=recip,
                owner_status_label=owner_lbl,
                routed_to_fallback=routed_fb,
                event=event,
                affected_streams=sorted(anchors_for_recip),
            )
            if wake_record is not None:
                wakes_emitted.append(wake_record)

    all_anchors = sorted(streams)
    if not pr_replayed:
        _emit_coalesced_outage(
            source_key="pr:global",
            is_degraded=not pr_snapshot.available,
            deg_state=pr_snapshot.state,
            deg_reason=pr_snapshot.reason or "pr_telemetry_unavailable",
            affected_anchors=all_anchors,
            label_prefix="PR telemetry",
        )
        if pr_snapshot.available:
            known_repo_keys = {spec.repository for spec in streams.values()} | set(unhealthy_repos)
            for repo_key in sorted(known_repo_keys):
                repo_anchors = [anc for anc, spec in streams.items() if spec.repository == repo_key]
                _emit_coalesced_outage(
                    source_key=f"pr:repo:{repo_key}",
                    is_degraded=repo_key in unhealthy_repos,
                    deg_state="lost",
                    deg_reason=unhealthy_repos.get(repo_key, ""),
                    affected_anchors=repo_anchors,
                    label_prefix=f"PR telemetry for {repo_key}",
                )

    _emit_coalesced_outage(
        source_key="tasks:global",
        is_degraded=not tasks_available,
        deg_state="unknown",
        deg_reason=tasks_reason or "task_store_io_error",
        affected_anchors=all_anchors,
        label_prefix="Task store evidence",
    )
    _emit_coalesced_outage(
        source_key="leases:global",
        is_degraded=not leases_available,
        deg_state="unknown",
        deg_reason="leases_unavailable",
        affected_anchors=all_anchors,
        label_prefix="Stream lease evidence",
    )

    # Sweep routine mail for fallback recipient and active eligible coordinators (preserving exact ownership).
    mail_recipients = list(dict.fromkeys([fallback_recipient, *eligible_owner_recipients, *extra_mail_recipients]))
    mail_results: list[dict[str, Any]] = []
    if file_routine_mail:
        for mail_recipient in mail_recipients:
            if not _recipient_standing_eligible(mail_recipient, plane_root=plane_root, tasks_dir=resolved_tasks_dir):
                continue
            sweep = sweep_routine_mail(
                recipient=mail_recipient,
                plane_root=plane_root,
                tasks_dir=resolved_tasks_dir,
                apply=apply,
                seat_worker_id=seat_worker_id,
                config=seat_wait_config,
                journal_writer=resolved_journal_writer,
                clock=resolved_clock,
                utc_now=resolved_utc_now,
            )
            mail_results.append(sweep)

    # Persist updated watcher state when applying.
    if apply:
        state["owners"] = next_owners
        state["reports"] = prior_reports
        state["pr_states"] = next_pr_states
        state["emitted_wakes"] = emitted_wakes
        state["degraded_sources"] = degraded_sources
        state["irrelevant_task_fps"] = {name: [fp[0], fp[1], fp[2]] for name, fp in sorted(next_irrelevant.items())}
        try:
            state_store.save(state)
        except WorkerWatcherError as exc:
            errors.append(f"state_save:{exc.cause}")

    payload: dict[str, Any] = {
        "schema_version": WATCH_SCHEMA_VERSION,
        "content_included": False,
        "applied": apply,
        "model_calls": 0,
        "observed_at": now_iso,
        "registry_available": registry_available,
        "reporting_policy_available": policy_available,
        "telemetry": {
            "tasks_available": tasks_available,
            "tasks_reason": tasks_reason,
            "leases_available": leases_available,
            "pr_state": pr_snapshot.state,
            "pr_available": pr_snapshot.available,
            "pr_reason": pr_snapshot.reason,
            "pr_replayed": pr_replayed,
            "pr_observed_at": pr_snapshot.observed_at,
        },
        "streams": stream_summaries,
        "reports_published": reports_published,
        "wakes": wakes_emitted,
        "mail_sweeps": mail_results,
        "errors": errors,
        "ok": registry_available and not errors,
    }
    return payload, True
