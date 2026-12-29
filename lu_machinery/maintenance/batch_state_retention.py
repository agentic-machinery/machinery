#!/usr/bin/env python3
"""Shrink clean read-only snapshot sidecars and prune expired JUnit attempts under batch_state.

Use this to turn old terminal ``tasks/*.snapshots/`` directories that recorded an
explicit clean checkout into a ``digest.json`` and to remove expired regular
``telemetry/junit/<repo>/<run_id>/<run_attempt>/`` directories older than the
process report window. Do not use it to delete manifests, atlas output,
open-model data, or any other batch_state subtree: those are reported and left
untouched. Dry-run is the default; pass ``--apply`` to write.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import sys
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# The package directory, from the unresolved file location. A literal scripts/
# join is the machinery package name (design-v1 amendment 1). It and its parent go
# on sys.path only for file-path invocation; neither is a state or product root.
_PACKAGE_DIR = Path(os.path.abspath(__file__)).parents[1]
for _path in (_PACKAGE_DIR.parent, _PACKAGE_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import state_root
from lu_machinery.orchestration import worktree_claims
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES, WorktreeLockError


def _mp(relative: str) -> str:
    return f"{Path(os.path.abspath(__file__)).parents[1].name}/{relative}"


# A clean verdict already lives on the task record, so the full JSON has no
# forensic value after a day. Seven days reclaimed nothing: the dirs are younger.
DEFAULT_MIN_AGE_DAYS = 1.0
# The weekly process report compares two 7-day weeks (14 days); 15 days keeps a
# full day of margin beyond the report window before staged JUnit attempts expire.
DEFAULT_JUNIT_MIN_AGE_DAYS = 15.0
DEFAULT_ONE_OFF_MIN_BYTES = 100 * 1024 * 1024
DEFAULT_LOCK_TIMEOUT_S = 5.0
_JUNIT_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_POSITIVE_INT_RE = re.compile(r"[1-9][0-9]*\Z")
_MAX_GITHUB_ID = 2**63 - 1
_READ_ONLY_CHECKOUT_SNAPSHOT_SUFFIX = ".snapshots"
_READ_ONLY_SNAPSHOT_DIGEST_NAME = "digest.json"
_READ_ONLY_SNAPSHOT_RETENTION_DIGEST = "digest"
_SNAPSHOT_SUFFIX = _READ_ONLY_CHECKOUT_SNAPSHOT_SUFFIX
_PHASES = ("pre", "post")
# ``path_safety`` does not open by directory fd. Every name below the
# batch_state fd is a single path component; ``..`` and symlinks never become
# a path string passed to open/stat/replace/unlink.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
# ``_temp_name`` is ``.{name}.{pid}.{16 hex}.tmp``. Only that shape is ours.
_OWN_TEMP_RE = re.compile(r"^\..+\.[0-9]+\.[0-9a-f]{16}\.tmp\Z")
_OWN_TEMP_MAX_AGE_S = 60 * 60


def _canonical_snapshot_bytes(snapshot: dict[str, str] | None) -> bytes:
    payload = snapshot if isinstance(snapshot, dict) else {}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _snapshot_digest_phase(snapshot: dict[str, str] | None) -> dict[str, Any]:
    raw = _canonical_snapshot_bytes(snapshot)
    payload = snapshot if isinstance(snapshot, dict) else {}
    return {"sha256": hashlib.sha256(raw).hexdigest(), "entries": len(payload)}


def read_only_snapshot_digest(
    pre: dict[str, str] | None,
    post: dict[str, str] | None,
) -> dict[str, Any]:
    """Content digest of the two canonical checkout snapshots."""
    return {"pre": _snapshot_digest_phase(pre), "post": _snapshot_digest_phase(post)}


def worktree_lock(path: Path | str, timeout_s: float | None = None) -> contextlib.AbstractContextManager[None]:
    """Use the shared repository lock also held by dispatch and record movers."""
    return worktree_claims.worktree_lock(
        path, lock_dir=worktree_claims.repository_lock_dir(state_root()), timeout_s=timeout_s,
    )


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _record_age_days(record: dict[str, Any], mtime_ns: int, now: datetime) -> float:
    finished = _parse_ts(record.get("finished_at"))
    if finished is None:
        finished = datetime.fromtimestamp(mtime_ns / 1e9, UTC)
    return (now - finished).total_seconds() / 86400.0


def _record_lock_target(record: Mapping[str, Any], record_path: Path) -> str:
    """The checkout lock archive uses, so a relative recorded path is not read from the cwd.

    An unattributed relative path raises :class:`WorktreeLockError`. Callers
    report that record unknown and leave it in place.
    """
    from lu_machinery.orchestration.stale_task_records import _record_lock_target as anchored_lock_target

    return anchored_lock_target(record, record_path)


def _component(name: str) -> bool:
    return name not in {"", ".", ".."} and "/" not in name and "\x00" not in name


def _open_root(batch_state: Path) -> int:
    """Open the real ``batch_state`` directory. A symlink or any other name is refused."""
    if batch_state.name != "batch_state":
        raise ValueError(f"refusing to sweep {batch_state}: path must be a directory named batch_state")
    try:
        return os.open(batch_state, _DIR_FLAGS)
    except OSError as exc:
        raise ValueError(f"refusing to sweep {batch_state}: path must be a directory named batch_state") from exc


def _open_dir(dir_fd: int, name: str) -> int | None:
    if not _component(name):
        return None
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None


def _lstat_at(dir_fd: int, name: str) -> os.stat_result | None:
    if not _component(name):
        return None
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None


def _is_regular(dir_fd: int, name: str) -> bool:
    info = _lstat_at(dir_fd, name)
    return info is not None and stat.S_ISREG(info.st_mode)


def _read_regular_at(dir_fd: int, name: str) -> bytes | None:
    """Read one regular file in ``dir_fd``. A symlink or a swap of ``name`` is not followed."""
    if not _component(name):
        return None
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _temp_name(name: str) -> str:
    """A private name inside one directory fd. A leftover ``.{name}.tmp.{pid}`` does not match it."""
    return f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"


def _original_mode(dir_fd: int, name: str) -> int | None:
    """Permission bits of the regular file ``name``, from the inode ``open`` returned."""
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(info.st_mode):
        return None
    return stat.S_IMODE(info.st_mode)


def _write_bytes_at(dir_fd: int, name: str, raw: bytes) -> None:
    """Create or replace ``name`` inside ``dir_fd`` without a path below the root fd.

    The temp name is unique, so a stale ``.{name}.tmp.{pid}`` left by a killed
    run cannot make ``O_EXCL`` fail. On any failure after the temp is created,
    that temp is unlinked; a name this call did not create is left alone.
    Replacing a regular file keeps that file's mode. A new name is owner-only.
    """
    if not _component(name):
        raise OSError(errno.EINVAL, f"refusing to write {name}: symlink or path outside batch_state")
    preserved = _original_mode(dir_fd, name)
    tmp = _temp_name(name)
    if not _component(tmp):
        raise OSError(errno.EINVAL, f"refusing to write {tmp}")
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        preserved if preserved is not None else 0o600,
        dir_fd=dir_fd,
    )
    try:
        view = memoryview(raw)
        while view:
            view = view[os.write(fd, view) :]
        if preserved is not None:
            os.fchmod(fd, preserved)
    except OSError:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise
    os.close(fd)
    try:
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise


def _reap_own_temps(dir_fd: int, rel_dir: str, *, now: datetime, apply: bool) -> list[dict[str, str]]:
    """Report this sweep's temp files in ``dir_fd`` once they are older than an hour.

    Unlink them only when ``apply`` is true. Dry-run reports the same names and
    leaves every inode in place. The name must match :func:`_temp_name` exactly.
    The open uses ``O_NOFOLLOW`` on ``dir_fd``, so a symlink of that name is
    left in place. A younger file may belong to a live writer and is left alone.
    """
    cutoff = now.timestamp() - _OWN_TEMP_MAX_AGE_S
    matched: list[dict[str, str]] = []
    for name in _names(dir_fd):
        if _OWN_TEMP_RE.fullmatch(name) is None:
            continue
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
        except OSError:
            continue
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
            continue
        if apply:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                continue
        matched.append({"dir": rel_dir, "name": name})
    return matched


def _collect_own_temps(
    temps_removed: list[dict[str, str]],
    temps_would_remove: list[dict[str, str]],
    dir_fd: int,
    rel_dir: str,
    *,
    now: datetime,
    apply: bool,
) -> None:
    """Record stale own-temps. Only the apply pass unlinks them."""
    found = _reap_own_temps(dir_fd, rel_dir, now=now, apply=apply)
    if apply:
        temps_removed.extend(found)
    else:
        temps_would_remove.extend(found)


def _unlink_regular_at(dir_fd: int, name: str) -> None:
    if not _is_regular(dir_fd, name):
        return
    with contextlib.suppress(OSError):
        os.unlink(name, dir_fd=dir_fd)


def _file_bytes_at(dir_fd: int, name: str) -> int:
    info = _lstat_at(dir_fd, name)
    if info is None or not stat.S_ISREG(info.st_mode):
        return 0
    return info.st_size


def _tree_bytes_at(dir_fd: int) -> int:
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return 0
    total = 0
    for name in names:
        info = _lstat_at(dir_fd, name)
        if info is None or stat.S_ISLNK(info.st_mode):
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
        elif stat.S_ISDIR(info.st_mode):
            child = _open_dir(dir_fd, name)
            if child is None:
                continue
            try:
                total += _tree_bytes_at(child)
            finally:
                os.close(child)
    return total


def _names(dir_fd: int) -> list[str]:
    try:
        return sorted(os.listdir(dir_fd))
    except OSError:
        return []


def _one_off_files_at(dir_fd: int, *, now: datetime, prefix: str = "") -> list[dict[str, Any]]:
    """List large files for owner disposition, without following symlinks or deleting."""
    rows: list[dict[str, Any]] = []
    for name in _names(dir_fd):
        if not prefix and name == "tasks":
            # Managed task sidecars are retention inputs, not one-off outputs.
            continue
        info = _lstat_at(dir_fd, name)
        if info is None:
            continue
        relative = f"{prefix}/{name}" if prefix else name
        if stat.S_ISREG(info.st_mode) and info.st_size >= DEFAULT_ONE_OFF_MIN_BYTES:
            rows.append(
                {
                    "path": relative,
                    "bytes": info.st_size,
                    "age_days": max(0.0, (now.timestamp() - info.st_mtime) / 86400),
                    "action": "report_only",
                }
            )
        elif stat.S_ISDIR(info.st_mode):
            child = _open_dir(dir_fd, name)
            if child is not None:
                try:
                    rows.extend(_one_off_files_at(child, now=now, prefix=relative))
                finally:
                    os.close(child)
    return rows


@contextlib.contextmanager
def _task_record_lock(parent_fd: int, record_name: str) -> Iterator[None]:
    """Lock ``<record>.lock`` in ``parent_fd`` — the same file :func:`task_state_lock` uses.

    ``Path.with_suffix(suffix + ".lock")`` on ``foo.json`` is ``foo.json.lock``.
    Opening it through the directory fd keeps a parent-directory swap from
    redirecting the lock.
    """
    fd = os.open(
        record_name + ".lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=parent_fd,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _hot_pair(parent_fd: int, record_name: str, snapshot_name: str, snap_fd: int) -> bool:
    """True when the record and snapshot dir are still the hot names we locked.

    Archive renames both out of this directory. A leftover fd must not be
    treated as the hot path, and a replaced directory inode must not either.
    """
    record = _lstat_at(parent_fd, record_name)
    current = _lstat_at(parent_fd, snapshot_name)
    if record is None or current is None:
        return False
    if not stat.S_ISREG(record.st_mode) or not stat.S_ISDIR(current.st_mode):
        return False
    held = os.fstat(snap_fd)
    return (current.st_dev, current.st_ino) == (held.st_dev, held.st_ino)


def _phase_snapshots(snap_fd: int) -> tuple[dict[str, str], dict[str, str]] | None:
    """Return parsed phase maps when both files are regular JSON objects in ``snap_fd``."""
    loaded: list[dict[str, str]] = []
    for phase in _PHASES:
        raw = _read_regular_at(snap_fd, f"read_only_checkout_{phase}.json")
        if raw is None:
            return None
        try:
            payload = json_depth.loads(raw, max_depth=512)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        loaded.append(payload)
    return loaded[0], loaded[1]


def _explicit_clean(record: dict[str, Any]) -> bool:
    """True only when the record itself says the checkout was clean.

    A missing key is not a clean verdict: older records predate the field and
    must keep their full sidecars.
    """
    if "read_only_mutation_paths" not in record or "read_only_checkout_snapshot_error" not in record:
        return False
    return record["read_only_mutation_paths"] == [] and record["read_only_checkout_snapshot_error"] is None


def _eligible(
    record: dict[str, Any] | None,
    info: os.stat_result | None,
    *,
    min_age_days: float,
    now: datetime,
) -> bool:
    if record is None or info is None or not _explicit_clean(record):
        return False
    status = record.get("status")
    try:
        released = status in RELEASED_TASK_STATUSES
    except TypeError:
        return False
    if not released:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return _record_age_days(record, info.st_mtime_ns, now) >= min_age_days


def _read_record_at(parent_fd: int, record_name: str) -> dict[str, Any] | None:
    raw = _read_regular_at(parent_fd, record_name)
    if raw is None:
        return None
    try:
        loaded = json_depth.loads(raw, max_depth=512)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _record_name_for(snapshot_name: str) -> str | None:
    if not snapshot_name.endswith(_SNAPSHOT_SUFFIX):
        return None
    stem = snapshot_name[: -len(_SNAPSHOT_SUFFIX)]
    if not stem or not _component(stem):
        return None
    return f"{stem}.json"


def _digest_bytes(pre: dict[str, str], post: dict[str, str]) -> bytes:
    return json.dumps(read_only_snapshot_digest(pre, post), separators=(",", ":")).encode("utf-8")


def _apply_one(
    parent_fd: int,
    snapshot_name: str,
    record_name: str,
    logical_record: Path,
    observed: dict[str, Any],
    *,
    observed_status: Any,
    observed_nonce: Any,
    min_age_days: float,
    now: datetime,
    crash_after: str | None,
    on_after_digest: Callable[[], None] | None,
) -> dict[str, str] | None:
    """Digest one sidecar. Return the action row, or None to skip.

    Lock order is the checkout lock, then the per-task record lock
    (``<record>.json.lock``, the file :func:`task_state_lock` uses). Every
    mover of a task record:

    * this sweep: checkout lock, then the per-task lock, for the whole rewrite
    * dispatch (``_write_state_atomic``): the checkout lock, then the per-task lock
    * ``delegate._archive_task_artifacts`` (``--force-new``): the per-task lock
      around the rename, released before dispatch takes the checkout lock
    * ``stale_task_records._restore_group``: the per-task lock on the archived
      record around that record's move
    * ``stale_task_records.archive_terminal``: the checkout lock
      (:func:`_record_lock_target`) while it renames the record and its sidecar

    Taking the per-task lock and then waiting on the checkout lock deadlocks
    a holder that already has the checkout lock and is waiting for the per-task
    lock. ``_archive_task_artifacts`` does not do that: it drops the per-task
    lock before dispatch acquires the checkout lock. Under both locks the
    record and the snapshot directory must still be the hot names; if a mover
    has already moved them, this returns without writing a hot record back.
    One record's ``OSError`` is that record's error; it does not abort the sweep.
    """
    try:
        held_target = _record_lock_target(observed, logical_record)
    except WorktreeLockError:
        return {"action": "skipped", "skip_reason": "worktree path state unknown"}
    try:
        with (
            worktree_lock(held_target, timeout_s=DEFAULT_LOCK_TIMEOUT_S),
            _task_record_lock(parent_fd, record_name),
        ):
            if not _is_regular(parent_fd, record_name):
                return None
            snap_fd = _open_dir(parent_fd, snapshot_name)
            if snap_fd is None or not _hot_pair(parent_fd, record_name, snapshot_name, snap_fd):
                if snap_fd is not None:
                    os.close(snap_fd)
                return None
            try:
                current = _read_record_at(parent_fd, record_name)
                info = _lstat_at(parent_fd, record_name)
                if current is None:
                    return None
                try:
                    current_target = _record_lock_target(current, logical_record)
                except WorktreeLockError:
                    return {"action": "skipped", "skip_reason": "worktree path state unknown"}
                if current_target != held_target:
                    return {"action": "skipped", "skip_reason": "worktree path state unknown"}
                if current.get("status") != observed_status or current.get("run_nonce") != observed_nonce:
                    return None
                if not _eligible(current, info, min_age_days=min_age_days, now=now):
                    return None
                phases = _phase_snapshots(snap_fd)
                if phases is None:
                    return None
                pre, post = phases
                _write_bytes_at(snap_fd, _READ_ONLY_SNAPSHOT_DIGEST_NAME, _digest_bytes(pre, post))
                if crash_after == "digest":
                    raise RuntimeError("crash after digest")
                if on_after_digest is not None:
                    on_after_digest()
                if not _hot_pair(parent_fd, record_name, snapshot_name, snap_fd):
                    return None
                current["read_only_snapshot_retention"] = _READ_ONLY_SNAPSHOT_RETENTION_DIGEST
                _write_bytes_at(
                    parent_fd,
                    record_name,
                    json.dumps(current, indent=2, default=str).encode("utf-8"),
                )
                if crash_after == "record":
                    raise RuntimeError("crash after record")
                for phase in _PHASES:
                    _unlink_regular_at(snap_fd, f"read_only_checkout_{phase}.json")
                return {"action": "digested"}
            finally:
                os.close(snap_fd)
    except WorktreeLockError:
        return None
    except OSError as exc:
        return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}


def _measure_candidate(
    parent_fd: int,
    rel_dir: str,
    snapshot_name: str,
    *,
    root: Path,
    min_age_days: float,
    now: datetime,
    apply: bool,
    on_before_lock: Callable[[], None] | None,
    on_after_digest: Callable[[], None] | None,
    crash_after: str | None,
) -> tuple[dict[str, Any], int] | None:
    record_name = _record_name_for(snapshot_name)
    if record_name is None:
        return None
    info = _lstat_at(parent_fd, record_name)
    record = _read_record_at(parent_fd, record_name)
    if not _eligible(record, info, min_age_days=min_age_days, now=now) or record is None:
        return None
    logical_record = Path(os.path.abspath(os.path.join(os.fspath(root), rel_dir, record_name)))
    try:
        _record_lock_target(record, logical_record)
    except WorktreeLockError:
        return {
            "snapshot_dir": f"{rel_dir}/{snapshot_name}",
            "task_id": record.get("task_id") if record else record_name[: -len(".json")],
            "status": record.get("status") if record else None,
            "reclaimable_bytes": 0,
            "action": "skipped",
            "skip_reason": "worktree path state unknown",
        }, 0
    snap_fd = _open_dir(parent_fd, snapshot_name)
    if snap_fd is None:
        return None
    try:
        phases = _phase_snapshots(snap_fd)
        if phases is None:
            return None
        pre, post = phases
        digest_raw = _digest_bytes(pre, post)
        before = sum(_file_bytes_at(snap_fd, f"read_only_checkout_{phase}.json") for phase in _PHASES)
    finally:
        os.close(snap_fd)
    reclaimed = before - len(digest_raw)
    row = {
        "snapshot_dir": f"{rel_dir}/{snapshot_name}",
        "task_id": record.get("task_id") if record else record_name[: -len(".json")],
        "status": record.get("status") if record else None,
        "reclaimable_bytes": reclaimed,
        "action": "would_digest",
    }
    if apply:
        if on_before_lock is not None:
            on_before_lock()
        outcome = _apply_one(
            parent_fd,
            snapshot_name,
            record_name,
            Path(os.path.abspath(os.path.join(os.fspath(root), rel_dir, record_name))),
            record,
            observed_status=record.get("status"),
            observed_nonce=record.get("run_nonce"),
            min_age_days=min_age_days,
            now=now,
            crash_after=crash_after,
            on_after_digest=on_after_digest,
        )
        if outcome is None:
            return None
        row["action"] = outcome["action"]
        if outcome.get("skip_reason"):
            row["skip_reason"] = outcome["skip_reason"]
            row["reclaimable_bytes"] = 0
            return row, 0
        if outcome["action"] == "error":
            row["error"] = outcome["error"]
            return row, 0
    return row, reclaimed


def _validate_age_days(value: float, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return float(value)


def _age_days_from_ns(mtime_ns: int, now: datetime) -> float | None:
    try:
        modified = datetime.fromtimestamp(mtime_ns / 1e9, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return (now - modified).total_seconds() / 86400.0


def _is_repo_key(name: str) -> bool:
    return _component(name) and _JUNIT_REPO_RE.fullmatch(name) is not None


def _is_positive_int(name: str) -> bool:
    return _component(name) and len(name) <= 19 and _POSITIVE_INT_RE.fullmatch(name) is not None and int(name) <= _MAX_GITHUB_ID


def _stat_entry(dir_fd: int, name: str) -> tuple[os.stat_result | None, str | None]:
    """Lstat ``name`` in ``dir_fd``, distinguishing vanished from unreadable."""
    if not _component(name):
        return None, "unrecognized_name"
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False), None
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "unreadable"


def _inspect_junit_attempt(
    attempt_fd: int,
    *,
    junit_min_age_days: float,
    now: datetime,
) -> tuple[str, dict[str, Any]]:
    """Classify one opened JUnit attempt directory without following symlinks."""
    try:
        dir_stat = os.fstat(attempt_fd)
        names = sorted(os.listdir(attempt_fd))
    except OSError:
        return "kept", {"bytes": 0, "files": 0, "age_days": None, "reason": "unreadable"}

    newest_mtime_ns = dir_stat.st_mtime_ns
    total_bytes = 0
    regular_count = 0
    has_non_regular = False

    for name in names:
        if not _component(name):
            has_non_regular = True
            continue
        try:
            info = os.stat(name, dir_fd=attempt_fd, follow_symlinks=False)
        except OSError:
            return "kept", {
                "bytes": _tree_bytes_at(attempt_fd),
                "files": regular_count,
                "age_days": None,
                "reason": "unreadable",
            }
        if not stat.S_ISREG(info.st_mode):
            has_non_regular = True
            continue
        total_bytes += info.st_size
        regular_count += 1
        if info.st_mtime_ns > newest_mtime_ns:
            newest_mtime_ns = info.st_mtime_ns

    if has_non_regular:
        return "kept", {
            "bytes": _tree_bytes_at(attempt_fd),
            "files": regular_count,
            "age_days": None,
            "reason": "non_regular_entry",
        }

    age_days = _age_days_from_ns(newest_mtime_ns, now)
    if age_days is None:
        return "kept", {
            "bytes": total_bytes,
            "files": regular_count,
            "age_days": None,
            "reason": "mtime_unknown",
        }
    if age_days < junit_min_age_days:
        return "kept", {
            "bytes": total_bytes,
            "files": regular_count,
            "age_days": round(age_days, 3),
            "reason": "within_retention_window",
        }
    return "candidate", {
        "bytes": total_bytes,
        "files": regular_count,
        "age_days": round(age_days, 3),
    }


def _remove_junit_attempt(
    run_fd: int,
    attempt_name: str,
    attempt_fd: int,
    *,
    junit_min_age_days: float,
    now: datetime,
) -> dict[str, Any]:
    """Re-verify an expired regular attempt directory and remove its files and dir."""
    try:
        held_dir = os.fstat(attempt_fd)
        current_dir = os.stat(attempt_name, dir_fd=run_fd, follow_symlinks=False)
    except FileNotFoundError:
        return {"action": "skipped", "skip_reason": "attempt_changed"}
    except OSError as exc:
        return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}

    if not stat.S_ISDIR(current_dir.st_mode) or (current_dir.st_dev, current_dir.st_ino) != (
        held_dir.st_dev,
        held_dir.st_ino,
    ):
        return {"action": "skipped", "skip_reason": "attempt_changed"}

    dir_age = _age_days_from_ns(held_dir.st_mtime_ns, now)
    if dir_age is None:
        return {"action": "skipped", "skip_reason": "mtime_unknown"}
    if dir_age < junit_min_age_days:
        return {"action": "skipped", "skip_reason": "within_retention_window"}

    try:
        names = sorted(os.listdir(attempt_fd))
    except OSError as exc:
        return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}

    verified: list[tuple[str, int, int, int]] = []
    for name in names:
        if not _component(name):
            return {"action": "skipped", "skip_reason": "non_regular_entry"}
        try:
            info = os.stat(name, dir_fd=attempt_fd, follow_symlinks=False)
        except FileNotFoundError:
            return {"action": "skipped", "skip_reason": "attempt_changed"}
        except OSError as exc:
            return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}
        if not stat.S_ISREG(info.st_mode):
            return {"action": "skipped", "skip_reason": "non_regular_entry"}
        entry_age = _age_days_from_ns(info.st_mtime_ns, now)
        if entry_age is None:
            return {"action": "skipped", "skip_reason": "mtime_unknown"}
        if entry_age < junit_min_age_days:
            return {"action": "skipped", "skip_reason": "within_retention_window"}
        verified.append((name, info.st_dev, info.st_ino, info.st_size))

    reclaimed_bytes = 0
    for name, dev, ino, size in verified:
        try:
            info = os.stat(name, dir_fd=attempt_fd, follow_symlinks=False)
        except FileNotFoundError:
            return {"action": "skipped", "skip_reason": "attempt_changed"}
        except OSError as exc:
            return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}
        entry_age = _age_days_from_ns(info.st_mtime_ns, now)
        if (
            not stat.S_ISREG(info.st_mode)
            or (info.st_dev, info.st_ino) != (dev, ino)
            or entry_age is None
            or entry_age < junit_min_age_days
        ):
            return {"action": "skipped", "skip_reason": "attempt_changed"}
        try:
            os.unlink(name, dir_fd=attempt_fd)
        except OSError as exc:
            return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}
        reclaimed_bytes += size

    try:
        current_dir = os.stat(attempt_name, dir_fd=run_fd, follow_symlinks=False)
        if not stat.S_ISDIR(current_dir.st_mode) or (current_dir.st_dev, current_dir.st_ino) != (
            held_dir.st_dev,
            held_dir.st_ino,
        ):
            return {"action": "skipped", "skip_reason": "attempt_changed"}
        os.rmdir(attempt_name, dir_fd=run_fd)
    except OSError as exc:
        return {"action": "error", "error": errno.errorcode.get(exc.errno or 0, "OSError")}
    return {"action": "removed", "reclaimed_bytes": reclaimed_bytes}


def _rmdir_if_empty_same_inode(parent_fd: int, name: str, child_fd: int) -> bool:
    """Remove ``name`` from ``parent_fd`` only if it is still ``child_fd`` and empty."""
    try:
        if os.listdir(child_fd):
            return False
        held = os.fstat(child_fd)
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
            return False
        os.rmdir(name, dir_fd=parent_fd)
        return True
    except OSError:
        return False


def _kept_row(
    path: str,
    *,
    nbytes: int,
    reason: str,
    files: int | None = None,
    age_days: float | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "path": path,
        "bytes": nbytes,
        "reclaimable_bytes": 0,
        "action": "kept",
        "reason": reason,
    }
    if files is not None:
        row["files"] = files
    if age_days is not None:
        row["age_days"] = age_days
    return row


def _open_checked_dir(
    parent_fd: int,
    name: str,
    rel_path: str,
    kept: list[dict[str, Any]],
) -> int | None:
    """Open ``name`` inside ``parent_fd`` as a plain directory, recording non-dirs/errors in ``kept``."""
    info, err = _stat_entry(parent_fd, name)
    if err is not None:
        kept.append(_kept_row(rel_path, nbytes=0, reason=err))
        return None
    if info is None:
        return None
    if not stat.S_ISDIR(info.st_mode):
        kept.append(
            _kept_row(
                rel_path,
                nbytes=info.st_size if stat.S_ISREG(info.st_mode) else 0,
                reason="not_directory",
            )
        )
        return None
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError:
        kept.append(_kept_row(rel_path, nbytes=0, reason="unreadable"))
        return None


def _list_dir_or_keep(dir_fd: int, rel_path: str, kept: list[dict[str, Any]]) -> list[str] | None:
    try:
        return sorted(os.listdir(dir_fd))
    except OSError:
        kept.append(_kept_row(rel_path, nbytes=0, reason="unreadable"))
        return None


def _process_junit_attempt(
    run_fd: int,
    attempt_name: str,
    attempt_rel: str,
    *,
    junit_min_age_days: float,
    now: datetime,
    apply: bool,
    candidates: list[dict[str, Any]],
    kept: list[dict[str, Any]],
) -> tuple[int, bool]:
    """Inspect and optionally remove one JUnit attempt directory. Return ``(reclaimed_bytes, removed)``."""
    attempt_fd = _open_checked_dir(run_fd, attempt_name, attempt_rel, kept)
    if attempt_fd is None:
        return 0, False
    try:
        if not _is_positive_int(attempt_name):
            kept.append(_kept_row(attempt_rel, nbytes=_tree_bytes_at(attempt_fd), reason="unrecognized_name"))
            return 0, False
        kind, meta = _inspect_junit_attempt(attempt_fd, junit_min_age_days=junit_min_age_days, now=now)
        if kind == "kept":
            kept.append(
                _kept_row(
                    attempt_rel,
                    nbytes=meta["bytes"],
                    reason=meta["reason"],
                    files=meta["files"],
                    age_days=meta["age_days"],
                )
            )
            return 0, False
        row: dict[str, Any] = {
            "path": attempt_rel,
            "bytes": meta["bytes"],
            "reclaimable_bytes": meta["bytes"],
            "files": meta["files"],
            "age_days": meta["age_days"],
            "action": "would_remove",
        }
        if not apply:
            candidates.append(row)
            return int(meta["bytes"]), False
        outcome = _remove_junit_attempt(
            run_fd,
            attempt_name,
            attempt_fd,
            junit_min_age_days=junit_min_age_days,
            now=now,
        )
        if outcome["action"] == "removed":
            reclaimed = int(outcome["reclaimed_bytes"])
            row["action"] = "removed"
            row["bytes"] = reclaimed
            row["reclaimable_bytes"] = reclaimed
            candidates.append(row)
            return reclaimed, True
        if outcome["action"] == "skipped":
            kept.append(
                _kept_row(
                    attempt_rel,
                    nbytes=_tree_bytes_at(attempt_fd),
                    reason=outcome["skip_reason"],
                    files=meta["files"],
                    age_days=meta["age_days"],
                )
            )
            return 0, False
        row["action"] = "error"
        row["error"] = outcome["error"]
        row["reclaimable_bytes"] = 0
        candidates.append(row)
        return 0, False
    finally:
        os.close(attempt_fd)


def _sweep_junit_run(
    repo_fd: int,
    run_name: str,
    run_rel: str,
    *,
    junit_min_age_days: float,
    now: datetime,
    apply: bool,
    candidates: list[dict[str, Any]],
    kept: list[dict[str, Any]],
) -> tuple[int, bool]:
    """Sweep one ``<run_id>`` directory. Return ``(reclaimable_bytes, run_dir_removed)``."""
    run_fd = _open_checked_dir(repo_fd, run_name, run_rel, kept)
    if run_fd is None:
        return 0, False
    try:
        if not _is_positive_int(run_name):
            kept.append(_kept_row(run_rel, nbytes=_tree_bytes_at(run_fd), reason="unrecognized_name"))
            return 0, False
        attempt_names = _list_dir_or_keep(run_fd, run_rel, kept)
        if attempt_names is None:
            return 0, False
        reclaimable = 0
        removed_any = False
        for attempt_name in attempt_names:
            bytes_here, removed = _process_junit_attempt(
                run_fd,
                attempt_name,
                f"{run_rel}/{attempt_name}",
                junit_min_age_days=junit_min_age_days,
                now=now,
                apply=apply,
                candidates=candidates,
                kept=kept,
            )
            reclaimable += bytes_here
            removed_any = removed_any or removed
        run_removed = bool(apply and removed_any and _rmdir_if_empty_same_inode(repo_fd, run_name, run_fd))
        return reclaimable, run_removed
    finally:
        os.close(run_fd)


def _sweep_junit_tree(
    root_fd: int,
    *,
    junit_min_age_days: float,
    now: datetime,
    apply: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Measure and optionally prune expired regular ``telemetry/junit`` attempts."""
    candidates: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    reclaimable_bytes = 0
    remaining_bytes = 0

    def _finish() -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        summary = {
            "min_age_days": junit_min_age_days,
            "candidates": candidates,
            "kept": kept,
            "reclaimable_bytes": reclaimable_bytes,
            "kept_bytes": sum(row["bytes"] for row in kept),
            "bytes": remaining_bytes,
        }
        return summary, candidates, reclaimable_bytes

    telemetry_fd = _open_checked_dir(root_fd, "telemetry", "telemetry", kept)
    if telemetry_fd is None:
        return _finish()
    try:
        junit_fd = _open_checked_dir(telemetry_fd, "junit", "telemetry/junit", kept)
        if junit_fd is None:
            return _finish()
        try:
            repo_names = _list_dir_or_keep(junit_fd, "telemetry/junit", kept)
            if repo_names is None:
                return _finish()
            for repo_name in repo_names:
                repo_rel = f"telemetry/junit/{repo_name}"
                repo_fd = _open_checked_dir(junit_fd, repo_name, repo_rel, kept)
                if repo_fd is None:
                    continue
                try:
                    if not _is_repo_key(repo_name):
                        kept.append(_kept_row(repo_rel, nbytes=_tree_bytes_at(repo_fd), reason="unrecognized_name"))
                        continue
                    run_names = _list_dir_or_keep(repo_fd, repo_rel, kept)
                    if run_names is None:
                        continue
                    removed_any_run = False
                    for run_name in run_names:
                        bytes_here, run_removed = _sweep_junit_run(
                            repo_fd,
                            run_name,
                            f"{repo_rel}/{run_name}",
                            junit_min_age_days=junit_min_age_days,
                            now=now,
                            apply=apply,
                            candidates=candidates,
                            kept=kept,
                        )
                        reclaimable_bytes += bytes_here
                        removed_any_run = removed_any_run or run_removed
                    if apply and removed_any_run:
                        _rmdir_if_empty_same_inode(junit_fd, repo_name, repo_fd)
                finally:
                    os.close(repo_fd)
            remaining_bytes = _tree_bytes_at(junit_fd)
        finally:
            os.close(junit_fd)
    finally:
        os.close(telemetry_fd)

    return _finish()


def plan_retention(
    batch_state: Path,
    *,
    min_age_days: float = DEFAULT_MIN_AGE_DAYS,
    junit_min_age_days: float = DEFAULT_JUNIT_MIN_AGE_DAYS,
    apply: bool = False,
    apply_snapshots: bool = True,
    measure_sizes: bool = True,
    now: datetime | None = None,
    on_before_lock: Callable[[], None] | None = None,
    on_after_digest: Callable[[], None] | None = None,
    crash_after: str | None = None,
) -> dict[str, Any]:
    """Measure every batch_state subtree. Rewrite only eligible sidecars and prune expired JUnit attempts.

    With ``measure_sizes=False``, directory sizes and the overall byte count
    are unknown (JSON null). Every selection and reclaimable total is still computed.
    ``batch_state`` must be a directory named ``batch_state``. A symlink at any
    level is ignored: every open, stat, write, unlink, and rmdir below that
    directory uses a descriptor opened with ``O_NOFOLLOW``. Non-terminal tasks,
    snapshot dirs without an explicit clean verdict, in-window JUnit attempts,
    and JUnit attempt dirs holding non-regular entries are left as they are.
    """
    validated_min_age = _validate_age_days(min_age_days, name="min_age_days")
    validated_junit_age = _validate_age_days(junit_min_age_days, name="junit_min_age_days")
    root_fd = _open_root(batch_state)
    try:
        return _plan_open(
            batch_state,
            root_fd,
            min_age_days=validated_min_age,
            junit_min_age_days=validated_junit_age,
            apply=apply,
            apply_snapshots=apply and apply_snapshots,
            measure_sizes=measure_sizes,
            now=now or datetime.now(UTC),
            on_before_lock=on_before_lock,
            on_after_digest=on_after_digest,
            crash_after=crash_after,
        )
    finally:
        os.close(root_fd)


def _plan_open(
    batch_state: Path,
    root_fd: int,
    *,
    min_age_days: float,
    junit_min_age_days: float,
    apply: bool,
    apply_snapshots: bool,
    measure_sizes: bool,
    now: datetime,
    on_before_lock: Callable[[], None] | None,
    on_after_digest: Callable[[], None] | None,
    crash_after: str | None,
) -> dict[str, Any]:
    reclaimable_by_top: dict[str, int] = {}
    selected: list[dict[str, Any]] = []
    temps_removed: list[dict[str, str]] = []
    temps_would_remove: list[dict[str, str]] = []
    tasks_fd = _open_dir(root_fd, "tasks")
    if tasks_fd is not None:
        try:
            parents = [("tasks", tasks_fd)]
            archive_fd = _open_dir(tasks_fd, ARCHIVE_DIR_NAME)
            if archive_fd is not None:
                parents.append((f"tasks/{ARCHIVE_DIR_NAME}", archive_fd))
            try:
                for rel_dir, parent_fd in parents:
                    _collect_own_temps(temps_removed, temps_would_remove, parent_fd, rel_dir, now=now, apply=apply_snapshots)
                    for snapshot_name in _names(parent_fd):
                        info = _lstat_at(parent_fd, snapshot_name)
                        if (
                            info is None
                            or not snapshot_name.endswith(_SNAPSHOT_SUFFIX)
                            or not stat.S_ISDIR(info.st_mode)
                        ):
                            continue
                        snap_fd = _open_dir(parent_fd, snapshot_name)
                        if snap_fd is not None:
                            try:
                                _collect_own_temps(
                                    temps_removed,
                                    temps_would_remove,
                                    snap_fd,
                                    f"{rel_dir}/{snapshot_name}",
                                    now=now,
                                    apply=apply_snapshots,
                                )
                            finally:
                                os.close(snap_fd)
                        measured = _measure_candidate(
                            parent_fd,
                            rel_dir,
                            snapshot_name,
                            root=batch_state,
                            min_age_days=min_age_days,
                            now=now,
                            apply=apply_snapshots,
                            on_before_lock=on_before_lock,
                            on_after_digest=on_after_digest,
                            crash_after=crash_after,
                        )
                        if measured is None:
                            continue
                        row, reclaimed = measured
                        selected.append(row)
                        reclaimable_by_top["tasks"] = reclaimable_by_top.get("tasks", 0) + reclaimed
            finally:
                if archive_fd is not None:
                    os.close(archive_fd)
        finally:
            os.close(tasks_fd)

    junit_summary, junit_candidates, junit_reclaimable = _sweep_junit_tree(
        root_fd,
        junit_min_age_days=junit_min_age_days,
        now=now,
        apply=apply,
    )
    selected.extend(junit_candidates)
    if junit_reclaimable:
        reclaimable_by_top["telemetry"] = reclaimable_by_top.get("telemetry", 0) + junit_reclaimable

    subtrees: list[dict[str, Any]] = []
    for name in _names(root_fd):
        info = _lstat_at(root_fd, name)
        if info is None or stat.S_ISLNK(info.st_mode):
            continue
        if stat.S_ISREG(info.st_mode):
            nbytes: int | None = info.st_size
        elif stat.S_ISDIR(info.st_mode):
            child = _open_dir(root_fd, name)
            if child is None:
                continue
            try:
                nbytes = _tree_bytes_at(child) if measure_sizes else None
            finally:
                os.close(child)
        else:
            continue
        subtrees.append(
            {
                "name": name,
                "bytes": nbytes,
                "reclaimable_bytes": reclaimable_by_top.get(name, 0),
            }
        )
    return {
        "mode": "apply" if apply else "dry-run",
        "batch_state": str(batch_state),
        "min_age_days": min_age_days,
        "junit_min_age_days": junit_min_age_days,
        "allowlist": [
            "tasks/*.snapshots",
            "tasks/archive/*.snapshots",
            "telemetry/junit/*/*/*",
        ],
        "subtrees": subtrees,
        "one_off_artifacts": _one_off_files_at(root_fd, now=now),
        "one_off_min_bytes": DEFAULT_ONE_OFF_MIN_BYTES,
        "totals": {
            "bytes": sum(row["bytes"] for row in subtrees) if measure_sizes else None,
            "reclaimable_bytes": sum(row["reclaimable_bytes"] for row in subtrees),
        },
        "selected": selected,
        "junit": junit_summary,
        "temps_removed": temps_removed,
        "temps_would_remove": temps_would_remove,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Report batch_state size and replace explicitly clean terminal snapshot sidecars with a digest. "
            "Prune expired telemetry/junit attempts.\n"
            "Use it from the scheduled hygiene run; do not use it to delete any other batch_state subtree."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python {_mp('maintenance/batch_state_retention.py')}\n"
            f"  .venv/bin/python {_mp('maintenance/batch_state_retention.py')} \\\n"
            "      --min-age-days 0 --junit-min-age-days 15 --apply\n"
            "\n"
            "Outputs:\n"
            "  JSON on stdout: per-subtree bytes, reclaimable bytes, selected candidates, and junit details.\n"
            "  one_off_artifacts lists regular files >=100 MiB with relative path, bytes and age_days;\n"
            "  these owner-disposition candidates are report-only and never deleted by that report.\n"
            "  With --apply, eligible tasks/*.snapshots and tasks/archive/*.snapshots dirs lose\n"
            "  read_only_checkout_{pre,post}.json and gain digest.json. The task record's\n"
            '  read_only_snapshot_retention field becomes "digest".\n'
            "  Expired regular telemetry/junit/<repo>/<run_id>/<run_attempt> directories are removed\n"
            "  with --apply; newer attempts and directories holding non-regular entries are kept and reported.\n"
            "\n"
            "Exit codes:\n"
            "  0  report written (dry-run or apply)\n"
            "  2  invalid retention setting, path is not a directory named batch_state, or no state root\n"
            "\n"
            "Related:\n"
            "  Legacy read-only snapshot sidecars (#7203, #8783); staged CI JUnit retention (#1951)\n"
            f"  {_mp('orchestration/stale_task_records.py')} archive (moves sidecars, does not shrink them)\n"
        ),
    )
    parser.add_argument(
        "--batch-state",
        type=Path,
        help=(
            "Directory named batch_state to measure. Default: <state root>/batch_state, "
            "the primary named by LEARN_UKRAINIAN_PRIMARY_REPO_ROOT. "
            "The sweep refuses any other directory name."
        ),
    )
    parser.add_argument(
        "--min-age-days",
        type=float,
        default=DEFAULT_MIN_AGE_DAYS,
        help=(
            "Only digest snapshot dirs whose task record is at least this many days old "
            f"(finished_at, else file mtime). Default: {DEFAULT_MIN_AGE_DAYS:g}. "
            "A clean verdict is already on the task record, so the full JSON has no "
            "forensic value after a day; 7 reclaimed nothing because these dirs are "
            "younger than a week. Example: 0"
        ),
    )
    parser.add_argument(
        "--junit-min-age-days",
        type=float,
        default=DEFAULT_JUNIT_MIN_AGE_DAYS,
        help=(
            "Only remove regular telemetry/junit attempt dirs whose newest file and directory mtime "
            f"are at least this many days old. Default: {DEFAULT_JUNIT_MIN_AGE_DAYS:g} "
            "(exceeds the 14-day two-week process report window). Example: 15"
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Rewrite eligible sidecars and remove expired regular telemetry/junit attempts. Default is dry-run.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = plan_retention(
            args.batch_state or state_paths.batch_state_dir(state_root()),
            min_age_days=args.min_age_days,
            junit_min_age_days=args.junit_min_age_days,
            apply=args.apply,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
