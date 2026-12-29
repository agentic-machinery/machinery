"""Report and expire settled dispatch task families under the task-store locks."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import stat
import subprocess
import time
import uuid
import zipfile
import zlib
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.api import model_stats_rows, page_history
from lu_machinery.common.nofollow_walk import ComponentOpenError
from lu_machinery.common.task_log_io import (
    COMPRESS_TMP_RE as _COMPRESS_TMP_RE,
)
from lu_machinery.common.task_log_io import (
    compress_task_log_below,
)
from lu_machinery.common.task_log_io import (
    entry_identity as _entry_identity,
)
from lu_machinery.common.task_scratch import ContainmentError, _rmdir_held, _rmtree_fd, fd_mount_id, mount_points
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.config_layer import ConfigLayerError, load_config, load_config_data
from lu_machinery.control_plane import driver_tracker
from lu_machinery.dispatcher import scratch, store, worker
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.fleet import regenerable_output
from lu_machinery.fleet.pr_owner_check import fetch_open_prs
from lu_machinery.hygiene.batch_state_retention import RETENTION_LIST, load_holds
from lu_machinery.maintenance import task_artifact_pack
from lu_machinery.orchestration import (
    dispatch_admission,
    fleet_repos,
    issue_stream_audit,
    release_pause,
    task_lifecycle,
)
from lu_machinery.orchestration.dead_worker_state import worker_liveness
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from lu_machinery.orchestration.task_record_store import (
    _DISPATCHER_SIDECAR_SUFFIXES,
    _REDISPATCH_ARCHIVED_STEM_RE,
    _V2_TASK_ID_RE,
    ARCHIVE_DIR_NAME,
    _routine_kind,
    candidate_task_record_names,
    parse_task_record,
    task_archive_lock,
)

DEFAULT_MIN_AGE_DAYS = 7
DEFAULT_RECORD_AGE_DAYS = 30
DEFAULT_INPUTS_AGE_DAYS = 1
DEFAULT_NIGHTLY_HOUR_UTC = 3
_POLICY = "1"
_SIDE_DIRS = frozenset({".inputs", ".artifacts", ".evidence", ".snapshots"})
_RECORD = "record"
_RESULT = ".result"
_LOCK = ".json.lock"
_COMPRESS_TMP = "compress_tmp"
_SUFFIXES = tuple(sorted(_DISPATCHER_SIDECAR_SUFFIXES, key=len, reverse=True))
_ORPHAN_SIDECARS = (frozenset(_SUFFIXES) - {_LOCK, _RESULT}) | {"stream_log"}
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_STAMPED_SNAPSHOTS = re.compile(r"(?P<base>.+)\.snapshots\.(?P<tag>\d{8}T\d{6}\d*Z(?:\.\d+)?)\.archived")
_REVIEW_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RUN_NONCE = re.compile(r"[a-f0-9]{32}")
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{2,63}(?=:)")
_RAW_STREAM_LOG = re.compile(r"(.+)\.(?:stdout|stderr)\.log")
_LOG_NAME = re.compile(r"(.+)\.(?:(?:stdout|stderr)\.log(?:\.gz)?|[a-f0-9]{32}\.sources\.jsonl)")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# Bound descriptors and time spent holding the archive lock during large sweeps.
_LOCK_BATCH_SIZE = 64
_MAX_RECORD_BYTES = scratch.REFERENCE_BYTES


def compression_settings(settings: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    """Use the same validated snapshot as the rest of the sweep when supplied."""
    if settings is None:
        settings = load_config_data("task_log_retention.yaml")
    data: Mapping[str, Any] = settings["compression"]
    return data


def _open_child(parent_fd: int, name: str, stack: ExitStack) -> int | None:
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    stack.callback(os.close, fd)
    return fd


def _lock_task(parent_fd: int, task_id: str, *, apply: bool, stack: ExitStack) -> str | None:
    """Use dispatch's stable task-state lock without waiting behind a settling task."""
    flags = (os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK) if apply else _READ_FLAGS
    try:
        fd = os.open(f"{task_id}.json.lock", flags, 0o600, dir_fd=parent_fd)
    except FileNotFoundError:
        return "task_lock_unknown" if apply else None  # Dry runs never create lock files.
    except OSError:
        return "task_lock_unknown"
    locked = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "task_lock_unknown"
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(fd), os.stat(f"{task_id}.json.lock", dir_fd=parent_fd, follow_symlinks=False)):
            return "task_lock_unknown"
        locked = True
    except BlockingIOError:
        return "task_lock_busy"
    except OSError:
        return "task_lock_unknown"
    else:
        stack.callback(os.close, fd)
        return None
    finally:
        # The batch owns only successfully locked descriptors.
        if not locked:
            os.close(fd)


def _record_names(names: list[str], task_id: str) -> tuple[str, ...]:
    # All candidate names start with <id>. and '/' immediately follows '.' in ASCII.
    return candidate_task_record_names(task_id, names[bisect_left(names, task_id + "."):bisect_left(names, task_id + "/")])


def _retention_hold(record: dict) -> str | None:
    if store.retention_hold_error(record):
        return "retention_hold_invalid"
    return "retention_hold" if record.get("worktree_retention_hold") is True else None


def _record_settlement(record: dict, latest_cutoff: float) -> tuple[str | None, datetime | None]:
    if reason := _retention_hold(record):
        return reason, None
    status = record.get("status")
    if not isinstance(status, str) or status not in store.TERMINAL:
        return "task_not_settled", None
    finished = record.get("finished_at")
    if not isinstance(finished, str):
        return "task_finish_unknown", None
    try:
        when = datetime.fromisoformat(finished)
        if when.tzinfo is None:
            return "task_finish_unknown", None
        if when.timestamp() > latest_cutoff:
            return "task_too_recent", None
    except (ValueError, OverflowError, OSError):
        return "task_finish_unknown", None
    try:
        launch_mode, pid = record.get("launch_mode"), record.get("pid")
        # Only a scope proves that descendants which left the process group have exited.
        no_scope = launch_mode != "scope"
        launched = launch_mode is not None or pid is not None or record.get("provider_pgid") is not None
        if (record.get("admission_hold") is not None or (no_scope and launched)
                or (pid is not None and worker_liveness(record) is not False)
                or worker._provider_alive(record) is not False):
            return "task_liveness_unproven", None
    except (AttributeError, OSError, TypeError, ValueError, OverflowError):
        return "task_liveness_unproven", None
    return None, when


def _task_id(value: object) -> bool:
    return isinstance(value, str) and _V2_TASK_ID_RE.fullmatch(value) is not None and ".." not in value


def _read_record(parent_fd: int, name: str) -> tuple[dict | None, str]:
    fd = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECORD_BYTES:
            raise ValueError("unreadable task record")
        raw = stream.read(_MAX_RECORD_BYTES + 1)
    if len(raw) > _MAX_RECORD_BYTES:
        raise ValueError("oversized task record")
    return parse_task_record(Path(name), raw), hashlib.sha256(raw).hexdigest()


def _record_ids(name: str) -> set[str]:
    """All possible identities for a damaged record with a collision stamp."""
    stem = name.removesuffix(".json")
    ids = {stem}
    while match := _REDISPATCH_ARCHIVED_STEM_RE.fullmatch(stem):
        stem = match["base"]
        ids.add(stem)
    return {task_id for task_id in ids if _task_id(task_id)}


def _reference_tokens(text: str) -> set[str]:
    """Match whole task IDs and task filenames, including receipt paths in prose."""
    tokens = set(_TOKEN.findall(text))
    tokens.update(token.rstrip(".") for token in tuple(tokens))
    for token in tuple(tokens):
        for suffix in (*_SUFFIXES, ".json"):
            if token.endswith(suffix):
                if suffix == ".json":
                    tokens.update(_record_ids(token))
                else:
                    tokens.add(token.removesuffix(suffix))
        if match := _LOG_NAME.fullmatch(token):
            tokens.add(match[1])
        if match := _STAMPED_SNAPSHOTS.fullmatch(token):
            tokens.add(match["base"])
    return tokens


def _json_references(value: object) -> set[str]:
    if isinstance(value, str):
        return _reference_tokens(value)
    if isinstance(value, dict):
        return set().union(*(_json_references(child) for child in (*value, *value.values())))
    if isinstance(value, list):
        return set().union(*(_json_references(child) for child in value))
    return set()


def _tracker_refs() -> set[str]:
    """Take one read-only database snapshot of the active tracker references."""
    import psycopg

    try:
        return _tracker_snapshot()
    except psycopg.Error as error:
        raise ValueError("driver state unavailable") from error


def _tracker_snapshot() -> set[str]:
    with driver_tracker.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        items = conn.execute(
            "SELECT statement, source_ref, done_when FROM driver_state.item i "
            "WHERE i.status NOT IN ('done','dropped') AND (i.kind <> 'handoff_note' OR i.id IN ("
            "SELECT DISTINCT ON (lane) id FROM driver_state.item "
            "WHERE kind='handoff_note' AND status NOT IN ('done','dropped') "
            "ORDER BY lane, created_utc DESC, id DESC))"
        ).fetchall()
        links = conn.execute(
            "SELECT l.ref FROM driver_state.link l JOIN driver_state.item i ON i.id=l.item_id "
            "WHERE i.status NOT IN ('done','dropped') AND l.kind='task'"
        ).fetchall()
        evidence = conn.execute(
            "SELECT e.claim, e.command, e.excerpt FROM driver_state.evidence e "
            "JOIN driver_state.item i ON i.id=e.item_id WHERE i.status NOT IN ('done','dropped')"
        ).fetchall()
    return {row["ref"] for row in links} | _json_references(items) | _json_references(evidence)


def _ledger_refs(task_root: Path, active_slugs: dict[str, str]) -> set[str]:
    root = task_root.parent.parent / ".agent" / "task-lifecycle"
    try:
        children = list(root.iterdir())
    except FileNotFoundError:
        return set()
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("unsafe lifecycle root")
    ledgers: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for directory in children:
        mode = directory.lstat().st_mode
        if stat.S_ISREG(mode):
            continue  # Ledgers live only at <root>/<repository>/issue-N.json; a file here is none.
        if not stat.S_ISDIR(mode):
            raise ValueError("unsafe lifecycle repository directory")
        for path in directory.iterdir():
            match = re.fullmatch(r"issue-([1-9][0-9]*)\.json", path.name)
            if match is None:
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("unsafe lifecycle ledger")
            ledger = task_lifecycle.load_lifecycle(path)
            identity = ledger["identity"]
            number = int(match[1])
            slug = identity["repository"].casefold()
            canonical = task_lifecycle.issue_lifecycle_path(task_root.parent.parent, identity["repository"], number)
            if identity["github_issue_number"] != number or path != canonical or slug not in active_slugs:
                raise ValueError("unbound lifecycle ledger")
            ledgers[active_slugs[slug]].append((number, ledger))
    refs: set[str] = set()
    for slug, rows in ledgers.items():
        # A capped open-issue listing cannot prove the status of an omitted ledger.
        issues = issue_stream_audit.fetch_open_issues(repo_slug=slug)
        open_numbers = {issue["number"] for issue in issues}
        if len(issues) >= 500:
            states, unavailable = issue_stream_audit.fetch_issue_states(
                {number for number, _ in rows}, known_open_issue_numbers=open_numbers, repo_slug=slug,
            )
            if unavailable or any(states.get(number) not in {"OPEN", "CLOSED"} for number, _ in rows):
                raise ValueError("lifecycle issue state unavailable")
            open_numbers.update(number for number, state in states.items() if state == "OPEN")
        for number, ledger in rows:
            if number in open_numbers:
                refs.update(_json_references(ledger))
    return refs


def _stats_runs(task_root: Path, *, apply: bool) -> set[tuple[str, str]]:
    batch_root = task_root.parent
    # read_rows deliberately returns only the most recent row for a task ID.
    # Older nonces still have durable rows and can coexist with a hot retry.
    path = model_stats_rows.rows_path(batch_root)
    runs: set[tuple[str, str]] = set()
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("unsafe model stats ledger")
            for line in stream:
                # A damaged row (a torn append included) proves no run, the same as the ledger's own
                # reader. Only a proven row lets a family go, so skipping one keeps its family
                # (model_stats_missing).
                try:
                    row = model_stats_rows._load_line(line)
                except (ValueError, RecursionError):
                    continue
                if (not isinstance(row, dict) or row.get("schema") != model_stats_rows.ROW_SCHEMA
                        or not _task_id(row.get("task_id")) or not model_stats_rows._well_formed(row)):
                    continue
                nonce = row.get("run_nonce")
                if nonce:
                    runs.add((row["task_id"], nonce))
    # Both modes plan from the same existing evidence. Rows repaired by an
    # apply run can qualify their families on the following pass.
    counts = model_stats_rows.backfill(task_root, batch_root, dry_run=not apply)
    if counts.get("unreadable"):
        raise ValueError("model stats backfill incomplete")
    return runs


def _review_receipts(task_root: Path) -> set[tuple[str, str]]:
    path = state_paths.review_receipts_dir(task_root.parent.parent)
    receipts: set[tuple[str, str]] = set()
    with ExitStack() as root:
        try:
            fd = os.open(path, _DIR_FLAGS)
        except FileNotFoundError:
            return receipts
        root.callback(os.close, fd)
        for review in os.listdir(fd):
            if not _REVIEW_COMPONENT.fullmatch(review):
                continue
            with ExitStack() as review_dir:
                mode = os.stat(review, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISREG(mode):
                    continue  # The review server's own diagnostics file: it holds no receipt.
                if not stat.S_ISDIR(mode):
                    raise ValueError("unsafe review receipt directory")
                child = _open_child(fd, review, review_dir)
                if child is None:
                    raise ValueError("review receipt directory changed")
                for name in os.listdir(child):
                    attempt = name.removesuffix(".jsonl")
                    if (name != attempt and _REVIEW_COMPONENT.fullmatch(attempt)
                            and stat.S_ISREG(os.stat(name, dir_fd=child, follow_symlinks=False).st_mode)):
                        receipts.add((review, attempt))
    return receipts


@dataclass
class KeepSet:
    prs: dict[str, set[int]] = field(default_factory=dict)
    branches: dict[str, set[str]] = field(default_factory=dict)
    pr_task_refs: set[str] = field(default_factory=set)
    tracker: set[str] = field(default_factory=set)
    lifecycle: set[str] = field(default_factory=set)
    pauses: set[str] = field(default_factory=set)
    receipts: set[tuple[str, str]] = field(default_factory=set)
    stats: set[tuple[str, str]] = field(default_factory=set)
    holds: list[tuple[str, ...]] = field(default_factory=list)
    published_roots: regenerable_output.PublishedArtifactRoots = field(default_factory=regenerable_output.PublishedArtifactRoots)
    withheld: str = "none"
    withheld_error: str = "none"

    def reference_reason(self, task_id: str, *, inputs_only: bool = False, skip_tracker: bool = False) -> str | None:
        if not inputs_only and task_id in self.pr_task_refs:
            return "open_pr"
        if not inputs_only and not skip_tracker and task_id in self.tracker:
            return "driver_state"
        if task_id in self.lifecycle:
            return "open_issue_lifecycle"
        if task_id in self.pauses:
            return "release_pause"
        return None

    def record_reason(
        self, task_id: str, record: dict, *, inputs_only: bool = False, skip_tracker: bool = False,
    ) -> str | None:
        if not inputs_only and self._record_has_open_pr(record):
            return "open_pr"
        if reason := self.reference_reason(task_id, inputs_only=inputs_only, skip_tracker=skip_tracker):
            return reason
        attempt = record.get("review_attempt")
        if attempt is not None:
            if not isinstance(attempt, dict):
                return "review_receipt_missing"
            pair = (attempt.get("review_id"), attempt.get("attempt_id"))
            if not all(isinstance(part, str) for part in pair) or pair not in self.receipts:
                return "review_receipt_missing"
        nonce = record.get("run_nonce")
        if not isinstance(nonce, str) or not _RUN_NONCE.fullmatch(nonce) or (task_id, nonce) not in self.stats:
            return "model_stats_missing"
        return None

    def _record_has_open_pr(self, record: dict) -> bool:
        options = model_stats_rows._options(record)
        repos = [record.get("repository"), record.get("repository_id"), record.get("repo"), options.get("repo")]
        keys = {str(repo).casefold() for repo in repos if isinstance(repo, (int, str))}
        known = keys & self.prs.keys()
        if not known:
            known = set(self.prs)
        numbers = (record.get("pr"), options.get("pr"), record.get("pr_number"))
        branches = tuple(fields.get(key) for fields in (record, options)
                         for key in ("branch", "worktree_branch", "review_branch", "publish_branch"))
        return any((any(type(n) is int and n in self.prs[key] for n in numbers)
                    or any(isinstance(b, str) and b in self.branches[key] for b in branches)) for key in known)


def _keep_set(task_root: Path, *, apply: bool) -> KeepSet:
    keep = KeepSet()
    source = "open_prs"
    try:
        repos = load_fleet_repos()
        if not repos:
            raise ValueError("empty fleet registry")
        active_slugs = {}
        for key, repo in repos.items():
            slug = fleet_repos.resolve_active_fleet_repo(key, repos=repos).active_github
            prs = fetch_open_prs(slug)
            numbers = {row["number"] for row in prs}
            branches = {row["headRefName"] for row in prs}
            for row in prs:
                keep.pr_task_refs.update(_reference_tokens(row["headRefName"]))
                if isinstance(title := row.get("title"), str):
                    keep.pr_task_refs.update(_reference_tokens(title))
            aliases = (key, *repo.slugs) if repo.repository_id is None else (key, *repo.slugs, str(repo.repository_id))
            for alias in aliases:
                keep.prs[alias.casefold()] = numbers
                keep.branches[alias.casefold()] = branches
            active_slugs.update({alias.casefold(): slug for alias in repo.slugs})
        source = "driver_state"
        keep.tracker = _tracker_refs()
        source = "issue_lifecycle"
        keep.lifecycle = _ledger_refs(task_root, active_slugs)
        source = "release_pause"
        keep.pauses = {task_id for pause in release_pause.inspect_active_pauses(task_root) for task_id in pause["targets"]}
        source = "review_receipts"
        keep.receipts = _review_receipts(task_root)
        source = "retention_list"
        keep.holds = [entry["parts"][1:] for entry in load_holds(RETENTION_LIST) if entry["parts"][0] == "tasks"]
        source = "model_stats"
        keep.stats = _stats_runs(task_root, apply=apply)
        keep.published_roots = regenerable_output.PublishedArtifactRoots.discover(repos, state_anchor=task_root.parent.parent)
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError, release_pause.ReleasePauseError,
            task_lifecycle.LifecycleError) as error:
        keep.withheld, keep.withheld_error = source, _error_code(error)
    return keep


def _error_code(error: BaseException) -> str:
    """Why a pass was withheld, for the public journal: a leading ``CODE:`` token, else the exception class.

    Never the message itself, which can carry private detail.
    """
    match = _ERROR_CODE.match(str(error))
    return match[0] if match else type(error).__name__


@dataclass
class Entry:
    parent: str
    name: str
    kind: str
    task_id: str | None
    info: os.stat_result
    allocated: int
    inodes: int = 1
    logical: int = 0
    state: str = "unknown"
    reason: str = "unrecognized_name"
    newest: str | None = None
    compress_eligible: bool = False
    tracker_compressible: bool = False
    compress_reason: str = "not_applicable"
    pack_net: int = 0
    artifact_kinds: set[str] | None = None
    old_artifacts: bool = False
    packed_files: dict[str, tuple[int, ...]] | None = None
    artifact_fingerprint: tuple[tuple[str, tuple[int, ...]], ...] | None = None

    @property
    def path(self) -> Path:
        return Path(self.parent) / self.name


def _is_raw_stream_log(entry: Entry) -> bool:
    return (
        entry.parent == "logs"
        and entry.kind == "stream_log"
        and _RAW_STREAM_LOG.fullmatch(entry.name) is not None
    )


def _measure_tree(
    fd: int, path: Path, mounts: frozenset[str], seen: set[tuple[int, int]], root: os.stat_result,
    *, orphan_mount: int | None = None, kinds: set[str] | None = None,
) -> tuple[int, int, int, float]:
    """Measure without following links and refuse trees containing a mount."""
    allocated = count = logical = 0
    newest_mtime = root.st_mtime
    for name in os.listdir(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if info.st_dev != root.st_dev or str(path / name) in mounts:
            raise OSError("task tree contains a mount")
        if orphan_mount is not None and not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise OSError("orphan task tree contains an unsafe entry type")
        if kinds is not None and stat.S_ISREG(info.st_mode):
            kinds.add(task_artifact_pack.MEDIA.get(Path(name).suffix.lower(), "other"))
        newest_mtime = max(newest_mtime, info.st_mtime)
        allocated += _allocated(info, seen)
        count += 1
        logical += info.st_size if stat.S_ISREG(info.st_mode) else 0
        if stat.S_ISDIR(info.st_mode):
            with ExitStack() as stack:
                child = _open_child(fd, name, stack)
                if child is None:
                    raise FileNotFoundError(name)
                if orphan_mount is not None:
                    held = os.fstat(child)
                    if _entry_identity(held) != _entry_identity(info) or fd_mount_id(child) != orphan_mount:
                        raise OSError("task tree changed or crossed a mount")
                size, inodes, content, mtime = _measure_tree(
                    child, path / name, mounts, seen, info, orphan_mount=orphan_mount, kinds=kinds,
                )
                allocated += size
                count += inodes
                logical += content
                newest_mtime = max(newest_mtime, mtime)
    return allocated, count, logical, newest_mtime


def _allocated(info: os.stat_result, seen: set[tuple[int, int]]) -> int:
    if stat.S_ISDIR(info.st_mode) or info.st_nlink <= 1:
        return info.st_blocks * 512
    key = info.st_dev, info.st_ino
    if key in seen:
        return 0
    seen.add(key)
    return info.st_blocks * 512


@dataclass
class _Handoffs:
    """Collect cross-task references once during inventory, before expiry can remove a prompt."""

    by_task: dict[str, list[str]] = field(default_factory=dict)
    packing: bool = False
    complete: bool = True
    packet_digests: set[str] = field(default_factory=set)
    pages: int = 0
    page_refs: set[str] = field(default_factory=set)
    page_tasks: set[str] = field(default_factory=set)

    def read_pages(self, batch: Path) -> None:
        """Page history can retain a path long after the original prompt has expired."""
        root = batch / page_history.DIR_NAME
        try:
            folders = list(root.iterdir())
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise ValueError("unsafe page history")
        for folder in folders:
            if folder.is_symlink():
                raise ValueError("unsafe page folder")
            if not folder.is_dir():
                continue
            for path in folder.iterdir():
                if path.suffix == ".json":
                    if not stat.S_ISREG(path.lstat().st_mode):
                        raise ValueError("unsafe page record")
                    page = page_history.read(batch, f"{folder.name}/{path.stem}")
                    self.pages += 1
                    self.page_tasks.update(row["task_id"] for row in page["tasks"] if _task_id(row.get("task_id")))
                    # Scan decoded fields. JSON escapes can join a newline or tab to the task ID.
                    for token in _json_references(page):
                        stem, _, suffix = token.rpartition(".")
                        if suffix == "result" and _task_id(stem):
                            self.page_tasks.add(stem)
                        elif suffix == "artifacts" and _task_id(stem):
                            self.page_refs.add(stem)

    def add(self, text: str, owner: str) -> None:
        text = scratch.reference_text(text)
        if ".artifacts/" not in text:
            return
        for line in text.splitlines():
            # Only the task ID immediately before a literal suffix can name a source.
            sources = set()
            for suffix in re.finditer(r"\.artifacts/", line):
                prefix = line[max(0, suffix.start() - 129):suffix.start()]  # ID and its left boundary
                match = re.search(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9][A-Za-z0-9_.-]{0,127})\Z", prefix)
                if match and match[1] != owner:
                    sources.add(match[1])
            for source in sources:
                self.by_task.setdefault(source, []).append(line)


def _reader_hold(task_id: str, records: dict[tuple[str, str], tuple[dict, str]], handoffs: _Handoffs) -> str | None:
    if not records:
        return "task_record_missing"
    if not handoffs.complete:
        return "artifact_references_unavailable"
    for record, _ in records.values():
        role = record.get("orchestrator")
        if role is not None and (not isinstance(role, dict) or role.get("stream")):
            return "coordinator"
    # Installation metrics, shift successors and the documented lesson ledger replay.
    if (task_id in handoffs.by_task or task_id in handoffs.page_refs
            or task_id.startswith(("cto-install", "cto-opus56-install", "cto-shipper", "cto-finish-"))
            or task_id == "turn-cards-1-ledger-sol"):
        return "artifact_reader"
    return None


def _classify(parent: str, fd: int, name: str, handoffs: _Handoffs) -> tuple[str, str | None]:
    if parent == "logs":
        if match := _LOG_NAME.fullmatch(name):
            return ("stream_log", match[1]) if _task_id(match[1]) else ("unknown", None)
        if match := _COMPRESS_TMP_RE.fullmatch(name):
            return (_COMPRESS_TMP, match[1]) if _task_id(match[1]) else ("unknown", None)
        return "unknown", None
    if name.endswith(".json"):
        try:
            record, _ = _read_record(fd, name)
        except (OSError, ValueError):
            # A receipt suffix can also be the suffix of a legitimate task
            # ID. Unreadable bytes cannot establish which writer owns it.
            return "unknown", None
        if record is not None:
            task_id = record.get("task_id")
            if _task_id(task_id) and task_id in _record_ids(name):
                handoffs.add(json.dumps(record, ensure_ascii=False), task_id)
                return _RECORD, task_id
            return "unknown", None
    if match := _STAMPED_SNAPSHOTS.fullmatch(name):
        return ".snapshots", f"{match['base']}.{match['tag']}.archived"
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            task_id = name.removesuffix(suffix)
            if _task_id(task_id):
                return suffix, task_id
    return _routine_kind(name) or "unknown", None


def _inventory(task_root: Path, fds: dict[str, int], mounts: frozenset[str], handoffs: _Handoffs) -> list[Entry]:
    entries = []
    seen: set[tuple[int, int]] = set()
    info = os.fstat(fds[""])
    entries.append(Entry("", ".", "container", None, info, _allocated(info, seen),
                         state="held", reason="structural_directory"))
    for parent, fd in fds.items():
        for name in sorted(os.listdir(fd)):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            container = not parent and name in fds
            kind, task_id = ("container", None) if container else _classify(parent, fd, name, handoffs)
            entry = Entry(parent, name, kind, task_id, info, _allocated(info, seen))
            if task_id and kind == ".prompt" and stat.S_ISREG(info.st_mode):
                try:
                    prompt = scratch.artifact_reference(fd, name)
                    handoffs.add(prompt, task_id)
                    # page_proof.TaskFiles._packet searches by digest even when the path is gone.
                    if handoffs.packing:
                        handoffs.packet_digests.update(re.findall(r"[a-f0-9]{64}", prompt))
                except (OSError, ValueError, RecursionError):
                    handoffs.complete = False
            if (not task_id and parent != "logs" and stat.S_ISREG(info.st_mode)
                    and name.endswith((".artifacts.zip", ".artifacts.index")) and _task_id(name.rsplit(".", 2)[0])):
                entry.kind, entry.state, entry.reason = "artifact_pack", "held", "packed_deliverable"
            elif kind == _LOCK:
                entry.state, entry.reason = "held", "stable_lock"
            elif task_id is not None:
                expected_type = stat.S_ISDIR if kind in _SIDE_DIRS else stat.S_ISREG
                if expected_type(info.st_mode):
                    entry.state = "held"
                    entry.reason = "stale_compress_tmp" if kind == _COMPRESS_TMP else "task_record_missing"
                else:
                    entry.reason = "unsafe_entry_type"
            elif container:
                entry.state, entry.reason = "held", "structural_directory"
            if stat.S_ISREG(info.st_mode):
                entry.logical = info.st_size
            if stat.S_ISDIR(info.st_mode) and not container:
                try:
                    path = task_root / entry.path
                    if str(path) in mounts:
                        raise OSError("task entry is a mount")
                    with ExitStack() as stack:
                        child = _open_child(fd, name, stack)
                        if child is None:
                            raise FileNotFoundError(name)
                        if kind == ".artifacts" and handoffs.packing:
                            entry.artifact_kinds = set()
                        size, count, logical, _ = _measure_tree(
                            child, path, mounts, seen, info, kinds=entry.artifact_kinds,
                        )
                    entry.allocated += size
                    entry.inodes += count
                    entry.logical += logical
                except (OSError, RecursionError):
                    entry.state, entry.reason = "unknown", "tree_inventory_unavailable"
            entries.append(entry)
    record_owners = {entry.path.with_suffix(""): entry.task_id for entry in entries if entry.kind == _RECORD}
    for entry in entries:
        if entry.kind in {_RECORD, _LOCK, "stream_log", _COMPRESS_TMP} or entry.task_id is None:
            continue
        # The reaper moves snapshot/result files alongside stamped records.
        # Resolve against the adjacent record, never the timestamp spelling alone.
        key = Path(entry.parent) / entry.task_id
        owner = record_owners.get(key)
        if (entry.kind == ".snapshots" and (stamp := _STAMPED_SNAPSHOTS.fullmatch(entry.name))
                and owner != stamp["base"]):
            entry.task_id = None
            entry.state, entry.reason = "unknown", "stamped_snapshot_owner_unknown"
            continue
        if owner is not None:
            entry.task_id = owner
    return entries


def _family_hold(task_id: str, entries: list[Entry], keep: KeepSet) -> bool:
    for entry in entries:
        parts = entry.path.parts
        if any(parts[:len(hold)] == hold or hold[:len(parts)] == parts for hold in keep.holds):
            return True
    for hold in keep.holds:
        parents = {ARCHIVE_DIR_NAME, "logs"}
        if not hold or (hold[0] in parents and len(hold) == 1):
            continue
        first = hold[1] if hold[0] in parents else hold[0]
        if task_id in _reference_tokens(first):
            return True
    return False


def _history(
    task_id: str, parents: list[tuple[str, int, list[str]]], entries: list[Entry], latest_cutoff: float, keep: KeepSet,
) -> tuple[str | None, dict[tuple[str, str], tuple[dict, str]], datetime | None]:
    """Distinguish a locked, empty history from an unreadable or changed family."""
    records: dict[tuple[str, str], tuple[dict, str]] = {}
    newest = None
    known = {(entry.parent, entry.name) for entry in entries if entry.kind == _RECORD}
    for parent, fd, names in parents:
        for name in _record_names(names, task_id):
            try:
                record, digest = _read_record(fd, name)
            except (OSError, ValueError):
                return "task_record_unknown", {}, None
            if record is None:
                if not any(name.endswith(suffix) for suffix in _SUFFIXES) and _routine_kind(name) is None:
                    return "task_record_unknown", {}, None
                continue
            record_id = record.get("task_id")
            if not _task_id(record_id) or record_id not in _record_ids(name):
                return "task_record_unknown", {}, None
            if record_id != task_id:
                continue
            if (parent, name) not in known:
                return "task_record_changed", {}, None
            reason, finished = _record_settlement(record, latest_cutoff)
            # The ordinary record floor must respect the same holds as early retirement.
            if not reason and _random_id_refusal(record) and (requested := record["requested_task_id"]):
                reason = _requested_hold(requested, parents, keep)
            if reason:
                return reason, {}, None
            assert finished is not None
            newest = finished if newest is None else max(newest, finished)
            records[parent, name] = (record, digest)
    if records.keys() != known:
        return "task_record_changed", {}, None
    return None, records, newest


def _requested_hold(requested: str, parents: list[tuple[str, int, list[str]]], keep: KeepSet) -> str | None:
    if _family_hold(requested, [], keep):
        return "batch_state_hold"
    if reason := keep.reference_reason(requested):
        return reason
    # A retry under the requested name may carry a hold or identify a PR by number alone.
    for _, fd, names in parents:
        for name in _record_names(names, requested):
            try:
                record, _ = _read_record(fd, name)
            except (OSError, ValueError):
                return "task_record_unknown"
            if record is None or not _task_id(record.get("task_id")) or record["task_id"] not in _record_ids(name):
                return "task_record_unknown"
            if record["task_id"] != requested:
                continue
            if reason := _retention_hold(record):
                return reason
            if keep._record_has_open_pr(record):
                return "open_pr"
    return None


def _random_id_refusal(record: dict) -> bool:
    # Queue refusals use the task's own name, which can itself look like a UUID.
    reason = record.get("never_started_reason")
    requested = record.get("requested_task_id")
    return (
        record.get("schema_version") == 2 and record.get("status") == "failed"
        and _RUN_NONCE.fullmatch(record["task_id"]) is not None
        and "requested_task_id" in record
        and (requested is None or (_task_id(requested) and requested != record["task_id"]))
        and isinstance(reason, str) and reason in StartRefusal
        and all(record.get(key) is None for key in (
            *dispatch_admission.NEVER_STARTED_LAUNCH_FIELDS, "returncode", "usage", "result_file", "result_sha256",
            "worktree_path", "prompt_file", "review_attempt", "task_inputs",
        ))
    )


def _retire(
    task_id: str, family: list[Entry], parents: list[tuple[str, int, list[str]]], keep: KeepSet,
    records: dict[tuple[str, str], tuple[dict, str]], newest: datetime | None, floor: float,
) -> None:
    """Only retire isolated families, including after a crash between record and lock unlink."""
    if newest is not None:
        if len(records) != 1 or newest.timestamp() > floor or _recorded_hold(task_id, records, keep, too_recent=False):
            return
        record, _ = next(iter(records.values()))
        if not _random_id_refusal(record) or any(entry.kind not in {_LOCK, _RECORD} for entry in family):
            return
        # Cover unrecognized sidecars and files published between inventory and lock acquisition.
        for parent, _, names in parents:
            for name in names[bisect_left(names, task_id + "."):bisect_left(names, task_id + "/")]:
                if (parent, name) not in records and (parent, name) != ("", task_id + _LOCK):
                    return
    elif any(entry.state == "unknown" for entry in family):
        return
    for entry in family:
        info = entry.info
        if entry.kind in {_RECORD, _LOCK} and (
            not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
        ):
            return
    for entry in family:
        if entry.kind == _RECORD or (entry.kind == _LOCK and not entry.parent
                                    and not entry.info.st_size and entry.info.st_mtime < floor):
            entry.state = "eligible"
            entry.reason = "refused_start" if records else "orphan_lock"


def _recorded_hold(
    task_id: str, records: dict[tuple[str, str], tuple[dict, str]], keep: KeepSet, *, too_recent: bool,
    inputs_only: bool = False, skip_tracker: bool = False,
) -> str | None:
    if too_recent:
        return "task_too_recent"
    for record, _ in records.values():
        if reason := keep.record_reason(task_id, record, inputs_only=inputs_only, skip_tracker=skip_tracker):
            return reason
    return None


def _orphan_entry_reason(
    entry: Entry, fds: dict[str, int], task_root: Path, mounts: frozenset[str], cutoff: float,
) -> str | None:
    if entry.task_id is None or (entry.kind not in _ORPHAN_SIDECARS and entry.kind != _LOCK):
        return "task_record_missing"
    fd = fds[entry.parent]
    path = task_root / entry.path
    try:
        # _history checked the collision names from the locked directory
        # listing. The same locks serialize archive moves and record creation.
        for parent in ("", ARCHIVE_DIR_NAME):
            if (record_fd := fds.get(parent)) is not None:
                try:
                    os.stat(f"{entry.task_id}.json", dir_fd=record_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                return "task_record_changed"
        info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
        if _entry_identity(info) != _entry_identity(entry.info):
            return "orphan_entry_changed"
        device = os.fstat(fds[""]).st_dev
        if info.st_dev != device or str(path) in mounts or (entry.parent and str(path.parent) in mounts):
            return "orphan_entry_unsafe"
        if info.st_mtime >= cutoff:
            return "orphan_too_recent"
        if entry.kind in _SIDE_DIRS:
            with ExitStack() as stack:
                child = _open_child(fd, entry.name, stack)
                mount = fd_mount_id(fds[""])
                if (child is None or mount is None or fd_mount_id(child) != mount
                        or _entry_identity(os.fstat(child)) != _entry_identity(info)):
                    return "orphan_entry_unsafe"
                _, _, _, newest = _measure_tree(child, path, mounts, set(), info, orphan_mount=mount)
                if newest >= cutoff:
                    return "orphan_too_recent"
    except (OSError, RecursionError):
        return "orphan_entry_unsafe"
    return None


def _unchanged(
    fds: dict[str, int], records: dict[tuple[str, str], tuple[dict, str]],
) -> bool:
    for (parent, name), (original, digest) in records.items():
        current, current_digest = _read_record(fds[parent], name)
        if current is None or original.get("run_nonce") != current.get("run_nonce") or current_digest != digest:
            return False
    return True


def _archive_matches(tasks_fd: int, archive_fd: int | None) -> bool:
    try:
        current = os.stat(ARCHIVE_DIR_NAME, dir_fd=tasks_fd, follow_symlinks=False)
    except FileNotFoundError:
        return archive_fd is None
    return archive_fd is not None and stat.S_ISDIR(current.st_mode) and os.path.samestat(current, os.fstat(archive_fd))


def _apply_family(
    entries: list[Entry], records: dict[tuple[str, str], tuple[dict, str]], fds: dict[str, int],
    *, check_orphan: Callable[[Entry], str | None] | None = None,
) -> tuple[int, int]:
    deleted = unlinked = 0
    for entry in entries:
        if entry.state != "eligible":
            continue
        fd = fds[entry.parent]
        try:
            if check_orphan is not None and check_orphan(entry) is not None:
                raise ValueError("orphan changed under lock")
            if not _unchanged(fds, records) or _entry_identity(entry.info) != _entry_identity(
                os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
            ):
                raise ValueError("task changed under lock")
            if entry.kind in _SIDE_DIRS:
                with ExitStack() as stack:
                    child = _open_child(fd, entry.name, stack)
                    if child is None:
                        raise FileNotFoundError(entry.name)
                    held = os.fstat(child)
                    mount = fd_mount_id(fd)
                    if (mount is None or fd_mount_id(child) != mount or held.st_dev != os.fstat(fd).st_dev
                            or _entry_identity(held) != _entry_identity(entry.info)):
                        raise ValueError("task tree changed or crossed a mount")
                    if entry.artifact_fingerprint is not None and regenerable_output.artifact_tree_fingerprint(child, device=held.st_dev, mount_id=mount) != entry.artifact_fingerprint:
                        raise ValueError("artifact tree changed under lock")
                    for suffix, identity in (entry.packed_files or {}).items():
                        if _entry_identity(os.stat(entry.name + suffix, dir_fd=fd, follow_symlinks=False)) != identity:
                            raise ValueError("verified archive changed")
                    _rmtree_fd(child, device=held.st_dev, mount_id=mount)
                    _rmdir_held(fd, entry.name, held_fd=child, held_st=held)
            else:
                os.unlink(entry.name, dir_fd=fd)
        except (OSError, ValueError, RecursionError, ContainmentError):
            # Preserve the remaining anchors, including when a partial tree delete can be retried.
            entry.state, entry.reason = "held", "unlink_refused"
            return deleted, unlinked
        records.pop((entry.parent, entry.name), None)
        deleted += 1
        unlinked += entry.logical
        entry.reason = "deleted"
    return deleted, unlinked


def _cleanup_compress_tmp(entries: list[Entry], fds: dict[str, int]) -> int:
    """Remove abandoned staging links for a locked task family without touching raw or .gz logs."""
    logs_fd = fds.get("logs")
    if logs_fd is None:
        return 0
    cleaned = 0
    uid = os.geteuid()
    for entry in entries:
        if entry.kind != _COMPRESS_TMP or entry.state != "held":
            continue
        try:
            current = os.stat(entry.name, dir_fd=logs_fd, follow_symlinks=False)
            if (
                current.st_uid != uid
                or current.st_dev != entry.info.st_dev
                or current.st_ino != entry.info.st_ino
                or stat.S_IFMT(current.st_mode) != stat.S_IFMT(entry.info.st_mode)
            ):
                continue
            os.unlink(entry.name, dir_fd=logs_fd)
        except OSError:
            continue
        entry.reason = "cleaned_compress_tmp"
        cleaned += 1
    if cleaned:
        with contextlib.suppress(OSError):
            os.fsync(logs_fd)
    return cleaned


def _compress_entry(
    entry: Entry,
    records: dict[tuple[str, str], tuple[dict, str]],
    fds: dict[str, int],
    *,
    min_bytes: int,
    check_orphan: Callable[[Entry], str | None] | None = None,
) -> tuple[str, int, int]:
    """Losslessly compress one raw log via the shared descriptor-safe task_log_io primitive."""
    if entry.task_id is None:
        return "compress_refused", 0, 0

    def _verify_unchanged() -> bool:
        if check_orphan is not None and check_orphan(entry) is not None:
            return False
        return _unchanged(fds, records)

    return compress_task_log_below(
        fds["logs"],
        entry.name,
        task_id=entry.task_id,
        min_bytes=min_bytes,
        expected_info=entry.info,
        verify_unchanged=_verify_unchanged,
    )


@dataclass
class SweepResult:
    entries: list[Entry] = field(default_factory=list)
    withheld: str = "none"
    deleted: int = 0
    unlinked: int = 0
    errors: int = 0
    withheld_error: str = "none"
    compressed: int = 0
    compressed_before_bytes: int = 0
    compressed_after_bytes: int = 0
    cleaned_tmp: int = 0
    packing: bool = False
    low_savings_media: Counter[str] = field(default_factory=Counter)
    page_records: int = 0
    page_references: int = 0
    page_tasks: int = 0
    pack_bytes: int = 0
    packs: int = 0
    tests: scratch.TestArtifacts = field(default_factory=scratch.TestArtifacts)
    test_deferred_by_reason: Counter[str] = field(default_factory=Counter)
    test_tasks: Counter[str] = field(default_factory=Counter)

    @property
    def test_deferred(self) -> int:
        return self.test_deferred_by_reason.total()


def _backfill_tests(
    task_root: Path, family: list[Entry], records: dict[tuple[str, str], tuple[dict, str]], fds: dict[str, int],
    result: SweepResult, *, apply: bool, handoffs: str, packing: bool = False,
) -> None:
    """Only under both locks and after the entire family has passed settlement and hold checks."""
    key = max(records, key=lambda k: datetime.fromisoformat(records[k][0]["finished_at"]))
    record = records[key][0]
    if "test_artifacts" in record:
        return
    if key[1] != record["task_id"] + ".json":  # superseded runs are immutable
        result.test_deferred_by_reason["superseded"] += 1
        return
    tests = scratch.TestArtifacts(handoffs)
    phase = "answer_invalid"
    try:
        for (parent, name), (run, _) in records.items():
            reason = run.get("worktree_disposition_reason")
            if ((reason is not None and (not isinstance(reason, str) or reason in worker.RETRY_REASONS))
                    or (run.get("worktree_path") and not run.get("worktree_disposition"))):
                result.test_deferred_by_reason["worktree_pending"] += 1
                return
            answer = scratch.artifact_reference(
                fds[parent], name.removesuffix(".json") + ".result", digest=run.get("result_sha256"),
            )
            tests.references += "\n" + scratch.reference_text(json.dumps(run, ensure_ascii=False), answer)
        # A pack candidate must stay intact through verification, including
        # test folders left by older workers. Never prune a damaged pack's source.
        if packing:
            return
        phase = "receipt_space"
        scratch.check_receipt_space(record)
        phase = "owner_changed"
        if not _unchanged(fds, records):
            raise ValueError("artifact owner changed")
        phase = "tree_unavailable"
        for entry in family:
            if entry.kind == ".artifacts" and entry.state == "held":
                tests.prune(fds[entry.parent], entry.name, apply=apply, expected=entry.info)
        if not tests.kinds:
            return
        if apply:
            phase = "owner_changed"
            parent, name = key
            if (not _unchanged(fds, records)
                    or not os.path.samestat((task_root / parent).lstat(), os.fstat(fds[parent]))):
                raise ValueError("artifact owner changed")
            # A historical receipt must not repeat settlement or acquire the pacing lock under the archive lock.
            phase = "receipt_write"
            data = store.bounded_record_json(dict(record, test_artifacts=tests.summary()), trailing_newline=True)
            root = fds[parent]
            temp = f".{uuid.uuid4().hex}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data.encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, name, src_dir_fd=root, dst_dir_fd=root)
                os.fsync(root)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=root)
                raise
            current, digest = _read_record(fds[parent], name)
            if current is None or current.get("run_nonce") != record.get("run_nonce"):
                raise ValueError("artifact owner changed")
            records[key] = current, digest
            for entry in family:
                if (entry.parent, entry.name) == key or entry.kind == ".artifacts":
                    entry.info = os.stat(entry.name, dir_fd=fds[entry.parent], follow_symlinks=False)
    except (OSError, ValueError, RecursionError, ContainmentError) as exc:
        if phase == "answer_invalid" and isinstance(exc, FileNotFoundError):
            phase = "answer_missing"
        result.test_deferred_by_reason[phase] += 1
    result.tests.kinds.update(tests.kinds)
    result.tests.sizes.update(tests.sizes)
    if tests.kinds:
        result.test_tasks[record["task_id"]] += tests.size


def sweep(
    task_root: Path, *, cutoff: float, apply: bool, record_cutoff: float | None = None,
    inputs_cutoff: float | None = None, compress_cutoff: float | None = None,
    compress: bool = False, compress_min_bytes: int | None = None,
    published_roots: regenerable_output.PublishedArtifactRoots | None = None,
    as_of: float | None = None,
    settings: Mapping[str, Any] | None = None,
) -> SweepResult:
    """Use one plan for preview and apply, checking the complete collision history."""
    if not task_root.is_absolute():
        raise ValueError("task root must be absolute")
    if settings is None:
        settings = load_config("task_log_retention.yaml").data
    compress_tracker_logs = settings.get("compression", {}).get("compress_tracker_logs", True) is True
    now = cutoff + DEFAULT_MIN_AGE_DAYS * 86400 if as_of is None else as_of
    refusal_floor = now - settings.get("refused_age_days", 1) * 86400
    retire = not apply or settings.get("retire_refusals", False)
    if record_cutoff is None:
        record_cutoff = cutoff - (DEFAULT_RECORD_AGE_DAYS - DEFAULT_MIN_AGE_DAYS) * 86400
    input_floor = (cutoff + (DEFAULT_MIN_AGE_DAYS - DEFAULT_INPUTS_AGE_DAYS) * 86400
                   if inputs_cutoff is None else inputs_cutoff)
    if compress_cutoff is None or compress_min_bytes is None:
        comp_cfg = compression_settings(settings)
        if compress_cutoff is None:
            compress_cutoff = cutoff + (DEFAULT_MIN_AGE_DAYS - comp_cfg["min_age_days"]) * 86400
        if compress_min_bytes is None:
            compress_min_bytes = comp_cfg["min_bytes"]
    compress_floor = compress_cutoff
    if (not all(map(math.isfinite, (cutoff, record_cutoff, input_floor, compress_floor, refusal_floor)))
            or record_cutoff > cutoff or compress_floor < cutoff):
        raise ValueError(
            "cutoffs must be finite, with the record floor at least the payload floor "
            "and the compress floor at most the payload floor"
        )
    if isinstance(compress_min_bytes, bool) or not isinstance(compress_min_bytes, int) or compress_min_bytes < 0:
        raise ValueError("compress_min_bytes must be a non-negative integer")
    mounts = mount_points()
    if mounts is None:
        return SweepResult(withheld="mount_inventory", errors=1)
    with ExitStack() as roots:
        tasks_fd = os.open(task_root, _DIR_FLAGS)
        roots.callback(os.close, tasks_fd)
        keep = _keep_set(task_root, apply=apply)
        artifact_roots = keep.published_roots if published_roots is None else published_roots
        published = task_artifact_pack.Published(artifact_roots)
        fds = {"": tasks_fd}
        for parent in (ARCHIVE_DIR_NAME, "logs"):
            if (child := _open_child(tasks_fd, parent, roots)) is not None:
                fds[parent] = child

        def check_orphan(entry: Entry) -> str | None:
            floor = {_LOCK: refusal_floor, ".inputs": input_floor}.get(entry.kind, cutoff)
            return _orphan_entry_reason(entry, fds, task_root, mounts, floor)

        def check_orphan_compress(entry: Entry) -> str | None:
            return _orphan_entry_reason(entry, fds, task_root, mounts, compress_floor)

        packing = settings.get("pack_artifacts") is True
        handoffs = _Handoffs(packing=packing)
        entries = _inventory(task_root, fds, mounts, handoffs)
        result = SweepResult(entries, keep.withheld, withheld_error=keep.withheld_error, packing=packing)
        if packing:
            try:
                handoffs.read_pages(task_root.parent)
            except (OSError, ValueError, page_history.HistoryError, RecursionError) as error:
                result.withheld, result.withheld_error, result.errors = "page_history", _error_code(error), 1
                return result
            result.page_records, result.page_references = handoffs.pages, len(handoffs.page_refs)
            result.page_tasks = len(handoffs.page_tasks)
        families: dict[str, list[Entry]] = defaultdict(list)
        for entry in entries:
            if entry.task_id is not None:
                families[entry.task_id].append(entry)
        if keep.withheld != "none":
            for entry in entries:
                if entry.task_id is not None and entry.state == "held":
                    entry.state, entry.reason = "unknown", "keep_source_unavailable"
            result.errors = 1
            return result
        ids = sorted(task_id for task_id, entries in families.items()
                     if any(entry.state == "held" and (entry.kind != _LOCK or (
                         retire and not entry.parent and entry.info.st_mtime <= refusal_floor
                     )) for entry in entries))
        for offset in range(0, len(ids), _LOCK_BATCH_SIZE):
            with ExitStack() as locks:
                batch = ids[offset:offset + _LOCK_BATCH_SIZE]
                blocked = {task_id: reason for task_id in batch
                           if (reason := _lock_task(tasks_fd, task_id, apply=apply, stack=locks))}
                locks.enter_context(task_archive_lock(task_root, moving=apply))
                if (not os.path.samestat(task_root.lstat(), os.fstat(tasks_fd))
                        or not _archive_matches(tasks_fd, fds.get(ARCHIVE_DIR_NAME))):
                    result.withheld, result.errors = "task_inventory_changed", result.errors + 1
                    return result
                parents = [(parent, fd, sorted(os.listdir(fd))) for parent, fd in fds.items() if parent != "logs"]
                names = parents.copy()
                if retire and "logs" in fds and any(len(families[tid]) <= 2 for tid in batch):
                    names.append(("logs", fds["logs"], sorted(os.listdir(fds["logs"]))))
                for task_id in batch:
                    family = families[task_id]
                    reason = blocked.get(task_id)
                    if reason is None and _family_hold(task_id, family, keep):
                        reason = "batch_state_hold"
                    records: dict[tuple[str, str], tuple[dict, str]] = {}
                    newest = None
                    has_inputs = any(entry.kind == ".inputs" and entry.state == "held" for entry in family)
                    has_raw_logs = any(_is_raw_stream_log(entry) and entry.state == "held" for entry in family)
                    has_artifacts = any(entry.kind == ".artifacts" and entry.state == "held" for entry in family)
                    if reason is None:
                        latest_cutoff = max(
                            cutoff,
                            refusal_floor if retire and len(family) <= 2 else cutoff,
                            input_floor if has_inputs else cutoff,
                            compress_floor if has_raw_logs else cutoff,
                            now if has_artifacts else cutoff,
                        )
                        reason, records, newest = _history(task_id, parents, family, latest_cutoff, keep)
                    payload_hold = inputs_hold = compress_hold = None
                    old_anchors = False
                    if newest is not None:
                        settled_at = newest.timestamp()
                        payload_hold = _recorded_hold(task_id, records, keep, too_recent=settled_at > cutoff)
                        if has_inputs:
                            inputs_hold = _recorded_hold(
                                task_id, records, keep, too_recent=settled_at >= input_floor, inputs_only=True,
                            )
                        if has_raw_logs:
                            # Recheck every run without the tracker so it cannot hide another hold.
                            compress_hold = _recorded_hold(
                                task_id, records, keep, too_recent=settled_at >= compress_floor,
                                skip_tracker=compress_tracker_logs,
                            )
                        # A custom inputs floor can outlast the anchor floor.
                        # Preserve the recorded finish time until inputs can expire.
                        old_anchors = settled_at <= record_cutoff and inputs_hold is None
                    elif reason is None:
                        reason = keep.reference_reason(task_id)
                    unsafe = any(entry.task_id and entry.state == "unknown" and entry.kind != _LOCK for entry in family)
                    old_artifacts = bool(has_artifacts and newest
                                         and newest.timestamp() < now - DEFAULT_MIN_AGE_DAYS * 86400)
                    reader_hold = _reader_hold(task_id, records, handoffs) if packing and has_artifacts else None
                    deferred = result.test_deferred
                    if (has_artifacts and not reason and records and not unsafe
                            and not _recorded_hold(task_id, records, keep, too_recent=False)):
                        if not handoffs.complete:  # an unreadable prompt could name any task
                            result.test_deferred_by_reason["handoff_unreadable"] += 1
                        else:
                            _backfill_tests(task_root, family, records, fds, result, apply=apply,
                                            handoffs="\n".join(handoffs.by_task.get(task_id, [])),
                                            packing=packing and (old_artifacts or bool(reader_hold)))
                    if result.test_deferred != deferred:
                        reader_hold = reader_hold or "artifact_check_deferred"
                    uid = os.geteuid()
                    for entry in family:
                        if entry.kind == _LOCK:
                            entry.state, entry.reason = "held", "stable_lock"
                        elif entry.kind == _COMPRESS_TMP and entry.state == "held":
                            entry.reason = reason or "stale_compress_tmp"
                        elif entry.state == "held":
                            entry.newest = newest.isoformat() if newest else None
                            entry.old_artifacts = old_artifacts and entry.kind == ".artifacts"
                            hold = reason
                            if hold is None and records:
                                hold = inputs_hold if entry.kind == ".inputs" else payload_hold
                                if hold is None and entry.kind in {_RECORD, _RESULT}:
                                    hold = "unsafe_family_entry" if unsafe else (None if old_anchors else "anchor_too_recent")
                            elif hold is None:
                                hold = check_orphan(entry)
                            if task_id in handoffs.page_tasks and entry.kind in {_RECORD, _RESULT, ".prompt"}:
                                hold = hold or "page_history"
                            # Require a verified archive or publication proof for nonempty artifacts.
                            eligible_reason = "past_floor"
                            if hold is None and entry.kind == ".artifacts" and entry.inodes > 1 and packing:
                                hold = reader_hold or "artifact_reader"
                                if (not reader_hold and not unsafe and entry.old_artifacts and newest
                                        and newest.timestamp() < cutoff
                                        and not any(entry.name + "/" in json.dumps(r) for r, _ in records.values())):
                                    try:
                                        with ExitStack() as opened:
                                            fd = fds[entry.parent]
                                            child = _open_child(fd, entry.name, opened)
                                            if child is None:
                                                raise FileNotFoundError(entry.name)
                                            entry.artifact_fingerprint, entry.pack_net, entry.packed_files = task_artifact_pack.pack(
                                                fd, entry.name, child, published, apply=apply,
                                                index_bytes=settings.get("artifact_index_bytes", _MAX_RECORD_BYTES),
                                                packet_digests=handoffs.packet_digests,
                                            )
                                        hold, eligible_reason = None, "packed"
                                    except task_artifact_pack.KeepLoose as exc:
                                        result.low_savings_media.update(exc.media)
                                        hold = str(exc)
                                    except (OSError, ValueError, RecursionError, ComponentOpenError, subprocess.SubprocessError,
                                            KeyError, TypeError, zipfile.BadZipFile, RuntimeError, zlib.error, EOFError):
                                        hold = "artifact_pack_withheld"
                            elif hold is None and entry.kind == ".artifacts" and entry.inodes > 1:
                                root_mount = fd_mount_id(fds[entry.parent])
                                proof = regenerable_output.prove_reclaimable_artifacts(
                                    fds[entry.parent], entry.name, task_root / entry.path, roots=artifact_roots,
                                    expected_dev=os.fstat(fds[entry.parent]).st_dev, expected_mount=root_mount,
                                ) if root_mount is not None else None
                                if proof and proof.reclaimable:
                                    eligible_reason, entry.artifact_fingerprint = proof.reason, proof.fingerprint
                                else:
                                    hold = proof.reason if proof else "artifact_proof_failed"
                            elif hold is None and entry.kind == ".artifacts":
                                entry.artifact_fingerprint = ()
                            entry.state, entry.reason = ("held", hold) if hold else ("eligible", eligible_reason)
                        if entry.state == "held" and _is_raw_stream_log(entry):
                            c_hold = reason
                            if c_hold is None and records:
                                c_hold = compress_hold
                                if c_hold is None and entry.info.st_mtime >= compress_floor:
                                    c_hold = "log_too_recent"
                            elif c_hold is None:
                                c_hold = check_orphan_compress(entry)
                            if c_hold is None and entry.info.st_uid != uid:
                                c_hold = "unsafe_entry_owner"
                            if c_hold is None and entry.info.st_size <= compress_min_bytes:
                                c_hold = "below_compress_threshold"
                            if c_hold is None:
                                entry.compress_eligible = True
                                entry.tracker_compressible = task_id in keep.tracker
                                entry.compress_reason = "past_compress_floor"
                            else:
                                entry.compress_reason = c_hold
                    if packing and any(
                        e.kind == ".artifacts" and e.state == "held" for e in family
                    ):
                        for anchor in family:
                            if anchor.kind == _RECORD and anchor.state == "eligible":
                                anchor.state, anchor.reason = "held", "artifact_anchor"
                    if retire and reason is None and (not records or len(family) <= 2):
                        _retire(task_id, family, names, keep, records, newest, refusal_floor)
                    if apply and any(entry.state == "eligible" for entry in family):
                        # Keep the hot record last so interruption leaves the normal by-ID anchor.
                        family.sort(key=lambda e: (e.kind == _LOCK, e.kind == _RECORD, e.kind == _RESULT, not e.parent, e.name))
                        deleted, unlinked = _apply_family(family, records, fds, check_orphan=None if records else check_orphan)
                        result.deleted += deleted
                        result.unlinked += unlinked
                        if any(entry.reason == "unlink_refused" for entry in family):
                            result.errors += 1
                            for entry in family:
                                if entry.state == "eligible" and entry.reason != "deleted":
                                    entry.state, entry.reason = "held", "family_apply_interrupted"
                    for entry in family:
                        if entry.packed_files and entry.reason == ("deleted" if apply else "packed"):
                            result.pack_bytes += entry.pack_net
                            result.packs += 1
                        entry.artifact_fingerprint = entry.packed_files = None
                    # Clean orphan staging links after expiry unlink so unlinking a hard-linked tmp
                    # never bumps a doomed .gz file's ctime before _apply_family checks it (#3718 F3).
                    # Settlement itself stages .compress.*.tmp files, so default --apply cleans them too (#3859 F1).
                    if apply and blocked.get(task_id) is None and not _family_hold(task_id, family, keep):
                        result.cleaned_tmp += _cleanup_compress_tmp(family, fds)
                    if apply and compress and any(entry.compress_eligible for entry in family):
                        for entry in family:
                            if not entry.compress_eligible:
                                continue
                            outcome, before_b, after_b = _compress_entry(
                                entry,
                                records,
                                fds,
                                min_bytes=compress_min_bytes,
                                check_orphan=None if records else check_orphan_compress,
                            )
                            entry.compress_reason = outcome
                            if outcome == "compressed":
                                result.compressed += 1
                                result.compressed_before_bytes += before_b
                                result.compressed_after_bytes += after_b
                            elif outcome == "compress_refused":
                                result.errors += 1
        return result


def _entry_sample(entry: Entry) -> dict[str, Any]:
    sample: dict[str, Any] = {
        "path": str(entry.path),
        "task_id": entry.task_id,
        "kind": entry.kind,
        "state": entry.state,
        "reason": entry.reason,
        "allocated_bytes": entry.allocated,
        "inodes": entry.inodes,
        "newest_finished_at": entry.newest,
    }
    if entry.compress_reason != "not_applicable":
        sample["compress_eligible"] = entry.compress_eligible
        sample["tracker_compressible"] = entry.tracker_compressible
        sample["compress_reason"] = entry.compress_reason
    return sample


def _tracker_compression(result: SweepResult) -> dict[str, int | str]:
    count = allocated = 0
    for entry in result.entries:
        if entry.tracker_compressible:
            count += 1
            allocated += entry.allocated
    return {
        "tracker_compressible_entries": count if result.withheld == "none" else "unknown",
        "tracker_compressible_allocated_bytes": allocated if result.withheld == "none" else "unknown",
    }


def _packing(result: SweepResult) -> dict[str, Any]:
    """Count hot and archived trees once each, and a reused ID once per group."""
    totals = Counter(before_bytes=0, after_bytes=0, loose_bytes=0, unknown_age_bytes=0)
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    ids: dict[str, set[str]] = defaultdict(set)
    held: Counter[str] = Counter()
    for entry in result.entries:
        if entry.kind != ".artifacts" or not entry.task_id:
            continue
        if not entry.old_artifacts:
            if not entry.newest:
                totals["unknown_age_bytes"] += entry.allocated
            continue
        kinds = entry.artifact_kinds or set()
        kind = next(iter(kinds)) if len(kinds) == 1 else "mixed" if kinds else "directories"
        released = entry.state == "eligible"
        loose = 0 if released else entry.allocated
        if loose:
            held[entry.reason] += loose
        sizes = Counter(before_bytes=entry.allocated, loose_bytes=loose,
                        after_bytes=entry.allocated - entry.pack_net if released and entry.inodes > 1 else loose)
        totals.update(sizes)
        groups[kind].update(sizes)
        ids[kind].add(entry.task_id)
        ids["all"].add(entry.task_id)
    return {**totals, "tasks": len(ids["all"]), "held_bytes": held, "low_savings_media_bytes": result.low_savings_media,
            "by_kind": {k: {**v, "tasks": len(ids[k])} for k, v in groups.items()}}


def _packing_journal(result: SweepResult) -> str:
    if result.withheld != "none":
        return "packing=unknown"
    if not result.packing:
        return "packing=off"
    summary = _packing(result)

    def sizes(row: dict[str, Any]) -> str:
        return ":".join([str(row["tasks"]), *(f"{row.get(key, 0) / 1e9:.9f}"
                         for key in ("before_bytes", "after_bytes", "loose_bytes"))])

    kinds = ",".join(f"{key}:{sizes(row)}" for key, row in sorted(summary["by_kind"].items()))
    held = ",".join(f"{key}:{value / 1e9:.9f}" for key, value in sorted(summary["held_bytes"].items()))
    media = ",".join(f"{key}:{value / 1e9:.9f}" for key, value in sorted(result.low_savings_media.items()))
    return (f"low_savings_media_gb={media or 'none'} old_tasks_before_after_loose_gb={sizes(summary)} pack_by_kind={kinds or 'none'} "
            f"pack_held_gb={held or 'none'} unknown_age_gb={summary.get('unknown_age_bytes', 0) / 1e9:.9f} "
            f"page_records={result.page_records} page_tasks={result.page_tasks} page_artifact_refs={result.page_references}")


def _receipt(
    result: SweepResult, as_of: datetime, code_sha: str | None, settings: dict[str, Any],
) -> dict[str, Any]:
    by_kind: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    counts: dict[str, Counter] = defaultdict(Counter)
    held: Counter[str] = Counter()
    samples: dict[str, list[Entry]] = defaultdict(list)
    compressible_entries = compressible_allocated = 0
    for entry in result.entries:
        totals = Counter(entries=1, allocated_bytes=entry.allocated, inodes=entry.inodes)
        by_kind[entry.kind][entry.state].update(totals)
        counts[entry.state].update(totals)
        if entry.state == "held":
            held[entry.reason] += 1
            by_kind[entry.kind][f"held:{entry.reason}"].update(totals)
        if entry.state == "eligible":
            samples[entry.kind].append(entry)
        if entry.compress_eligible:
            compressible_entries += 1
            compressible_allocated += entry.allocated
    # Start closest to each floor and rotate kinds so a high-volume kind cannot
    # consume the entire review sample.
    for group in samples.values():
        group.sort(key=lambda entry: (entry.newest or "", str(entry.path)), reverse=True)
    examples: list[dict[str, Any]] = []
    for index in range(20):
        for kind in sorted(samples):
            if index < len(samples[kind]) and len(examples) < 20:
                examples.append(_entry_sample(samples[kind][index]))
    return {
        "as_of": as_of.isoformat(),
        "code_sha": code_sha,
        "pack_net_bytes": result.pack_bytes, "packs": result.packs,
        "packing": _packing(result) if result.packing and result.withheld == "none" else None,
        "test_artifacts": {
            **result.tests.summary(), "by_kind": result.tests.kinds, "bytes_by_kind": result.tests.sizes,
            "largest": result.test_tasks.most_common(10), "deferred": result.test_deferred,
            "deferred_by_reason": result.test_deferred_by_reason,
        } if result.withheld == "none" else None,
        "settings_digest": hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest(),
        "settings": settings,
        "census": dict(counts["eligible"] + counts["held"] + counts["unknown"]),
        "by_kind": by_kind,
        "totals": counts,
        "compression": {
            **_tracker_compression(result),
            "compressible_entries": compressible_entries,
            "compressible_allocated_bytes": compressible_allocated,
            "compressed_entries": result.compressed,
            "compressed_before_bytes": result.compressed_before_bytes,
            "compressed_after_bytes": result.compressed_after_bytes,
            "cleaned_tmp": result.cleaned_tmp,
        },
        "held_by_reason": held,
        "withheld_source": result.withheld,
        "withheld_error": result.withheld_error,
        "largest": [_entry_sample(entry) for entry in sorted(
            result.entries, key=lambda entry: (-entry.allocated, str(entry.path)),
        )[:20]],
        "eligible_examples": examples,
        # Keep the complete private classification so the CTO can reconcile the
        # census against du/find and check independently selected held-out tasks.
        "entries": [_entry_sample(entry) for entry in result.entries],
    }


def _journal(result: SweepResult, *, apply: bool, started: float) -> None:
    allocated: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    held: Counter[str] = Counter()
    compressible_entries = compressible_allocated = 0
    for entry in result.entries:
        allocated[entry.state] += entry.allocated
        counts[entry.state] += 1
        if entry.state == "held":
            held[entry.reason] += 1
        if entry.compress_eligible:
            compressible_entries += 1
            compressible_allocated += entry.allocated
    kinds = ",".join(f"{key}:{value}" for key, value in sorted(result.tests.kinds.items())) or "none"
    deferred = ",".join(f"{key}:{value}" for key, value in sorted(result.test_deferred_by_reason.items())) or "none"
    retirement = Counter(entry.reason for entry in result.entries if entry.state == "eligible")
    print(
        f"task-retention mode={'apply' if apply else 'report'} "
        f"status={'withheld' if result.withheld != 'none' else 'partial' if result.errors else 'complete'} "
        f"policy={_POLICY} scanned={len(result.entries)} allocated_bytes={sum(allocated.values())} "
        f"eligible_entries={counts['eligible'] if result.withheld == 'none' else 'unknown'} "
        f"refused_entries={retirement['refused_start'] if result.withheld == 'none' else 'unknown'} "
        f"orphan_locks={retirement['orphan_lock'] if result.withheld == 'none' else 'unknown'} "
        f"eligible_allocated_bytes={allocated['eligible'] if result.withheld == 'none' else 'unknown'} "
        f"compressible_entries={compressible_entries if result.withheld == 'none' else 'unknown'} "
        f"compressible_allocated_bytes={compressible_allocated if result.withheld == 'none' else 'unknown'} "
        f"test_folders={result.tests.kinds.total() if result.withheld == 'none' else 'unknown'} "
        f"test_bytes={result.tests.size if result.withheld == 'none' else 'unknown'} "
        f"test_by_kind={kinds if result.withheld == 'none' else 'unknown'} test_deferred={result.test_deferred} "
        f"test_deferred_by_reason={deferred if result.withheld == 'none' else 'unknown'} "
        f"packs={result.packs} pack_net_gb={result.pack_bytes / 1e9:.9f} {_packing_journal(result)} "
        f"compressed_entries={result.compressed} "
        f"compressed_before_bytes={result.compressed_before_bytes} "
        f"compressed_after_bytes={result.compressed_after_bytes} "
        f"deleted_entries={result.deleted} unlinked_logical_bytes={result.unlinked} "
        f"held_entries={counts['held']} held_allocated_bytes={allocated['held']} "
        f"unknown_entries={counts['unknown']} errors={result.errors} duration_s={time.monotonic() - started:.3f} "
        f"held_by_reason={','.join(f'{key}:{held[key]}' for key in sorted(held)) or 'none'} "
        f"withheld_source={result.withheld} withheld_error={result.withheld_error}"
    )
    print("task-retention-tracker", *(f"{key}={value}" for key, value in _tracker_compression(result).items()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preview expiry of settled task state and old orphan sidecars. Use --apply to unlink eligible entries.",
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.maintenance.task_log_retention\n"
            "  .venv/bin/python -m lu_machinery.maintenance.task_log_retention --receipt FILE --code-sha SHA\n"
            "Outputs: public summary and tracker compression totals, plus an optional private JSON receipt.\n"
            "Exit codes: 0 complete or outside the schedule, 1 withheld or partial, 2 invalid arguments.\n"
            "Related: docs/runbooks/tmp-retention.md, issue #2089."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--min-age-days", type=float, default=DEFAULT_MIN_AGE_DAYS,
                        help="Payload floor from settlement, at least 7 days (default 7).")
    parser.add_argument("--record-age-days", type=float, default=DEFAULT_RECORD_AGE_DAYS,
                        help="Record and result floor from settlement, at least 30 days (default 30).")
    parser.add_argument("--inputs-age-days", type=float, default=DEFAULT_INPUTS_AGE_DAYS,
                        help="Staged inputs floor from settlement or orphan mtime, at least 1 day (default 1).")
    parser.add_argument("--compress-age-days", type=float, default=None,
                        help="Lossless gzip floor for settled raw stdout/stderr logs, from configured minimum up to payload floor.")
    parser.add_argument("--compress-logs", action="store_true",
                        help="Compress eligible settled raw stdout/stderr logs when --apply is set (off by default).")
    parser.add_argument("--apply", action="store_true", help="Unlink eligible entries. Default is report-only.")
    parser.add_argument("--preview-packs", action="store_true",
                        help="Measure verified artifact packs without enabling them. Report-only, unscheduled runs only.")
    parser.add_argument("--summary", action="store_true", help="Print the public summary (the default).")
    parser.add_argument("--scheduled", action="store_true",
                        help="Run at the configured UTC hour. Use LU_TASK_RETENTION_APPLY=1 (and LU_TASK_LOG_COMPRESS=1 for compression).")
    parser.add_argument("--receipt", type=Path, help="Create a private JSON receipt at a new path in report-only mode.")
    parser.add_argument("--code-sha", help="Full Git commit SHA of the code running a private receipt.")
    args = parser.parse_args(argv)
    if not (math.isfinite(args.min_age_days) and math.isfinite(args.record_age_days)
            and args.min_age_days >= DEFAULT_MIN_AGE_DAYS
            and args.record_age_days >= max(args.min_age_days, DEFAULT_RECORD_AGE_DAYS)):
        parser.error("floors must be finite and at least 7 and 30 days, with the record floor at least the payload floor")
    if not math.isfinite(args.inputs_age_days) or args.inputs_age_days < DEFAULT_INPUTS_AGE_DAYS:
        parser.error("--inputs-age-days must be finite and at least 1 day")
    if args.preview_packs and (args.apply or args.scheduled):
        parser.error("--preview-packs requires an unscheduled report")
    if args.receipt and (args.apply or args.scheduled or not re.fullmatch(r"[a-f0-9]{40}", args.code_sha or "")):
        parser.error("--receipt requires an unscheduled report and a full --code-sha")
    as_of = datetime.now(UTC)
    started = time.monotonic()
    try:
        settings = load_config("task_log_retention.yaml").data
        if args.preview_packs:
            settings = {**settings, "pack_artifacts": True}
        comp_cfg = compression_settings(settings)
    except ConfigLayerError:
        _journal(SweepResult(withheld="settings", errors=1), apply=False, started=started)
        return 1
    compress_age_floor = float(comp_cfg["min_age_days"])
    compress_min_bytes = int(comp_cfg["min_bytes"])
    if args.compress_age_days is None:
        if compress_age_floor > args.min_age_days:
            _journal(SweepResult(withheld="settings", errors=1), apply=False, started=started)
            return 1
        compress_age_days = compress_age_floor
    else:
        compress_age_days = args.compress_age_days
        if (not math.isfinite(compress_age_days)
                or compress_age_days < compress_age_floor
                or compress_age_days > args.min_age_days):
            parser.error(
                f"--compress-age-days must be finite, at least {compress_age_floor:g} day(s), "
                "and at most --min-age-days"
            )
    apply = args.apply
    compress = args.compress_logs
    if args.scheduled:
        try:
            hour = int(os.environ.get("LU_TASK_RETENTION_HOUR_UTC", str(DEFAULT_NIGHTLY_HOUR_UTC)))
            apply_value = os.environ.get("LU_TASK_RETENTION_APPLY", "0")
            compress_value = os.environ.get("LU_TASK_LOG_COMPRESS", "0")
            if (not 0 <= hour <= 23 or apply_value not in {"0", "1"} or compress_value not in {"0", "1"}
                    or args.apply or args.compress_logs):
                raise ValueError("invalid nightly retention settings")
        except ValueError:
            _journal(SweepResult(withheld="settings", errors=1), apply=False, started=started)
            return 1
        if as_of.hour != hour:
            return 0
        apply = apply_value == "1"
        compress = apply and compress_value == "1"
    try:
        result = sweep(
            tasks_dir(),
            as_of=as_of.timestamp(),
            settings=settings,
            cutoff=as_of.timestamp() - args.min_age_days * 86400,
            record_cutoff=as_of.timestamp() - args.record_age_days * 86400,
            inputs_cutoff=as_of.timestamp() - args.inputs_age_days * 86400,
            compress_cutoff=as_of.timestamp() - compress_age_days * 86400,
            apply=apply,
            compress=compress,
            compress_min_bytes=compress_min_bytes,
        )
    except (OSError, ValueError, RuntimeError, OverflowError) as error:
        result = SweepResult(withheld="task_inventory", errors=1, withheld_error=_error_code(error))
    if args.receipt:
        try:
            fd = os.open(args.receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                receipt_settings = {
                    "policy": _POLICY, "payload_days": args.min_age_days, "record_days": args.record_age_days,
                    "refused_age_days": settings.get("refused_age_days", 1),
                    "pack_artifacts": settings.get("pack_artifacts", False),
                    "retire_refusals": settings.get("retire_refusals", False),
                    "compress_tracker_logs": comp_cfg.get("compress_tracker_logs", True),
                    "inputs_days": args.inputs_age_days, "compress_days": compress_age_days,
                    "compress_min_bytes": compress_min_bytes, "compress_logs": compress, "apply": apply,
                }
                json.dump(_receipt(result, as_of, args.code_sha, receipt_settings), stream, sort_keys=True)
                stream.write("\n")
        except OSError:
            result.errors += 1
    _journal(result, apply=apply, started=started)
    return int(bool(result.errors))


if __name__ == "__main__":
    # Upstream readers may log rejected filenames. The journal contract permits
    # only aggregate fields, and the optional receipt holds the private detail.
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
