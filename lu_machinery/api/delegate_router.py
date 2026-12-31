"""Delegate observability API router."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import heapq
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, suppress
from datetime import UTC, datetime
from functools import cache
from itertools import islice
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.agent_runtime.accounting import recorded_model_accounting_fields
from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS
from lu_machinery.agent_runtime.codex_accounts import CODEX_ACCOUNT_ALIASES, CODEX_ACCOUNT_LABELS, DEFAULT_CODEX_ACCOUNT
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import (
    collector_task_batch,
    listed_task_store,
    read_cached_task_record,
    read_monitor_task,
)
from lu_machinery.dispatcher import queue
from lu_machinery.dispatcher.admission import REVIEW_TASK_FLAG_FIELDS
from lu_machinery.dispatcher.host_admission import TURN_LEASE_KEY
from lu_machinery.dispatcher.ownership import effective_scope
from lu_machinery.dispatcher.types import NEVER_STARTED, StartRefusal
from lu_machinery.lib.readonly_sqlite import SQLiteConnection
from lu_machinery.orchestration import dead_worker_state, dispatch_admission
from lu_machinery.orchestration.fleet_repos import FleetRepo, FleetRepoError, load_fleet_repos, parse_ascii_positive_int
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME as TASK_ARCHIVE_DIR_NAME
from lu_machinery.orchestration.task_record_store import (
    REFUSAL_STATUSES,
    display_status,
    iter_task_record_stats,
    parse_task_record,
)
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import reader as telemetry_reader
from lu_machinery.telemetry.emit import record_server
from lu_machinery.work.sources_public import public_repository_id

from . import config, panel_values
from .lane_health import sanitize_error_excerpt
from .monitor_context import MonitorContext, get_ctx, resolve_context
from .monitor_context import production_context as production_context  # re-export: test monkeypatches
from .panel_values import parse_iso_datetime as _parse_iso_datetime
from .snapshot_store import read_periodic_snapshot_in_snapshot_mode
from .state_helpers import PeriodicSnapshot, cache_read_swr


def active_snapshot(ctx: MonitorContext) -> PeriodicSnapshot[dict[str, Any]]:
    snapshot: PeriodicSnapshot[dict[str, Any]] = ctx.runtime.get_or_create_derived(
        "delegate-active-snapshot",
        lambda: PeriodicSnapshot(lambda: _active_snapshot_tasks(ctx), ACTIVE_SNAPSHOT_INTERVAL_S),
    )
    return snapshot


def recent_snapshot(ctx: MonitorContext) -> PeriodicSnapshot[dict[str, Any]]:
    def _collect() -> dict[str, Any]:
        catalog = cache(_fleet_catalog)
        return {**recent_finished_tasks(ctx=ctx, _catalog=catalog), "coordinator_inventory": _collect_coordinator_inventory(ctx, _catalog=catalog)}

    snapshot: PeriodicSnapshot[dict[str, Any]] = ctx.runtime.get_or_create_derived(
        "delegate-recent-snapshot",
        lambda: PeriodicSnapshot(_collect, RECENT_SNAPSHOT_INTERVAL_S),
    )
    return snapshot


@asynccontextmanager
async def _active_lifespan(app):
    if getattr(app.state, "disable_background_loops", False) or getattr(app.state, "snapshot_mode", "legacy") == "snapshot":
        yield
        return
    async with active_snapshot(app.state.ctx).lifespan(), recent_snapshot(app.state.ctx).lifespan():
        yield


router = APIRouter(tags=["delegate"], lifespan=_active_lifespan)

RESULT_BYTES_LIMIT = 64 * 1024
TASK_READ_RETRIES = 2
TASK_READ_RETRY_SECONDS = 0.01
ACTIVE_TASK_STATUSES = {"running", "spawning"}
# Every status a task record carries, as the delegate panel shows them ("zombie" is derived from a
# running record whose process is gone). A record with any other status is not known to be settled.
TASK_STATUSES = frozenset({
    "running", "spawning", "done", NEVER_STARTED, "failed", "timeout", "rate_limited", "cancelled", "crashed",
    "no_deliverable", "needs_finalize", "settling", "zombie", "dry_run", "blocked",
})
_FINISHED_DISPLAY_STATUSES = RELEASED_TASK_STATUSES | {NEVER_STARTED}
_SETTLED_TASK_STATUSES = TASK_STATUSES - ACTIVE_TASK_STATUSES
# Short enough that a dead pid drops off the active list quickly, long enough
# that a burst of dashboard polls shares one directory scan.
DELEGATE_LIST_TTL_S = 10.0
DELEGATE_PAGE_LIMIT = 500
# Each active refresh stats every hot task record (18k on the host, 2026-12-02),
# so a 2 s cadence alone held a third of the Monitor's background CPU (#1965).
# Its strictest reader (planning's WORKER_STALE_S) accepts 10 s including the
# collection time.
ACTIVE_SNAPSHOT_INTERVAL_S = 5.0
# The finished list scans the whole history, so it refreshes far less often.
RECENT_SNAPSHOT_INTERVAL_S = 30.0
RECENT_SNAPSHOT_STALE_AFTER_S = 120.0
RECENT_FINISHED_LIMIT = 20
_TASK_SCAN_LOCK = threading.Lock()
# Submit in scan order, so an older batch cannot overwrite or resurrect a newer row.
_TASK_CACHE_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="delegate-task-cache")
# Authoritative repository-attribution fields on task state. Paths, branch names,
# cwd, worktree, and task_id are never used for repository matching.
DELEGATE_REPOSITORY_ATTR_FIELDS = ("repository_id", "repository")


# An item's owner or deputy can be a task of another repository, so a public-scope read withholds them.
_SEAT_FIELDS = ("owner", "deputy", "owner_handover")


def _task_observations(task: dict[str, Any]) -> dict[str, Any]:
    """Project recorded observations only; schema version is not an attestation."""
    fields = (
        "schema_version", "finished_at", "returncode", "head_sha", "remote_head_sha",
        "push_state", "commits_ahead", "worktree_dirty_on_exit",
        "claude_account", "codex_account", "agy_account", "delivery_pr", "research_role",
        "owner", "deputy", "priority",
    )
    result = {key: task[key] for key in fields if key in task}
    if "priority" in result:
        priority = panel_values.choice(result["priority"], {queue.OWNER_PRIORITY})
        if priority is None:
            result.pop("priority")
        else:
            result["priority"] = priority
    if type(task.get("change_audit_alert")) is bool:
        result["change_audit_alert"] = task["change_audit_alert"]
    if "agy_account" in result:
        result["agy_account"] = panel_values.choice(result["agy_account"], AGY_ACCOUNT_LABELS)
    if "delivery_pr" in result:
        # Generic summaries carry no repository identity, including inside a PR reference.
        raw_pr = result["delivery_pr"]
        match = (
            re.fullmatch(r"(?:[\w.-]+/[\w.-]+)?#([1-9][0-9]*)", raw_pr, re.ASCII)
            if isinstance(raw_pr, str)
            else None
        )
        result["delivery_pr"] = f"#{match[1]}" if match else None
    if display_status(task) == NEVER_STARTED:
        result["never_started_reason"] = task["never_started_reason"]
    if "error" in task:
        result["error"] = sanitize_error_excerpt(task["error"])
    return result




def _tasks_dir(ctx: MonitorContext | None = None) -> Path:
    if isinstance(ctx, MonitorContext):
        return ctx.roots.batch_state_dir / "tasks"
    # Plain-Python callers (fleet workers collect, research consumption)
    # historically read BATCH_STATE_DIR / "tasks". Keep that cheap fallback
    # so they do not construct a production MonitorContext (and its git
    # session-streams probe) just to resolve a directory.
    return Path(config.BATCH_STATE_DIR) / "tasks"


def _tasks_root(ctx: MonitorContext | None = None) -> str:
    return os.path.realpath(str(_tasks_dir(ctx)))


def _task_state_path(task_id: str, ctx: MonitorContext | None = None, *, archived: bool = False) -> str:
    """Resolve ``task_id`` to a state JSON path under the context tasks dir.

    ``archived`` resolves the ``archive/`` copy that
    ``scripts/orchestration/stale_task_records.py archive`` moves old terminal
    records into (#8625).

    Slash/backslash sanitization alone is not enough. Callers that ``open``
    must re-check ``startswith(root + os.sep)`` in the *same* function as the
    sink — CodeQL does not treat a previously returned path as sanitized
    (#317). Escapes collapse to a guaranteed-nonexistent path inside the root.
    """
    safe = task_id.replace("/", "_").replace("\\", "_")
    root = _tasks_root(ctx)
    name = os.path.join(TASK_ARCHIVE_DIR_NAME, f"{safe}.json") if archived else f"{safe}.json"
    fullpath = os.path.realpath(os.path.join(root, name))
    if not fullpath.startswith(root + os.sep):
        fullpath = os.path.join(root, "__rejected__.json")
    return fullpath


def _read_task_state(
    path: str, ctx: MonitorContext | None = None, *, tasks_dir: Path | None = None,
    raise_read_errors: bool = False, retain: bool = True,
) -> dict[str, Any] | None:
    """Read contained task JSON; ``None`` for a file that is no task record.

    With ``raise_read_errors`` the last I/O error (OSError) or damaged record claim (ValueError)
    is raised, so scans can tell them from a foreign file.
    """
    root = tasks_dir if tasks_dir is not None else _tasks_dir(ctx)
    # Detail requests still need the complete record. A frozen batch cannot
    # recover by repeatedly decoding the same malformed version.
    read = read_cached_task_record if retain else read_monitor_task
    retries = 1 if not retain and collector_task_batch(root) is not None else TASK_READ_RETRIES
    for attempt in range(retries):
        try:
            data = read(Path(path), tasks_dir=root, display_unknown_schema=True, retain=retain)
        except (OSError, ValueError):
            if attempt + 1 == retries:
                if raise_read_errors:
                    raise
                return None
            time.sleep(TASK_READ_RETRY_SECONDS)
            continue
        return data if isinstance(data, dict) else None
    return None


def _read_result_file(result_file: str, ctx: MonitorContext | None = None) -> str | None:
    """Read a ``.result`` sibling under the context tasks dir (check + open colocated)."""
    root = _tasks_root(ctx)
    fullpath = os.path.realpath(result_file)
    if not fullpath.startswith(root + os.sep):
        return None
    try:
        with open(fullpath, encoding="utf-8") as handle:
            return handle.read(RESULT_BYTES_LIMIT + 1)
    except (OSError, UnicodeError):
        return None


def _task_pid(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        pid = int(value)
    except ValueError:
        return None
    return pid if 0 < pid <= 2**31 - 1 else None


def _pid_alive(pid: int | None) -> bool:
    pid = _task_pid(pid)
    if pid is None:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _task_age_seconds(started_at: str | None) -> float | None:
    started = _parse_iso_datetime(started_at)
    if started is None:
        return None
    return round((datetime.now(UTC) - started).total_seconds(), 1)


def _derived_task_status(task: dict[str, Any]) -> tuple[str, bool]:
    status = display_status(task) or ""
    pid = task.get("pid")
    alive = _pid_alive(pid) if pid else False
    if status == "running" and pid and not alive:
        return "zombie", False
    return status, alive


def _normalize_repository_predicate(repository: str | None) -> str | None:
    """Return a non-empty exact repository predicate, or None when unscoped."""
    if repository is None:
        return None
    raw = str(repository)
    if not raw.isascii():
        # Never strip non-ASCII whitespace or collapse a non-ASCII predicate to unscoped None.
        return raw
    text = raw.strip()
    return text or None


def _authoritative_task_repository(task: dict[str, Any]) -> str | None:
    """Return the single authoritative repository claim from task state.

    Only ``repository_id`` and ``repository`` are accepted. When both are
    present they must agree after strip. Missing, blank, non-ASCII, or
    conflicting claims are unclassified (``None``). Paths, branch, cwd,
    worktree, and task_id are never consulted.
    """
    claimed: list[str] = []
    for attr_name in DELEGATE_REPOSITORY_ATTR_FIELDS:
        raw = task.get(attr_name)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str) or not raw.isascii():
            return None
        text = raw.strip()
        if not text:
            continue
        claimed.append(text)
    if not claimed:
        return None
    unique = set(claimed)
    if len(unique) != 1:
        return None
    return claimed[0]


_TaskFileFingerprint = tuple[str, int, int, int, int]
# A missing summary marks a file that is not a task record. The fingerprint
# still skips a later parse while the file is unchanged.
_TaskCacheEntry = tuple[_TaskFileFingerprint, dict[str, Any] | None, str, bool, str | None, int | None]
_TASK_STATE_CACHE: dict[str, _TaskCacheEntry] = {}
# Directory-only scans (routing-budget passes an explicit tasks dir) must not
# write the SQLite index or the process-wide cache that index mirrors.
# They keep their own summaries, keyed by path and file fingerprint, so a
# later refresh does not parse records that have not changed.
_DIRECTORY_TASK_STATE_CACHE: dict[str, dict[str, _TaskCacheEntry]] = {}
_LAST_TASKS_DIR_STR: str = ""


def _task_cache_db_path(tasks_dir_str: str) -> Path:
    return Path(tasks_dir_str) / ".task_cache.sqlite3"


def _init_task_cache_db(db_path: Path, ctx: MonitorContext | None = None) -> SQLiteConnection | None:
    conn: SQLiteConnection | None = None
    try:
        conn = resolve_context(ctx)._open_db(db_path)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_cache (
                path TEXT PRIMARY KEY,
                mtime REAL NOT NULL,
                task_id TEXT NOT NULL,
                status TEXT NOT NULL,
                derived_status TEXT NOT NULL,
                pid INTEGER,
                alive INTEGER NOT NULL,
                started_at TEXT,
                duration_s REAL,
                agent TEXT,
                model TEXT,
                effort TEXT,
                cli_version TEXT,
                substitution TEXT,
                claimed_repo TEXT,
                run_nonce TEXT,
                linked_issues TEXT,
                model_accounting TEXT,
                fingerprint TEXT,
                observations TEXT
            )
            """
        )
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ALTER TABLE task_cache ADD COLUMN run_nonce TEXT")
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ALTER TABLE task_cache ADD COLUMN linked_issues TEXT")
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ALTER TABLE task_cache ADD COLUMN model_accounting TEXT")
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ALTER TABLE task_cache ADD COLUMN fingerprint TEXT")
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ALTER TABLE task_cache ADD COLUMN observations TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_task_cache_mtime ON task_cache(mtime)")
        conn.commit()
        return conn
    except (OSError, sqlite3.Error):
        if conn is not None:
            conn.close()
        return None


def _load_task_cache_from_db(
    tasks_dir_str: str,
    ctx: MonitorContext | None = None,
) -> dict[str, tuple[_TaskFileFingerprint, dict[str, Any], str, bool, str | None, int | None]]:
    db_path = _task_cache_db_path(tasks_dir_str)
    if not db_path.exists():
        return {}
    try:
        with closing(resolve_context(ctx)._open_db(db_path, read_only=True)) as conn:
            # The index is optional. Read the task files if a writer has the database locked.
            conn.execute("PRAGMA busy_timeout = 0")
            rows = conn.execute(
                """
                SELECT path, fingerprint, task_id, status, derived_status, pid, alive,
                       started_at, duration_s, agent, model, effort, cli_version,
                       substitution, claimed_repo, run_nonce, linked_issues, model_accounting, observations
                FROM task_cache
                """
            ).fetchall()
        cache: dict[
            str, tuple[_TaskFileFingerprint, dict[str, Any], str, bool, str | None, int | None]
        ] = {}
        for row in rows:
            (
                path_str,
                fingerprint_raw,
                task_id,
                raw_status,
                derived_status,
                pid,
                alive_int,
                started_at,
                duration_s,
                agent,
                model,
                effort,
                cli_version,
                subst_str,
                claimed_repo,
                run_nonce,
                linked_issues_raw,
                model_accounting_raw,
                observations_raw,
            ) = row
            # Old cache entries must reread their task record after this upgrade.
            if model_accounting_raw is None or fingerprint_raw is None or observations_raw is None:
                continue
            try:
                fingerprint = tuple(json_depth.loads(fingerprint_raw, max_depth=512))
                model_accounting = json_depth.loads(model_accounting_raw, max_depth=512)
                observations = json_depth.loads(observations_raw, max_depth=512)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(model_accounting, dict) or not isinstance(observations, dict) or not _has_visibility_evidence(vis := observations.get("_vis")):
                continue
            # Older v5 projections omitted refusal evidence. Refresh only the rows
            # that could have changed, keeping unaffected history warm.
            if raw_status in REFUSAL_STATUSES:
                if "never_started_reason" not in observations:
                    continue
                observations["status"] = raw_status
                derived_status = display_status(observations)
            subst = None
            if subst_str:
                try:
                    subst = json_depth.loads(subst_str, max_depth=512)
                except (json.JSONDecodeError, TypeError):
                    subst = subst_str
            summary = {
                "task_id": task_id,
                "agent": agent,
                "model": model,
                **recorded_model_accounting_fields(model_accounting),
                "effort": effort,
                "cli_version": cli_version,
                "substitution": subst,
                "status": raw_status,
                "started_at": started_at,
                "duration_s": duration_s,
                "run_nonce": run_nonce,
                "_vis": vis,
                **_task_observations(observations),
            }
            linked_issues = _decode_linked_issues(linked_issues_raw)
            if linked_issues is not None:
                summary["linked_issues"] = linked_issues
            cache[path_str] = (
                fingerprint,
                summary,
                str(derived_status),
                bool(alive_int),
                claimed_repo,
                int(pid) if pid is not None else None,
            )
        return cache
    except (OSError, sqlite3.Error, ValueError):
        return {}


def _save_task_cache_entries(
    tasks_dir_str: str,
    records: list[tuple],
    vanished: list[str],
    ctx: MonitorContext | None = None,
) -> None:
    """Apply one scan's cache changes together on the writer thread."""
    db_path = _task_cache_db_path(tasks_dir_str)
    if not records and not db_path.exists():
        return
    try:
        conn = _init_task_cache_db(db_path, ctx)
        if conn is None:
            return
        with closing(conn):
            if records:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO task_cache VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    records,
                )
            if vanished:
                conn.executemany("DELETE FROM task_cache WHERE path = ?", [(path,) for path in vanished])
            conn.commit()
    except (OSError, sqlite3.Error):
        pass


def _decode_linked_issues(raw: Any) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        payload = raw
    elif isinstance(raw, str):
        try:
            payload = json_depth.loads(raw, max_depth=512)
        except (json.JSONDecodeError, TypeError):
            return None
    else:
        return None
    if not isinstance(payload, list):
        return None
    return payload


def _linked_issues_from_dor(task: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Canonical issue links from a DoR-checked preflight, or None when absent.

    Foreign repositories are recorded on ``issue_repositories`` and also counted
    inside ``issues``. One canonical link is emitted only for the remainder.
    """
    preflight = task.get("dor_preflight")
    if not isinstance(preflight, dict):
        return None
    if "issues" not in preflight and "issue_repositories" not in preflight:
        return None

    canonical = public_repository_id()
    foreign_by_number: dict[int, list[str]] = {}
    foreign_links: list[dict[str, Any]] = []
    raw_foreign = preflight.get("issue_repositories") or []
    if isinstance(raw_foreign, list):
        for entry in raw_foreign:
            if not isinstance(entry, dict):
                continue
            number = parse_ascii_positive_int(entry.get("issue"), strip=True)
            if number is None:
                continue
            repo = entry.get("repo") if isinstance(entry.get("repo"), str) else entry.get("repository")
            if not isinstance(repo, str) or not repo:
                continue
            foreign_by_number.setdefault(number, []).append(repo)
            if repo.isascii():
                foreign_links.append({"issue": number, "repository": repo})
    counts: dict[int, int] = {}
    raw_issues = preflight.get("issues") or []
    if isinstance(raw_issues, list):
        for raw_issue in raw_issues:
            number = parse_ascii_positive_int(raw_issue, strip=True)
            if number is not None:
                counts[number] = counts.get(number, 0) + 1
    links: list[dict[str, Any]] = []
    for number, count in sorted(counts.items()):
        if count - len(foreign_by_number.get(number, [])) > 0:
            links.append({"issue": number, "repository": canonical})
    links.extend(foreign_links)
    return links


def _delegate_task_rows(
    statuses: set[str] | None = None,
    *,
    repository: str | None = None,
    ctx: MonitorContext | None = None,
    task_generation: list[str] | None = None,
    tasks_dir: Path | None = None,
    row_limit: int | None = None,
    on_match: Callable[[_TaskMatch, str | None], None] | None = None,
    _catalog: Callable[[], dict[str, FleetRepo]] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Return the matching count and public-safe task summaries in start order.

    When *repository* is set, raw task state is filtered by the authoritative
    ``repository`` / ``repository_id`` contract **before** totals, sorting, and
    any caller-side pagination. Unscoped calls (Monitor HTTP + other consumers)
    include the retained inventory across repositories.

    Repository attribution is filter-only: the returned summary rows preserve the
    legacy public shape and never include ``repository`` / ``repository_id``.
    Repository is never inferred from path, cwd, worktree, branch, or task id.

    History (#8625): ``stale_task_records archive`` moves old terminal records
    into ``archive/``. A query that can match a terminal status (``None`` for
    all, ``done``, ``failed``, …) reads the hot directory and the archive
    through :func:`iter_task_records`, so totals and listings cover the retained
    horizon after task-store retention. Active queries (running, spawning, ``needs_finalize``) read the
    hot directory only: nothing in the archive can match them.
    """
    # One scan at a time mutates the in-memory cache and queues its sidecar updates.
    with _TASK_SCAN_LOCK:
        return _delegate_task_rows_locked(
            statuses, repository=repository, ctx=ctx, task_generation=task_generation, tasks_dir=tasks_dir,
            row_limit=row_limit, on_match=on_match, _catalog=_catalog,
        )


def _task_file_fingerprint(name: str, st: os.stat_result) -> _TaskFileFingerprint:
    # Discard summaries cached before task-record classification.
    # v3 invalidates persisted pre-observation summaries and repository-bearing PR references.
    # v4 invalidates persisted summaries that omitted allowlisted agy_account attribution.
    # v5 invalidates persisted summaries that omitted current visibility evidence.
    return f"record-v5:{name}", st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino


def _raise_scan_error(_path: Path, exc: OSError) -> None:
    raise exc


def _format_inventory_token(stamps: list[_TaskFileFingerprint], newest_mtime_ns: int) -> str:
    stamps.sort()
    digest = hashlib.sha256(repr(stamps).encode()).hexdigest()
    return f"{len(stamps)}:{newest_mtime_ns}:{digest}"


def task_inventory_token(tasks_dir: Path, newest_mtime_ns: int, *, include_archive: bool = False) -> str:
    """Fingerprint every candidate task JSON entry, including foreign records, without reading bodies."""
    stamps: list[_TaskFileFingerprint] = []
    for path, listed in iter_task_record_stats(
        tasks_dir, include_archive=include_archive, on_error=_raise_scan_error,
    ):
        file_stat = listed or path.stat()
        stamps.append(_task_file_fingerprint(path.name, file_stat))
        newest_mtime_ns = max(newest_mtime_ns, file_stat.st_mtime_ns)
    return _format_inventory_token(stamps, newest_mtime_ns)


def _task_summary(path: Path, task: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "task_id": str(task.get("task_id") or path.stem),
        "agent": task.get("agent"),
        "model": task.get("model"),
        **recorded_model_accounting_fields(task),
        "effort": task.get("effort"),
        "cli_version": task.get("cli_version"),
        "substitution": task.get("substitution"),
        "status": str(task.get("status") or ""),
        "started_at": task.get("started_at"),
        "duration_s": task.get("duration_s"),
        "run_nonce": task.get("run_nonce"),
        **_task_observations(task),
    }
    linked_issues = _linked_issues_from_dor(task)
    if linked_issues is not None:
        summary["linked_issues"] = linked_issues
    return summary


def _task_summary_row(
    summary: dict[str, Any], status: str, alive: bool, mtime: float, source: Path | None = None,
) -> dict[str, Any]:
    if source is not None:
        # A collector match points into the inventory until page selection.
        # Apply the same allowlist as the legacy scan before spreading any fields.
        if status != "running":
            alive = _pid_alive(summary.get("pid"))
        summary = _task_summary(source, summary)
    return {k: v for k, v in {
        **summary,
        **recorded_model_accounting_fields(summary),
        **_task_observations(summary),
        "status": status,
        "age_s": _task_age_seconds(summary.get("started_at")),
        "updated_at": datetime.fromtimestamp(mtime, UTC).isoformat().replace("+00:00", "Z"),
        "alive": alive,
    }.items() if k != "_vis"}


def _sort_public_task_rows(rows: list[dict[str, Any]], limit: int | None = None) -> list[dict[str, Any]]:
    rows.sort(
        key=lambda item: _parse_iso_datetime(item.get("started_at"))
        or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return [_public_task_metadata(row) for row in islice(rows, limit)]


_TaskMatch = tuple[dict[str, Any], str, bool, float, Path | None]


class _NewestTasks:
    """Count all matches but keep only the requested page. Earlier matches win timestamp ties."""

    def __init__(self, limit: int | None, *, by_finish: bool = False) -> None:
        self.limit = limit
        self.by_finish = by_finish
        self.total = 0
        self._rows: list[tuple[datetime, int, _TaskMatch, str | None]] = []

    def add(self, match: _TaskMatch, claimed: str | None) -> None:
        self.total += 1
        if self.limit is not None and self.limit <= 0:
            return
        summary = match[0]
        stamp = _parse_iso_datetime(summary.get("finished_at")) if self.by_finish else None
        stamp = stamp or _parse_iso_datetime(summary.get("started_at")) or datetime.min.replace(tzinfo=UTC)
        if self.limit is None:
            self._rows.append((stamp, -self.total, match, claimed))
        elif len(self._rows) < self.limit:
            heapq.heappush(self._rows, (stamp, -self.total, match, claimed))
        elif stamp > self._rows[0][0]:
            heapq.heapreplace(self._rows, (stamp, -self.total, match, claimed))

    def newest(self) -> Iterator[tuple[_TaskMatch, str | None]]:
        for _, _, match, claimed in sorted(self._rows, reverse=True):
            yield match, claimed


def _confirmed_slugs() -> set[str] | None:
    pairs = telemetry_reader.confirmed_public_pairs()
    return None if pairs is None else {slug for _, slug in pairs}


def _fleet_catalog() -> dict[str, FleetRepo]:
    try:
        return telemetry_reader.scoped_repos(load_fleet_repos())
    except FleetRepoError:
        return {}


def _registered_repo_name(claimed: Any, catalog: Callable[[], dict[str, FleetRepo]]) -> str | None:
    """Resolve an authoritative repository claim or local_name to a registered fleet local_name, else None.

    Only repositories declared in the fleet registry are exposed; unregistered or absent claims stay None
    so raw private repository slugs never leave the task store.
    """
    if not isinstance(claimed, str) or not claimed or not claimed.isascii():
        return None
    needle = claimed.casefold()
    for repo in catalog().values():
        if repo.local_name.isascii() and repo.local_name.casefold() == needle:
            return repo.local_name
        if any(slug.isascii() and slug.casefold() == needle for slug in repo.slugs):
            return repo.local_name
    return None


_VIS_KEYS = frozenset({"ticket_source_private", "data_class", "ticket", "repo", "repository", "repository_id", "options"})


def _visibility_evidence(task: dict[str, Any]) -> dict[str, Any]:
    opts = raw_o if isinstance(raw_o := task.get("options"), dict) else {}
    return {
        "ticket_source_private": task.get("ticket_source_private") is True,
        "data_class": None if task.get("data_class") is None else "set",
        "ticket": telemetry_emit.ticket_reference(task.get("ticket")),
        "repo": task.get("repo"), "repository": task.get("repository"), "repository_id": task.get("repository_id"),
        "options": {"data_class": None if opts.get("data_class") is None else "set",
                    **{k: opts[k] for k in ("repo", "repository", "repository_id") if k in opts}},
    }


def _has_visibility_evidence(vis: Any) -> bool:
    return (isinstance(vis, dict) and _VIS_KEYS.issubset(vis) and type(vis["ticket_source_private"]) is bool
            and isinstance(vis["options"], dict) and "data_class" in vis["options"])


_COORDINATOR_FIELDS = frozenset(("task_id", "run_nonce", "agent", "model", "resolved_model", "observed_model", "status", "mode", "started_at", "finished_at", "parent_task_id", "parent_run_nonce", "parent_stream", "initiator", "orchestrator", "provider_session_id", "research_role", "repo", "repository", "repository_id", "ticket", "ticket_source_private", "data_class", "delivery_pr", "delivery_prs", "delivery_merge_sha", "delivery_merged_at", "delivery_pr_merged_at", "worktree_branch", "publish_branch", *REVIEW_TASK_FLAG_FIELDS))


def _coord_rec(task: dict[str, Any], repos: dict[str, FleetRepo], *, liveness: str | None = None) -> dict[str, Any]:
    return {**{k: v for k, v in task.items() if k in _COORDINATOR_FIELDS}, **({"options": {k: opts[k] for k in ("data_class", "repo", "repository", "repository_id") if k in opts}} if isinstance(opts := task.get("options"), dict) else {}), "record_visibility": telemetry_emit.record_visibility(task, repos=repos), **({"liveness": liveness} if liveness is not None else {})}


def _coordinator_task_liveness(task: dict[str, Any], *, now: datetime) -> str:
    if dispatch_admission.is_placed(task):
        return "unknown"
    if task.get("status") == "spawning" and _task_pid(task.get("pid")) is None:
        return "dead" if dispatch_admission.is_orphaned_pidless_record(task) else ("alive" if dispatch_admission.pidless_spawning_holds_slot(task, now=now, task_id=str(task.get("task_id") or ""), pid_alive=dispatch_admission.process_alive) else "unknown")
    return "alive" if (alive := dead_worker_state.worker_liveness(task, pid_alive=dispatch_admission.process_alive)) is True else "dead" if alive is False else "unknown"


def _collect_coordinator_inventory(ctx: MonitorContext | None, *, _catalog: Callable[[], dict[str, FleetRepo]] | None = None) -> dict[str, Any]:
    tasks_dir, cutoff, repos = _tasks_dir(ctx), time.time() - 48 * 3600.0, (_catalog() if _catalog is not None else _fleet_catalog())
    errs: list[Any] = []
    items: list[tuple[dict[str, Any], float, bool]] = []
    incomplete, available = False, True

    def consider(data: dict[str, Any] | str | None, mt: float, hot: bool) -> None:
        # Validate even old versions, but only allocate and sort rows the coordinator can use.
        if isinstance(data, str):
            errs.append(data)
        elif isinstance(data, dict):
            status = data.get("status")
            if not isinstance(status, str) or not status:
                errs.append("invalid_status")
            elif mt >= cutoff or status in ACTIVE_TASK_STATUSES or "orchestrator" in data or data.get("delivery_pr") or data.get("delivery_prs"):
                items.append((data, mt, hot))

    if (batch := collector_task_batch(tasks_dir)) is not None:
        dirs = batch.directories()
        available = tasks_dir in dirs and tasks_dir not in dirs[tasks_dir].failures
        for directory, listing in dirs.items():
            incomplete |= directory in listing.failures
            errs.extend(listing.failures)
            hot = directory == tasks_dir
            for version in listing.files.values():
                consider(version.data, version.info.st_mtime, hot)
    elif tasks_dir.is_dir() and os.access(tasks_dir, os.R_OK | os.X_OK):
        for path, listed in iter_task_record_stats(tasks_dir, include_archive=True, on_error=lambda _p, _e: errs.append(1)):
            try:
                mt = (listed or path.stat()).st_mtime
                if path.parent == tasks_dir or mt >= cutoff:
                    consider(_read_task_state(str(path), tasks_dir=tasks_dir, raise_read_errors=True, retain=False), mt, path.parent == tasks_dir)
            except (OSError, ValueError):
                errs.append(1)
    else:
        available = False
    items.sort(key=lambda it: (not it[2], -it[1]))
    records = [_coord_rec(data, repos) for data, _, _ in items]
    return {"records": records if available else None, "incomplete": (not available) or incomplete or bool(errs), "unreadable": len(errs)}


def records_since(tasks_dir: Path, since: float, *, archive: bool = False) -> tuple[list[tuple[Path, dict[str, Any], float]] | None, bool]:
    """The task records that changed after ``since``, or None without a listing, and whether all could be read.

    The collector's inventory is used where there is one. Archiving keeps the time of a record's last change. With
    ``archive``, a record on its way there can have neither name: that raises ``BlockingIOError``, and nothing waits.
    """
    found: list[tuple[Path, Any, float]] = []
    failures: list[Path] = []
    moving, stranded = False, {}
    if (batch := collector_task_batch(tasks_dir)) is not None:
        for directory in (tasks_dir, tasks_dir / TASK_ARCHIVE_DIR_NAME) if archive else (tasks_dir,):
            listing = batch.directories()[directory]
            moving |= listing.moving
            stranded = listing.stranded
            failures.extend(listing.failures)
            found.extend((path, version.data, version.info.st_mtime) for path, version in listing.files.items()
                         if version.info.st_mtime >= since)
    else:
        try:
            with listed_task_store(tasks_dir) as store:
                moving, stranded = store.moving, store.stranded
                failures.extend(store.failures if archive else ())
                for directory, (fd, names) in store.directories.items():
                    if directory != tasks_dir and not archive:
                        continue
                    for name, inode in names:
                        path = directory / name
                        try:
                            if (changed := os.stat(name, dir_fd=fd).st_mtime) >= since:
                                found.append((path, _read_task_state(str(path), tasks_dir=tasks_dir, raise_read_errors=True, retain=False), changed))
                            moving |= os.stat(name, dir_fd=fd, follow_symlinks=False).st_ino != inode  # its name may be a newer run's
                        except FileNotFoundError:
                            moving = True
                        except (OSError, ValueError):
                            failures.append(path)
        except OSError:
            return None, False
    if archive and moving:
        raise BlockingIOError(errno.EAGAIN, "a task record is being moved")
    for path, (name, changed) in stranded.items() if archive else ():  # what a killed archive run left, maybe the only copy
        if changed >= since:
            try:
                found.append((path.with_name(name), parse_task_record(path.with_name(name), path.read_bytes(), display_unknown_schema=True), changed))
            except (OSError, ValueError):
                failures.append(path)
    if tasks_dir in failures or not os.access(tasks_dir, os.R_OK | os.X_OK):
        return None, False
    recent = [(path, data, changed) for path, data, changed in found if changed >= since and data is not None]
    records = [(path, data, changed) for path, data, changed in recent if isinstance(data, dict) and isinstance(data.get("status"), str)]
    return records, not failures and len(records) == len(recent)


def _active_snapshot_tasks(ctx: MonitorContext, *, allowed: set[str] | None = None) -> dict[str, Any]:
    """Read hot records without waiting for the history scan or writing its cache."""
    tasks_dir = _tasks_dir(ctx)
    batch = collector_task_batch(tasks_dir)
    collecting = batch is not None
    inventory = batch.directories()[tasks_dir].files if batch is not None else None
    catalog = cache(_fleet_catalog)
    rows = []
    claims: list[tuple[str | None, list[str]]] = []
    # Keep a fingerprint for settled files until the history index sees them.
    # A cold or idle history index must not make active polls retain full bodies
    # or decode the same terminal files every time.
    prior_settled: dict[str, _TaskFileFingerprint] = {} if collecting else ctx.runtime.get_or_create_derived(
        "delegate-active-settled", dict,
    )
    settled: dict[str, _TaskFileFingerprint] = {}
    # Live workers by claimed repository (read-only reviewers included). "" counts a confirmed live
    # record with no usable claim, so the Projects line can say how many are not attributed. A task
    # store that cannot be read and searched (one without search permission lists names but not their
    # records) or listed, or a record that cannot be statted, read or parsed (damaged), or whose status
    # is missing, empty or not a string (a newer schema's record is shown without its fields), gives no
    # counts: it may be a live worker. Only running and spawning are live; any other string status is a
    # writer-declared non-live state, not unknown. A foreign file is no record.
    live_by_repository: dict[str, int] = {}
    live_by_server: dict[str, int] = {}
    coordinator_active: list[dict[str, Any]] = []
    active_records: list[tuple[Path, dict[str, Any]]] = []
    now, incomplete, unreadable = datetime.now(UTC), False, 0

    def mark_incomplete(_path: Path, _error: OSError) -> None:
        nonlocal incomplete
        incomplete = True

    store_readable = os.access(tasks_dir, os.R_OK | os.X_OK)
    for path, listed in iter_task_record_stats(
        tasks_dir, include_archive=False, on_error=mark_incomplete,
    ):
        if inventory is not None:
            # Invalid statuses and parse failures must still mark live counts incomplete.
            data = inventory[path].data
            if (isinstance(data, dict) and isinstance(recorded := data.get("status"), str)
                    and recorded and recorded not in ACTIVE_TASK_STATUSES):
                continue
        path_str = str(path)
        try:
            file_stat = listed or path.stat()
            fingerprint = _task_file_fingerprint(path.name, file_stat)
            entry = None if collecting else _TASK_STATE_CACHE.get(path_str)
            # The history scan's cache skips only an unchanged record it parsed (it has a summary)
            # with a settled status. Foreign files and damaged records are both cached without a
            # summary, and every other record is read again (served per file version by the record
            # cache), so each one counted or skipped below is checked on its current content.
            if (entry is not None and entry[1] is not None and entry[2] in _SETTLED_TASK_STATUSES
                    and entry[0] == fingerprint):
                continue
            if prior_settled.get(path_str) == fingerprint:
                settled[path_str] = fingerprint
                continue
            task = _read_task_state(path_str, tasks_dir=tasks_dir, raise_read_errors=True, retain=False)
            if task is None:  # a foreign file
                continue
            recorded = task.get("status")
            if not isinstance(recorded, str) or not recorded:
                raise ValueError(f"task record {path} has no status")
            if recorded not in ACTIVE_TASK_STATUSES:
                if not collecting:
                    settled[path_str] = fingerprint
                continue
            if allowed is None:
                active_records.append((path, task))
                coordinator_active.append(_coord_rec(task, catalog(), liveness=_coordinator_task_liveness(task, now=now)))
            status, alive = _derived_task_status(task)
            if status not in ACTIVE_TASK_STATUSES:
                continue
            summary = _task_summary(path, task)
        except OSError as exc:
            claims.append((None, []))
            if not isinstance(exc, FileNotFoundError):  # a record removed during the scan is no worker
                incomplete = True
                unreadable += 1
            continue
        except (ValueError, TypeError):  # a damaged or uninterpretable record: it may be a live worker
            incomplete = True
            unreadable += 1
            continue
        claimed = (_authoritative_task_repository(task) if task else None) or ""
        if allowed is not None and (
            claimed.lower() not in allowed
            or task is None
            or telemetry_emit.record_visibility(task, repos=catalog()) != telemetry_emit.PUBLIC
        ):
            continue
        row = _task_summary_row(summary, status, alive, file_stat.st_mtime)
        if allowed is not None:
            for name in _SEAT_FIELDS:
                row.pop(name, None)
        repo_name = _registered_repo_name(claimed, catalog)
        if repo_name is not None:
            row["repo"] = repo_name
        rows.append(row)
        live_by_repository[claimed] = live_by_repository.get(claimed, 0) + 1
        server = record_server(task) or ""
        live_by_server[server] = live_by_server.get(server, 0) + 1
        if task is None or task.get("mode") != "read-only":
            paths = []
            if task and isinstance(task.get("owned_paths"), list):
                with suppress(TypeError, ValueError):
                    paths = effective_scope(task)
            claims.append((claimed or None, paths))
    # Checked again after the scan: a store that stopped being searchable during it read only part.
    store_readable = store_readable and os.access(tasks_dir, os.R_OK | os.X_OK)
    prior_settled.clear()
    prior_settled.update(settled)
    # The HTTP /active projection omits these internal counts and claims, including grants.
    return {
        "total": len(rows), "tasks": _sort_public_task_rows(rows), "planning_claims": claims,
        "live_by_repository": live_by_repository if store_readable and not incomplete else None,
        "live_by_server": live_by_server if store_readable and not incomplete else None,
        "coordinator_active": coordinator_active if allowed is None and store_readable else None,
        "active_records": active_records if allowed is None and store_readable else None,
        "coordinator_incomplete": (not store_readable) or incomplete,
        "coordinator_unreadable": unreadable,
    }


def _project_display_name(
    repo_name: str | None,
    catalog: Callable[[], dict[str, FleetRepo]],
    projects: config.MonitorProjects,
) -> str | None:
    """Resolve a registered repository local_name to a safe Monitor project display label."""
    if repo_name is None:
        return None
    for key, repo in catalog().items():
        if repo.local_name != repo_name:
            continue
        if key in projects.hidden:
            return None
        if not projects.reason and key in projects.named and repo.authorized_visibility == "public":
            return projects.named[key].name
        if repo.authorized_visibility != "public":
            return "Private infrastructure" if key == "infra-private" else "Private project"
        return repo.local_name
    return None


def _delegate_task_rows_locked(
    statuses: set[str] | None = None,
    *,
    repository: str | None = None,
    ctx: MonitorContext | None = None,
    task_generation: list[str] | None = None,
    tasks_dir: Path | None = None,
    row_limit: int | None = None,
    on_match: Callable[[_TaskMatch, str | None], None] | None = None,
    _catalog: Callable[[], dict[str, FleetRepo]] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    global _TASK_STATE_CACHE, _LAST_TASKS_DIR_STR

    # Directory-only consumers must not build unrelated app stores or write
    # the SQLite index into the task records they are observing.
    persist_cache = tasks_dir is None
    resolved = resolve_context(ctx) if persist_cache else ctx
    tasks_dir = _tasks_dir(resolved) if tasks_dir is None else tasks_dir
    batch = collector_task_batch(tasks_dir)
    collecting = batch is not None
    if collecting:
        # The collector owns an in-memory projection. Don't deserialize a
        # second copy from SQLite or submit writes to the live task directory.
        persist_cache = False
    tasks_dir_str = str(tasks_dir)
    if persist_cache and tasks_dir_str != _LAST_TASKS_DIR_STR:
        _TASK_STATE_CACHE.clear()
        _TASK_STATE_CACHE.update(_load_task_cache_from_db(tasks_dir_str, resolved))
        _LAST_TASKS_DIR_STR = tasks_dir_str
    # Inserts and evictions belong to the persistent index together. A
    # directory-only scan must not consume either update without writing it.
    # It still reuses summaries it parsed itself, and it may read the
    # persistent cache without writing either store.
    directory_cache: dict[str, _TaskCacheEntry] | None = None
    if collecting:
        write_cache = {}  # No persistent or directory overlay beside CollectorTaskIndex.
    elif persist_cache:
        write_cache = _TASK_STATE_CACHE
    else:
        for stale_dir in [key for key in _DIRECTORY_TASK_STATE_CACHE if not os.path.isdir(key)]:
            _DIRECTORY_TASK_STATE_CACHE.pop(stale_dir, None)
        directory_cache = _DIRECTORY_TASK_STATE_CACHE.get(tasks_dir_str)
        if directory_cache is None:
            directory_cache = {}
            _DIRECTORY_TASK_STATE_CACHE[tasks_dir_str] = directory_cache
            # The app can reuse an existing index on its first routing read.
            # A missing or older index leaves the task files as the source.
            if resolved is not None and tasks_dir_str != _LAST_TASKS_DIR_STR:
                directory_cache.update(_load_task_cache_from_db(tasks_dir_str, resolved))
        # Sparse overlay over _TASK_STATE_CACHE: avoids copying all persisted
        # summaries on every directory-only scan while keeping SQLite untouched.
        write_cache = directory_cache

    repo_predicate = _normalize_repository_predicate(repository)
    allowed = _confirmed_slugs()
    catalog = _catalog if _catalog is not None else cache(_fleet_catalog)

    rows = _NewestTasks(row_limit)
    forwarded = 0
    if not tasks_dir.exists():
        if directory_cache is not None:
            directory_cache.clear()
        if task_generation is not None:
            task_generation.append("missing")
        return 0, []

    is_active_query = statuses == ACTIVE_TASK_STATUSES
    include_archive = statuses is None or bool(statuses & _FINISHED_DISPLAY_STATUSES)
    scanned_dirs = {tasks_dir_str}
    if include_archive:
        scanned_dirs.add(os.path.join(tasks_dir_str, TASK_ARCHIVE_DIR_NAME))

    # Compute the same inventory fingerprint in this single scan pass; withhold
    # it if the directory or any candidate record cannot be observed.
    gen_stamps: list[_TaskFileFingerprint] = []
    gen_newest_mtime_ns: int | None = None
    if task_generation is not None:
        with contextlib.suppress(OSError):
            gen_newest_mtime_ns = os.stat(tasks_dir).st_mtime_ns

    def _mark_generation_incomplete(_path: Path, _exc: OSError) -> None:
        nonlocal gen_newest_mtime_ns
        gen_newest_mtime_ns = None

    dirty_records: list[tuple] = []
    seen_paths: set[str] = set()

    inventory = batch.directories() if batch is not None else None
    # The iterator returns the index's original Path objects with cached hashes.
    # Rebuilding path.parent for each match costs more than the lookup itself.
    hot = inventory[tasks_dir].files if inventory is not None else {}
    archived = inventory[tasks_dir / TASK_ARCHIVE_DIR_NAME].files if inventory is not None and include_archive else {}
    for path, listed in iter_task_record_stats(
        tasks_dir,
        include_archive=include_archive,
        on_error=_mark_generation_incomplete if task_generation is not None else None,
    ):
        path_str = str(path)
        if not collecting:
            seen_paths.add(path_str)

        try:
            file_stat = listed or os.stat(path_str)
            if not collecting or gen_newest_mtime_ns is not None:
                fingerprint = _task_file_fingerprint(path.name, file_stat)
        except OSError:
            gen_newest_mtime_ns = None
            continue
        if gen_newest_mtime_ns is not None:
            gen_stamps.append(fingerprint)
            gen_newest_mtime_ns = max(gen_newest_mtime_ns, file_stat.st_mtime_ns)

        cached = None
        if persist_cache:
            cached = _TASK_STATE_CACHE.get(path_str)
        elif inventory is None:
            cached = write_cache.get(path_str) or _TASK_STATE_CACHE.get(path_str)

        summary: dict[str, Any] | None
        if inventory is not None:
            data = (hot.get(path) or archived[path]).data
            if not isinstance(data, dict):
                continue
            derived_status = display_status(data) or ""
            alive = False
            if derived_status == "running":
                derived_status, alive = _derived_task_status(data)
            if statuses is not None and derived_status not in statuses:
                continue
            claimed_repo = _authoritative_task_repository(data)
            summary = data
        elif cached is not None and cached[0] == fingerprint:
            _, summary, derived_status, alive, claimed_repo, pid = cached
            if summary is None:
                continue
            if is_active_query and derived_status not in statuses:
                continue
            if derived_status == "running" and pid:
                alive = _pid_alive(pid)
                if not alive:
                    derived_status = "zombie"
        else:
            try:
                task = _read_task_state(
                    path_str, resolved, tasks_dir=None if persist_cache else tasks_dir,
                    raise_read_errors=True, retain=False,
                )
            except OSError:
                # An I/O failure can recover without changing file metadata.
                # Do not turn it into an indefinitely cached absence, and do
                # not publish a generation that omits the unread record.
                gen_newest_mtime_ns = None
                continue
            except ValueError:  # a damaged record claim, cached as a miss below
                task = None
            if task is None:
                # Foreign or damaged records are misses too. Otherwise every
                # projection repeats their reads, parsing and retry sleeps while
                # holding the shared scan lock. A changed fingerprint retries.
                write_cache[path_str] = (fingerprint, None, "", False, None, None)
                continue
            derived_status, alive = _derived_task_status(task)
            claimed_repo = _authoritative_task_repository(task)
            pid = task.get("pid")
            pid_int = _task_pid(pid)
            summary = _task_summary(path, task)
            summary["_vis"] = _visibility_evidence(task)
            subst = summary["substitution"]
            linked_issues = summary.get("linked_issues")
            cached_tuple = (
                fingerprint,
                summary,
                derived_status,
                alive,
                claimed_repo,
                pid_int,
            )
            write_cache[path_str] = cached_tuple
            if persist_cache:
                subst_str = (
                    json.dumps(subst)
                    if isinstance(subst, dict)
                    else (str(subst) if subst is not None else None)
                )
                observations = _task_observations(summary)
                if summary["status"] in REFUSAL_STATUSES:
                    observations.setdefault("never_started_reason", None)
                dirty_records.append(
                    (
                        path_str,
                        file_stat.st_mtime,
                        summary["task_id"],
                        summary["status"],
                        derived_status,
                        pid_int,
                        1 if alive else 0,
                        summary["started_at"],
                        summary["duration_s"],
                        summary["agent"],
                        summary["model"],
                        summary["effort"],
                        summary["cli_version"],
                        subst_str,
                        claimed_repo,
                        summary["run_nonce"],
                        json.dumps(linked_issues) if linked_issues is not None else None,
                        json.dumps(recorded_model_accounting_fields(summary)),
                        json.dumps(fingerprint),
                        json.dumps({**observations, "_vis": summary["_vis"]}),
                    )
                )

        if statuses is not None and derived_status not in statuses:
            continue

        # Scope applies on raw task state only — never re-emit repository identity.
        if allowed is not None and (
            claimed_repo is None
            or claimed_repo.lower() not in allowed
            or (inventory is None and not _has_visibility_evidence(summary.get("_vis")))
            or telemetry_emit.record_visibility(
                summary if inventory is not None else summary["_vis"], repos=catalog(),
            ) != telemetry_emit.PUBLIC
        ):
            continue
        if repo_predicate is not None and (
            claimed_repo is None or claimed_repo != repo_predicate
        ):
            continue

        match = (summary, derived_status, alive, file_stat.st_mtime, path if collecting else None)
        if on_match is None:
            rows.add(match, claimed_repo)
        else:
            on_match(match, claimed_repo)
            forwarded += 1

    if task_generation is not None and gen_newest_mtime_ns is not None:
        task_generation.append(_format_inventory_token(gen_stamps, gen_newest_mtime_ns))

    # Records archived (#8625) or removed since the last scan leave the cache too.
    # Only directories this query scanned are judged, so a hot-only query never
    # evicts the archive entries an all-history query cached.
    vanished = [
        path for path in write_cache if path not in seen_paths and os.path.dirname(path) in scanned_dirs
    ]
    for vanished_path in vanished:
        del write_cache[vanished_path]
    if persist_cache and (dirty_records or vanished):
        _TASK_CACHE_WRITER.submit(_save_task_cache_entries, tasks_dir_str, dirty_records, vanished, resolved)

    if on_match is not None:
        return forwarded, []
    return rows.total, [_public_task_metadata(_task_summary_row(*match)) for match, _ in rows.newest()]


def list_delegate_tasks(
    *,
    status: Literal[
        "running", "done", "failed", "never_started", "timeout", "spawning",
        "needs_finalize", "no_deliverable", "crashed", "cancelled", "rate_limited", "dry_run", "all",
    ] = "all",
    limit: int = 50,
    repository: str | None = None,
    ctx: MonitorContext | None = None,
) -> dict[str, Any]:
    """List delegate task summaries.

    Optional *repository* is an internal exact-match predicate applied before
    total/count and limit slicing. Not exposed on the public HTTP query surface
    (Work passes the already-admitted public singleton via the Python loader).
    Returned rows keep the legacy summary shape and never include repository
    attribution fields. ``all`` and terminal statuses include records archived
    by ``stale_task_records`` (#8625), so ``total`` counts the full history.
    """
    task_limit = min(max(1, int(limit)), DELEGATE_PAGE_LIMIT)
    statuses: set[str] | None = None if status == "all" else {status}
    total, rows = _delegate_task_rows(statuses, repository=repository, ctx=ctx, row_limit=task_limit)
    return {"total": total, "tasks": rows}


def _public_task_metadata(task: dict[str, Any]) -> dict[str, Any]:
    """Keep accounting facts; selectors and substitution diagnostics are private.

    A stream lease's ``lease_id`` is the one random part of its exact envelope, so no served record carries one
    at any depth: a dispatch turn's envelope (``TURN_LEASE_KEY``), and any receipt that copied a lease, would let a
    loopback reader of this route renew or release that lease (machinery-infra#1659). The record keeps them.
    """
    private = {"substitution", "requested_selector", TURN_LEASE_KEY, "_vis"}
    public: dict[str, Any] = _without_lease_ids({key: value for key, value in task.items() if key not in private})
    if (allowed := _confirmed_slugs()) is not None:
        # A confirmed task can also mention a foreign issue or include diagnostic prose.
        public.pop("error", None)
        for name in _SEAT_FIELDS:
            public.pop(name, None)
        if "linked_issues" in public:
            public["linked_issues"] = [
                link for link in public["linked_issues"] if isinstance(link, dict)
                and isinstance(slug := link.get("repository"), str) and slug.isascii() and slug.lower() in allowed
            ]
    return public


def _without_lease_ids(value: Any) -> Any:
    """``value`` with every ``lease_id`` key dropped at any depth, keys in order; iterative, so depth is unbounded."""
    root: list[Any] = [None]
    pending: list[tuple[Any, Any, Any]] = [(value, root, 0)]
    while pending:
        item, parent, slot = pending.pop()
        if isinstance(item, dict):
            kept: dict[Any, Any] = {key: None for key in item if key != "lease_id"}
            parent[slot] = kept
            pending.extend((item[key], kept, key) for key in kept)
        elif isinstance(item, list):
            items: list[Any] = [None] * len(item)
            parent[slot] = items
            pending.extend((entry, items, index) for index, entry in enumerate(item))
        else:
            parent[slot] = item
    return root[0]


def get_delegate_task_detail(
    task_id: str,
    *,
    run_nonce: str | None = None,
    ctx: MonitorContext | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    path = _task_state_path(task_id, ctx)
    task = _read_task_state(path, ctx)
    archived = False
    if task is None:
        task = _read_task_state(_task_state_path(task_id, ctx, archived=True), ctx)
        archived = task is not None
    if task is None:
        return None, None, False

    if run_nonce is not None and task.get("run_nonce") != run_nonce:
        return task, None, True

    _, alive = _derived_task_status(task)
    result_text = None
    truncated = False
    if task.get("status") not in ACTIVE_TASK_STATUSES:
        result_file = task.get("result_file")
        if result_file:
            result_text = _read_result_file(str(result_file), ctx)
            if result_text is None and archived:
                # The record keeps the hot-directory path; the sidecar moved with it.
                archived_result = os.path.join(
                    _tasks_root(ctx), TASK_ARCHIVE_DIR_NAME, os.path.basename(str(result_file))
                )
                result_text = _read_result_file(archived_result, ctx)
            if result_text is not None:
                encoded = result_text.encode("utf-8")
                truncated = len(encoded) > RESULT_BYTES_LIMIT
                if truncated:
                    result_text = encoded[:RESULT_BYTES_LIMIT].decode("utf-8", errors="ignore")

    return task, {
        "task": _public_task_metadata({**task, **recorded_model_accounting_fields(task), **_task_observations(task),
                                       "status": display_status(task)}),
        "result": result_text,
        "result_truncated": truncated,
        "alive": alive,
    }, False


def _allowed_project_labels(
    catalog: Callable[[], dict[str, FleetRepo]],
    projects: config.MonitorProjects,
) -> frozenset[str]:
    return frozenset(
        label
        for repo in catalog().values()
        if (label := _project_display_name(repo.local_name, catalog, projects)) is not None
    )


def _recent_public_row(
    match: _TaskMatch,
    claimed_repo: str | None,
    catalog: Callable[[], dict[str, FleetRepo]],
    projects: config.MonitorProjects,
) -> dict[str, Any]:
    row = _public_task_metadata(_task_summary_row(*match))
    # Keep private/hidden repository local names out of /api/delegate/recent;
    # emit only the safe Monitor project display label (or None when hidden/unknown).
    repo_name = _registered_repo_name(claimed_repo, catalog)
    project_name = _project_display_name(repo_name, catalog, projects)
    if project_name is not None:
        row["project"] = project_name
    return row


def recent_finished_tasks(
    *,
    ctx: MonitorContext | None = None,
    limit: int = RECENT_FINISHED_LIMIT,
    _catalog: Callable[[], dict[str, FleetRepo]] | None = None,
) -> dict[str, Any]:
    """The last ``limit`` tasks that are no longer active, newest finish first."""
    # Select only the top ``limit`` rows before formatting public metadata so
    # historical scans never OPSEC-redact tens of thousands of discarded rows.
    catalog = _catalog if _catalog is not None else cache(_fleet_catalog)
    finished = _NewestTasks(limit, by_finish=True)
    attention = _NewestTasks(limit)

    def select(match: _TaskMatch, claimed: str | None) -> None:
        if match[1] in _FINISHED_DISPLAY_STATUSES:
            finished.add(match, claimed)
        # Count current unresolved statuses, never the legacy needs_finalize flag.
        elif match[1] in {"needs_finalize", "settling", "zombie"}:
            attention.add(match, claimed)

    _delegate_task_rows(None, ctx=ctx, on_match=select, _catalog=catalog)
    projects = config.monitor_projects()
    return {
        "total": finished.total,
        "tasks": [_recent_public_row(match, claimed, catalog, projects) for match, claimed in finished.newest()],
        "needs_attention": {
            "total": attention.total,
            "tasks": [_recent_public_row(match, claimed, catalog, projects) for match, claimed in attention.newest()],
        },
    }


def active_delegate_count(ctx: MonitorContext | None = None) -> int:
    count, _ = _delegate_task_rows(ACTIVE_TASK_STATUSES, ctx=ctx, row_limit=0)
    return count


def active_delegate_tasks(
    *,
    repository: str | None = None,
    ctx: MonitorContext | None = None,
    task_generation: list[str] | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Return active (running/spawning) task summaries.

    Optional *repository* filters task state before total construction. Internal
    only — the HTTP ``/active`` route remains unscoped for other Monitor consumers.
    Returned rows keep the legacy summary shape and never include repository
    attribution fields.
    ``task_generation`` receives the all-file fingerprint from this locked
    scan, or stays empty when the generation cannot be observed.
    An explicit ``tasks_dir`` reuses existing summaries without building an
    application context or updating the shared cache or persistent SQLite index.
    A supplied app context lets the scan seed those summaries from its index
    in read-only mode. Every summary still needs a matching file fingerprint.
    Summaries parsed for that directory, including files that are not task records,
    stay in memory and are reused while the file fingerprint matches.
    """
    total, active = _delegate_task_rows(
        ACTIVE_TASK_STATUSES, repository=repository, ctx=ctx, task_generation=task_generation, tasks_dir=tasks_dir,
    )
    return {"total": total, "tasks": active}


def _dir_token(path: Path) -> str:
    """Cheap generation for a directory: changes when entries are added or removed."""
    try:
        st = os.stat(path)
    except OSError:
        return "missing"
    return f"{st.st_mtime_ns}:{getattr(st, 'st_nlink', 0)}"


def _needs_public_scope(request: Request) -> bool:
    from .runtime_router import local_body_read_access_refusal  # noqa: PLC0415  # lazy-ok: import cycle

    # Snapshot middleware and the collector already own their render's visibility proof.
    return telemetry_reader.confirmed_public_pairs() is None and local_body_read_access_refusal(request) is not None


@contextlib.contextmanager
def _legacy_public_scope(ctx: MonitorContext) -> Iterator[None]:
    from . import git_hygiene_router  # noqa: PLC0415  # lazy-ok: import cycle

    confirmed = git_hygiene_router.confirmed_public_by_key(ctx)
    with telemetry_reader.public_visibility(confirmed):
        yield
    # A history scan can outlive the reading that authorized it.
    if confirmed and confirmed != git_hygiene_router.confirmed_public_by_key(ctx):
        raise HTTPException(status_code=503, detail="visibility_unconfirmed", headers={"Cache-Control": "no-store"})


@router.get("/tasks")
async def delegate_tasks(
    request: Request,
    status: Literal[
        "running", "done", "failed", "never_started", "timeout", "spawning",
        "needs_finalize", "no_deliverable", "crashed", "cancelled", "rate_limited", "dry_run", "all",
    ] = Query("all"),
    limit: int = Query(50, ge=1, le=DELEGATE_PAGE_LIMIT),
    ctx: MonitorContext = Depends(get_ctx),
):
    """Task summaries, newest first, served with their true age (``X-Snapshot-Age-S``)."""
    # All limits share the same ordered page for a status. Store at most one
    # page per status and app context, and slice it for the caller.
    key = f"delegate-tasks:{ctx.roots!r}:{status}"
    def load_page() -> dict[str, Any]:
        return list_delegate_tasks(status=status, limit=DELEGATE_PAGE_LIMIT, ctx=ctx)

    if _needs_public_scope(request):
        def load_public_page() -> dict[str, Any]:
            with _legacy_public_scope(ctx):
                return load_page()

        page, age = await asyncio.to_thread(load_public_page), 0.0
    elif telemetry_reader.confirmed_public_pairs() is not None or collector_task_batch(_tasks_dir(ctx)) is not None:
        # The collector is already the background refresh. A second SWR
        # thread would lose the batch and return the previous cycle's page.
        page, age = await asyncio.to_thread(load_page), 0.0
    else:
        page, age, _ = await cache_read_swr(key, DELEGATE_LIST_TTL_S, load_page)
    return JSONResponse(
        content={"total": page["total"], "tasks": page["tasks"][:limit]},
        headers=panel_values.snapshot_headers(age, DELEGATE_LIST_TTL_S),
    )



def _panel_task(
    raw: object,
    catalog: Callable[[], dict[str, FleetRepo]],
    projects: config.MonitorProjects | None = None,
    model: Callable[[object], str | None] = panel_values.model,
) -> dict[str, Any]:
    """Task accounting with dispatcher-valid identifiers; no diagnostic prose."""
    row = panel_values.mapping(raw)
    out = panel_values.scalars(
        row, numbers=("age_s", "duration_s", "commits_ahead", "returncode"),
        flags=("alive", "worktree_dirty_on_exit", "change_audit_alert"), times=("started_at", "finished_at", "updated_at"),
    )
    account = row.get("codex_account")
    if account is None and row.get("agent") == "codex":
        account = DEFAULT_CODEX_ACCOUNT
    elif isinstance(account, str):
        account = CODEX_ACCOUNT_ALIASES.get(account, account)
    repo_name = _registered_repo_name(row.get("repo"), catalog)
    resolved_projects = projects if projects is not None else config.monitor_projects()
    if repo_name is not None:
        project_name = _project_display_name(repo_name, catalog, resolved_projects)
    else:
        raw_project = row.get("project")
        project_name = (
            raw_project
            if isinstance(raw_project, str) and raw_project in _allowed_project_labels(catalog, resolved_projects)
            else None
        )
    out.update({
        "task_id": panel_values.task_reference(row.get("task_id")),
        "owner": panel_values.task_reference(row.get("owner")),
        "deputy": panel_values.task_reference(row.get("deputy")),
        "agent": panel_values.choice(row.get("agent"), panel_values.AGENTS, "unknown"),
        "model": model(row.get("model")),
        "observed_model": model(row.get("observed_model")),
        "status": panel_values.choice(row.get("status"), TASK_STATUSES, "unknown"),
        "push_state": panel_values.choice(row.get("push_state"), {"pushed", "unpushed", "unknown"}, "unknown"),
        "claude_account": panel_values.choice(row.get("claude_account"), {"a", "b"}),
        "codex_account": panel_values.choice(account, CODEX_ACCOUNT_LABELS),
        "agy_account": panel_values.choice(row.get("agy_account"), AGY_ACCOUNT_LABELS),
        "research_role": panel_values.choice(row.get("research_role"), {
            "implementer", "reviewer", "quality", "researcher", "orchestrator", "author", "driver", "recon",
        }),
        "repo": repo_name,
        "project": project_name,
        "reason_code": "task_failed" if row.get("error") else None,
    })
    if out["status"] == NEVER_STARTED:
        out["reason_code"] = panel_values.choice(row.get("never_started_reason"), frozenset(StartRefusal))
    pr = row.get("delivery_pr")
    out["delivery_pr"] = pr if isinstance(pr, str) and re.fullmatch(r"#[1-9][0-9]{0,8}", pr) else None
    if panel_values.choice(row.get("priority"), {queue.OWNER_PRIORITY}) == queue.OWNER_PRIORITY:
        out["priority"] = queue.OWNER_PRIORITY
    return out


def _panel_tasks(raw: object) -> dict[str, Any]:
    payload = panel_values.mapping(raw)
    # Resolve the current registry once for each response that names a repo, and the model catalog likewise.
    catalog = cache(_fleet_catalog)
    projects, model = config.monitor_projects(), panel_values.model_reader()
    result: dict[str, Any] = {"total": panel_values.number(payload.get("total")),
              "tasks": [_panel_task(row, catalog, projects, model) for row in panel_values.rows(payload.get("tasks"), 500)]}
    if "needs_attention" in payload:
        attention = panel_values.mapping(payload["needs_attention"])
        result["needs_attention"] = {
            "total": panel_values.number(attention.get("total")),
            "tasks": [_panel_task(row, catalog, projects, model) for row in panel_values.rows(attention.get("tasks"), 500)],
        }
    return result


def _panel_line(line: dict[str, Any] | None) -> dict[str, Any] | None:
    """The account beside its even line at the start's last full check, or why that line is unknown."""
    if not isinstance(line, dict):
        return None
    codes = {key: line[key] for key in ("meter", "unknown")
             if isinstance(line.get(key), str) and re.fullmatch(r"[a-z0-9_:+]{1,64}", line[key])}  # never free text
    return {**codes, **panel_values.scalars(line, numbers=("used_pct", "line_pct"), times=("starts_at",))}


def _panel_owner_place(wait: object) -> dict[str, Any]:
    """Allow only task references and a timestamp from the local queue or a peer's report."""
    if not isinstance(wait, dict):
        return {}
    holders = wait.get("holders")
    return {"owner_place": {
        "holders": [ref for value in holders[:queue.MAX_OWNER_TASKS] if (ref := panel_values.task_reference(value)) is not None]
        if isinstance(holders, list) else [],
        "since": panel_values.timestamp(wait.get("since")),
    }}


def _panel_queue(ctx: MonitorContext) -> list[dict[str, Any]]:
    """The starts that wait for host capacity, first in line first."""
    return [{
        "task_id": panel_values.task_reference(row["task_id"]),
        "agent": panel_values.choice(row["agent"], panel_values.AGENTS, "unknown"),
        "model": panel_values.model(row["model"]),
        "priority": panel_values.choice(row["priority"], {queue.OWNER_PRIORITY, "review", "ordinary", "prepared"}, "ordinary"),
        **panel_values.scalars(row, numbers=("position", "tries"), flags=("waiter_alive", "cancelling"), times=("queued_at",)),
        "age_s": panel_values.observation_age_s(row["queued_at"]),
        "limits": [limit for limit in row["limits"] if re.fullmatch(r"[a-z_]{1,64}", limit)],  # codes, never free text
        "line": _panel_line(row["line"]),
        **_panel_owner_place(row.get("owner_place")),
    } for row in queue.rows(_tasks_dir(ctx), include_owner_places=True)]


# Sync handlers run in the thread pool: a read that wakes a dormant snapshot
# may wait for its fresh collection, which must never block the event loop.
@router.get("/active")
def delegate_active(request: Request, ctx: MonitorContext = Depends(get_ctx), view: str | None = None):
    with _legacy_public_scope(ctx) if _needs_public_scope(request) else contextlib.nullcontext():
        return _active_response(ctx, view)


def _active_response(ctx: MonitorContext, view: str | None):
    if (allowed := _confirmed_slugs()) is not None:
        # The local periodic projection has already dropped authoritative repository claims.
        payload, age = _active_snapshot_tasks(ctx, allowed=allowed), 0.0
    else:
        payload, age = read_periodic_snapshot_in_snapshot_mode(ctx, active_snapshot(ctx))
    panel = _panel_tasks(payload)
    if view == "monitor":
        fields = ("agent", "model", "observed_model", "claude_account", "codex_account", "agy_account",
                  "age_s", "started_at")
        # Home summarizes workers. Fleet keeps the task and repository inventory.
        panel = {"total": panel["total"], "tasks": [
            {field: task[field] for field in fields if field in task} for task in panel["tasks"]
        ]}
    # Local reads only: there is no proof here that a queued start's repository is public.
    elif allowed is None and (queued := _panel_queue(ctx)):
        panel["queued"] = queued
    return JSONResponse(content=panel, headers=panel_values.snapshot_headers(age, 60.0))


@router.get("/recent")
def delegate_recent(request: Request, ctx: MonitorContext = Depends(get_ctx)):
    """The most recently finished tasks, newest first, from a 30 s background snapshot."""
    with _legacy_public_scope(ctx) if _needs_public_scope(request) else contextlib.nullcontext():
        if telemetry_reader.confirmed_public_pairs() is not None:
            payload, age = recent_finished_tasks(ctx=ctx), 0.0
        else:
            payload, age = read_periodic_snapshot_in_snapshot_mode(ctx, recent_snapshot(ctx))
        return JSONResponse(
            content=_panel_tasks(payload),
            headers=panel_values.snapshot_headers(age, RECENT_SNAPSHOT_STALE_AFTER_S),
        )


@router.get("/tasks/{task_id}")
async def delegate_task_detail(
    task_id: str,
    request: Request,
    run_nonce: str | None = Query(None),
    ctx: MonitorContext = Depends(get_ctx),
):
    from .runtime_router import local_body_read_refusal_response  # noqa: PLC0415  # lazy-ok: import cycle

    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal

    task, response, nonce_mismatch = await asyncio.to_thread(
        get_delegate_task_detail,
        task_id,
        run_nonce=run_nonce,
        ctx=ctx,
    )
    if nonce_mismatch:
        raise HTTPException(
            status_code=409,
            detail=f"Task run_nonce mismatch: expected {run_nonce!r}, got {task.get('run_nonce')!r}",
        )
    if task is None or response is None:
        raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
    return response
