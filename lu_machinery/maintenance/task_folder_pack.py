"""Pack cold files and deduplicate large duplicates inside settled task ``.artifacts`` folders.

Reuses the settlement, keep, hold and lock rules from
:mod:`lu_machinery.maintenance.task_log_retention`. Default mode is a read-only
report; ``--apply`` packs eligible files beside themselves as ``NAME.zst`` with a
per-folder ``PACKED.tsv`` manifest and hard-links byte-identical files over 1 MiB.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import io
import json
import logging
import math
import os
import platform
import re
import secrets
import signal
import stat
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from compression import zstd
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.common.task_scratch import fd_mount_id, mount_points
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.fleet import regenerable_output
from lu_machinery.hygiene.tmp_sweep import rename_noreplace
from lu_machinery.maintenance import task_log_retention as retention
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME, task_archive_lock

__all__ = [
    "DEFAULT_MAX_SECONDS",
    "DEFAULT_MIN_AGE_DAYS",
    "PACKED_MANIFEST_NAME",
    "PACKED_MANIFEST_USAGE",
    "PackResult",
    "in_backup_window",
    "lower_process_priority",
    "main",
    "open_artifact",
    "read_artifact_bytes",
    "read_packed_manifest",
    "scheduled_main",
    "sweep",
]

DEFAULT_MIN_AGE_DAYS = 2  # not-a-parameter: infra #2484 fixed 2-day ended/unchanged age floor
DEFAULT_MAX_SECONDS = 600  # not-a-parameter: infra #2484 fixed 10-minute self-stop run cap
MIN_PACK_BYTES = 32 * 1024  # not-a-parameter: infra #2484 fixed 32 KiB minimum packed file size
MIN_HARDLINK_BYTES = 1024 * 1024  # not-a-parameter: infra #2484 fixed 1 MiB hardlink threshold
MAX_PACKED_RATIO_PCT = 85  # not-a-parameter: infra #2484 fixed 85% maximum packed size ratio
_BACKUP_START_MINUTES_UTC = 23 * 60 + 15  # not-a-parameter: infra #2484 fixed 23:15 UTC backup window start
_BACKUP_END_MINUTES_UTC = 60  # not-a-parameter: infra #2484 fixed 01:00 UTC backup window end
_ZSTD_COMPRESS_LEVEL = 6  # not-a-parameter: balanced single-thread zstd level for artifact packing
_CHUNK_BYTES = 64 * 1024  # not-a-parameter: streaming I/O buffer size
_MAX_HARDLINKS = 1000  # not-a-parameter: conservative per-inode link safety cap below ext4/xfs limits
_LOCK_BATCH_SIZE = 64  # not-a-parameter: batch size matching task_log_retention lock bounds
_NICE_LOWEST = 19  # not-a-parameter: POSIX lowest CPU scheduling priority
_IOPRIO_WHO_PROCESS = 1  # not-a-parameter: Linux ioprio_set target constant
_IOPRIO_CLASS_IDLE = 3  # not-a-parameter: Linux idle disk I/O scheduling class
_IOPRIO_CLASS_SHIFT = 13  # not-a-parameter: Linux IOPRIO_PRIO_VALUE class bit shift
_SYS_IOPRIO_SET = {"x86_64": 251, "aarch64": 30}  # not-a-parameter: Linux syscall numbers for ioprio_set

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_PACK_TMP_PREFIX = ".task-pack."
_LINK_TMP_PREFIX = ".task-link."
_PACK_TMP_RE = re.compile(r"\.task-pack\.[1-9][0-9]*\.[0-9a-f]{16}\.tmp\Z")
_LINK_TMP_RE = re.compile(r"\.task-link\.[1-9][0-9]*\.[0-9a-f]{16}\.tmp\Z")
_HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")
_BARE_GIT_REQUIRED = frozenset({"HEAD", "objects", "refs", "config"})

PACKED_MANIFEST_NAME = "PACKED.tsv"
PACKED_MANIFEST_USAGE = "# Read a packed file with: zstd -d NAME.zst"
_PACKED_MANIFEST_HEADER = "name\tsize\tsha256"
_SKIP_CACHE_NAME = "task_folder_pack_skip.tsv"
_SKIP_CACHE_HEADER = "# task-folder-pack-skip.v1\nfolder\tpath\tdev\tino\tsize\tmtime_ns\tctime_ns\n"
_COORDINATOR_PREFIX = "turn-"
_PROTECTED_TOP_PREFIXES = ("context-handoff-", "adopted-by-")


def in_backup_window(when: datetime) -> bool:
    """True during the daily 23:15-01:00 UTC backup window."""
    if when.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    utc = when.astimezone(UTC)
    minutes = utc.hour * 60 + utc.minute
    return minutes >= _BACKUP_START_MINUTES_UTC or minutes < _BACKUP_END_MINUTES_UTC


def lower_process_priority() -> None:
    """Set lowest CPU priority (nice 19) and Linux idle disk I/O priority, best-effort."""
    with contextlib.suppress(AttributeError, OSError):
        os.setpriority(os.PRIO_PROCESS, 0, _NICE_LOWEST)
    sys_nr = _SYS_IOPRIO_SET.get(platform.machine())
    if sys_nr is None:
        return
    with contextlib.suppress(AttributeError, OSError):
        libc = ctypes.CDLL(None, use_errno=True)
        syscall = getattr(libc, "syscall", None)
        if syscall is not None:
            syscall(sys_nr, _IOPRIO_WHO_PROCESS, 0, _IOPRIO_CLASS_IDLE << _IOPRIO_CLASS_SHIFT)


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_ctime_ns,
        info.st_mtime_ns,
        info.st_size,
        stat.S_IFMT(info.st_mode),
        stat.S_IMODE(info.st_mode),
    )


def _acquire_exclusive_lease(fd: int) -> bool:
    """Prove no other open descriptor exists for ``fd``'s inode via Linux ``F_SETLEASE``."""
    if not hasattr(fcntl, "F_SETLEASE") or not hasattr(fcntl, "F_SETSIG"):
        return False
    if signal.getsignal(signal.SIGURG) not in (signal.SIG_DFL, signal.SIG_IGN):
        return False
    try:
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    except (BlockingIOError, OSError):
        return False
    return True


def _probe_not_open(fd: int) -> bool:
    """Prove no other open descriptor exists for ``fd``'s inode without holding a blocking lease."""
    if not _acquire_exclusive_lease(fd):
        return False
    _release_lease(fd)
    return True


def _release_lease(fd: int) -> None:
    with contextlib.suppress(OSError):
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)


def _validate_component(name: str) -> None:
    if not name or "/" in name or "\\" in name or "\x00" in name or name in {".", ".."}:
        raise ValueError("artifact filename must be a single path component")


def open_artifact(path: Path) -> BinaryIO:
    """Open raw ``path`` safely, falling back to ``<path>.zst`` only on ``FileNotFoundError``."""
    _validate_component(path.name)
    dir_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        try:
            fd = safe_open_below(dir_fd, path.name, os.O_RDONLY)
            source = "raw"
        except FileNotFoundError:
            if path.name.endswith(".zst"):
                raise
            fd = safe_open_below(dir_fd, f"{path.name}.zst", os.O_RDONLY)
            source = "zst"
    finally:
        os.close(dir_fd)
    try:
        raw_stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    if source == "raw":
        return raw_stream
    try:
        return zstd.ZstdFile(raw_stream, mode="rb")  # type: ignore[return-value]
    except BaseException:
        raw_stream.close()
        raise


def read_artifact_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read raw or ``.zst``-packed artifact bytes via :func:`open_artifact`."""
    if max_bytes is not None and (isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0):
        raise ValueError("max_bytes must be a non-negative integer or None")
    with open_artifact(path) as stream:
        if max_bytes is None:
            return stream.read()
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = max_bytes - total
            piece = stream.read(min(_CHUNK_BYTES, remaining + 1))
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise OSError("artifact exceeds configured byte limit")
            chunks.append(piece)
        return b"".join(chunks)


def _stop_reason(
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> str | None:
    if in_backup_window(now_fn()):
        return "backup_window"
    if monotonic_fn() >= deadline:
        return "time_limit"
    return None


def _is_coordinator_record(record: Mapping[str, Any]) -> bool:
    """Positive coordinator/lead predicate reusing ``task_log_retention``'s lead constants.

    Unlike ``task_log_retention._is_worker_record`` (which gates deletion and accepts only
    ``rules_seat == "worker"``), packing deletes nothing and allows ordinary non-lead jobs
    (``core``, ``reviewer``, ``research``, ``worker``, and legacy records without ``rules_seat``).
    """
    if record.get("mode") == "orchestrator":
        return True
    if isinstance(start_page := record.get("start_page"), str) and start_page.startswith("coordinator"):
        return True
    if "options" in record and record["options"] is not None and not isinstance(record["options"], dict):
        return True
    if any(k in record for k in retention._LEAD_PRESENCE_KEYS):
        return True
    if any(record.get(k) is not None for k in retention._LEAD_VALUE_KEYS):
        return True
    options = retention.model_stats_rows._options(record)
    if any(options.get(k) not in (None, "", "None") for k in retention._LEAD_OPTION_KEYS):
        return True
    return any(
        isinstance(role, str) and role.strip().casefold() in retention._LEAD_ROLES
        for role in (record.get("rules_seat"), record.get("research_role"), options.get("research_role"))
    )


def _is_coordinator_family(task_id: str, records: Mapping[tuple[str, str], tuple[dict[str, Any], str]]) -> bool:
    return task_id.startswith(_COORDINATOR_PREFIX) or any(_is_coordinator_record(rec) for rec, _ in records.values())


def _is_utf8_safe(text: str) -> bool:
    if any(ch in text for ch in ("\t", "\n", "\r", "\x00")):
        return False
    try:
        text.encode("utf-8", "strict")
    except UnicodeEncodeError:
        return False
    return True


def _record_protected_artifact_paths(
    records: Mapping[tuple[str, str], tuple[dict[str, Any], str]],
    artifacts_dir_name: str,
) -> set[str]:
    """Collect relative paths inside ``<task>.artifacts/`` referenced by compact_file_rows or inputs."""
    protected: set[str] = set()
    prefix = f"{artifacts_dir_name}/"

    def _walk(value: object) -> None:
        if isinstance(value, dict):
            path, sha, count = value.get("path"), value.get("sha256"), value.get("count")
            if (
                isinstance(path, str)
                and path.startswith(prefix)
                and isinstance(sha, str)
                and _HEX64_RE.fullmatch(sha) is not None
                and type(count) is int
                and count >= 0
            ):
                protected.add(path[len(prefix) :])
            elif isinstance(path, str) and prefix in path:
                _, _, tail = path.partition(prefix)
                if tail and ".." not in Path(tail).parts:
                    protected.add(tail)
            for child in value.values():
                _walk(child)
        elif isinstance(value, list):
            for child in value:
                _walk(child)

    for record, _ in records.values():
        _walk(record)
    return protected


def _skip_cache_key(folder_rel: str, file_rel: str) -> tuple[str, str]:
    return folder_rel, file_rel


def _load_skip_cache(batch_root: Path) -> dict[tuple[str, str], tuple[int, int, int, int, int]]:
    """Read known-incompressible file fingerprints from ``<batch_state>/task_folder_pack_skip.tsv``."""
    entries: dict[tuple[str, str], tuple[int, int, int, int, int]] = {}
    try:
        dir_fd = os.open(batch_root, _DIR_FLAGS)
    except OSError:
        return entries
    try:
        try:
            fd = safe_open_below(dir_fd, _SKIP_CACHE_NAME, os.O_RDONLY)
        except (FileNotFoundError, UnsafeEntryError, OSError):
            return entries
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line or line.startswith("#") or line.startswith("folder\t"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) != 7:
                    continue
                folder_rel, file_rel = parts[0], parts[1]
                try:
                    sig = (int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5]), int(parts[6]))
                except ValueError:
                    continue
                entries[_skip_cache_key(folder_rel, file_rel)] = sig
    finally:
        os.close(dir_fd)
    return entries


def _save_skip_cache(
    batch_root: Path,
    entries: Mapping[tuple[str, str], tuple[int, int, int, int, int]],
) -> None:
    """Atomically persist the skip cache in ``<batch_state>/task_folder_pack_skip.tsv``."""
    dir_fd = os.open(batch_root, _DIR_FLAGS)
    tmp_name = f".{_SKIP_CACHE_NAME}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        fd = safe_open_below(dir_fd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(_SKIP_CACHE_HEADER)
                for (folder_rel, file_rel), (dev, ino, size, mtime_ns, ctime_ns) in sorted(entries.items()):
                    if not _is_utf8_safe(folder_rel) or not _is_utf8_safe(file_rel):
                        continue
                    stream.write(f"{folder_rel}\t{file_rel}\t{dev}\t{ino}\t{size}\t{mtime_ns}\t{ctime_ns}\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, _SKIP_CACHE_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _read_packed_manifest(artifacts_fd: int) -> dict[str, tuple[int, str]]:
    """Parse existing ``PACKED.tsv`` entries mapping ``rel_name -> (orig_size, sha256)``."""
    records: dict[str, tuple[int, str]] = {}
    try:
        fd = safe_open_below(artifacts_fd, PACKED_MANIFEST_NAME, os.O_RDONLY)
    except (FileNotFoundError, UnsafeEntryError, OSError):
        return records
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            stripped = line.rstrip("\r\n")
            if not stripped or stripped.startswith("#") or stripped == _PACKED_MANIFEST_HEADER:
                continue
            parts = stripped.split("\t")
            if len(parts) != 3:
                continue
            name, size_s, sha = parts
            if _HEX64_RE.fullmatch(sha) is None:
                continue
            try:
                size = int(size_s)
            except ValueError:
                continue
            if size >= 0:
                records[name] = (size, sha)
    return records


def read_packed_manifest(folder: Path) -> dict[str, tuple[int, str]]:
    """Read ``PACKED.tsv`` from ``folder`` safely, returning ``{}`` if absent or unreadable."""
    try:
        dir_fd = os.open(folder, _DIR_FLAGS)
    except OSError:
        return {}
    try:
        return _read_packed_manifest(dir_fd)
    finally:
        os.close(dir_fd)


def _append_packed_manifest(artifacts_fd: int, rel_name: str, orig_size: int, sha256_hex: str) -> None:
    """Create or append one verified row to ``PACKED.tsv`` and fsync."""
    existed = True
    try:
        os.stat(PACKED_MANIFEST_NAME, dir_fd=artifacts_fd, follow_symlinks=False)
    except FileNotFoundError:
        existed = False
    fd = safe_open_below(artifacts_fd, PACKED_MANIFEST_NAME, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            info = os.fstat(fd)
            buf = io.BytesIO()
            if info.st_size == 0:
                buf.write(f"{PACKED_MANIFEST_USAGE}\n{_PACKED_MANIFEST_HEADER}\n".encode())
            elif os.pread(fd, 1, info.st_size - 1) != b"\n":
                buf.write(b"\n")
            buf.write(f"{rel_name}\t{orig_size}\t{sha256_hex}\n".encode())
            payload = buf.getvalue()
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
        if not existed:
            os.fsync(artifacts_fd)
    finally:
        os.close(fd)


def _place_zst(dir_fd: int, tmp_name: str, dst_name: str) -> None:
    """Atomically place ``tmp_name`` at ``dst_name`` without ever overwriting an existing file."""
    try:
        rename_noreplace(dir_fd, tmp_name, dir_fd, dst_name)
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.EINVAL):
            raise
        os.link(tmp_name, dst_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
        os.unlink(tmp_name, dir_fd=dir_fd)
    os.fsync(dir_fd)


def _verify_zst_fd(
    fd: int,
    *,
    expected_size: int,
    expected_sha256: str,
    deadline: float | None = None,
    now_fn: Callable[[], datetime] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> str:
    """Stream-decompress ``fd`` from offset 0 to EOF and verify exact byte count and SHA-256."""
    dup_fd = os.dup(fd)
    try:
        os.lseek(dup_fd, 0, os.SEEK_SET)
        backing = os.fdopen(dup_fd, "rb", buffering=0)
    except BaseException:
        os.close(dup_fd)
        raise
    hasher = hashlib.sha256()
    total = 0
    try:
        with backing, zstd.ZstdFile(backing, mode="rb") as reader:
            while True:
                if (
                    deadline is not None
                    and now_fn is not None
                    and monotonic_fn is not None
                    and (stop := _stop_reason(deadline, now_fn, monotonic_fn))
                ):
                    return stop
                chunk = reader.read(_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                hasher.update(chunk)
    except (OSError, zstd.ZstdError):
        return "verify_failed"
    return "ok" if (total == expected_size and hasher.hexdigest() == expected_sha256) else "verify_failed"


def _estimate_zst_size(
    src_fd: int,
    expected_size: int,
    *,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> tuple[str, int]:
    """Compute exact zstd-compressed byte count in memory with O(1) RAM (for report mode)."""
    os.lseek(src_fd, 0, os.SEEK_SET)
    compressor = zstd.ZstdCompressor(level=_ZSTD_COMPRESS_LEVEL)
    raw_total = 0
    packed_total = 0
    while True:
        if stop := _stop_reason(deadline, now_fn, monotonic_fn):
            return stop, 0
        chunk = os.read(src_fd, _CHUNK_BYTES)
        if not chunk:
            break
        raw_total += len(chunk)
        if raw_total > expected_size:
            return "changed", 0
        packed_total += len(compressor.compress(chunk))
    if raw_total != expected_size:
        return "changed", 0
    packed_total += len(compressor.flush())
    return "ok", packed_total


def _write_and_verify_temp(
    dir_fd: int,
    src_fd: int,
    src_info: os.stat_result,
    tmp_name: str,
    *,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> tuple[str, int, str]:
    """Pack ``src_fd`` into ``tmp_name``, check ratio, verify round-trip SHA-256, preserve mode/mtime, fsync."""
    tmp_fd = os.open(
        tmp_name,
        os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        os.lseek(src_fd, 0, os.SEEK_SET)
        hasher = hashlib.sha256()
        raw_bytes = 0
        write_dup = os.dup(tmp_fd)
        try:
            raw_out = os.fdopen(write_dup, "wb", buffering=0)
        except BaseException:
            os.close(write_dup)
            raise
        with raw_out, zstd.ZstdFile(raw_out, mode="wb", level=_ZSTD_COMPRESS_LEVEL) as writer:
            while True:
                if stop := _stop_reason(deadline, now_fn, monotonic_fn):
                    return stop, 0, ""
                chunk = os.read(src_fd, _CHUNK_BYTES)
                if not chunk:
                    break
                raw_bytes += len(chunk)
                if raw_bytes > src_info.st_size:
                    return "changed", 0, ""
                hasher.update(chunk)
                writer.write(chunk)
        if raw_bytes != src_info.st_size:
            return "changed", 0, ""
        os.fsync(tmp_fd)
        tmp_info = os.fstat(tmp_fd)
        packed_bytes = tmp_info.st_size
        orig_alloc = src_info.st_blocks * 512
        packed_alloc = tmp_info.st_blocks * 512
        if packed_bytes * 100 > raw_bytes * MAX_PACKED_RATIO_PCT or (orig_alloc > 0 and packed_alloc > orig_alloc):
            return "incompressible", packed_bytes, ""
        digest = hasher.hexdigest()
        vstatus = _verify_zst_fd(
            tmp_fd,
            expected_size=raw_bytes,
            expected_sha256=digest,
            deadline=deadline,
            now_fn=now_fn,
            monotonic_fn=monotonic_fn,
        )
        if vstatus != "ok":
            return vstatus, 0, ""
        os.fchmod(tmp_fd, stat.S_IMODE(src_info.st_mode))
        os.utime(tmp_fd, ns=(src_info.st_atime_ns, src_info.st_mtime_ns))
        os.fsync(tmp_fd)
        return "ok", packed_bytes, digest
    finally:
        os.close(tmp_fd)


def _unlink_original(dir_fd: int, name: str) -> None:
    os.unlink(name, dir_fd=dir_fd)
    os.fsync(dir_fd)


def _hash_fd(
    fd: int,
    expected_size: int,
    *,
    deadline: float | None = None,
    now_fn: Callable[[], datetime] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> tuple[str, int, str]:
    os.lseek(fd, 0, os.SEEK_SET)
    hasher = hashlib.sha256()
    total = 0
    while True:
        if (
            deadline is not None
            and now_fn is not None
            and monotonic_fn is not None
            and (stop := _stop_reason(deadline, now_fn, monotonic_fn))
        ):
            return stop, 0, ""
        chunk = os.read(fd, _CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > expected_size:
            return "changed", 0, ""
        hasher.update(chunk)
    if total != expected_size:
        return "changed", 0, ""
    return "ok", total, hasher.hexdigest()


def _recover_recorded_pack(
    dir_fd: int,
    name: str,
    dst_name: str,
    src_fd: int,
    src_info: os.stat_result,
    before_id: tuple[int, int, int, int, int, int, int],
    recorded: tuple[int, str],
    verify_records: Callable[[], bool],
    *,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> tuple[str, int, int]:
    """Finish unlinking ``name`` only when ``PACKED.tsv`` and ``dst_name`` prove an interrupted post-manifest pack."""
    rec_size, rec_sha = recorded
    if src_info.st_size != rec_size:
        return "zst_exists", 0, 0
    hstatus, hbytes, hsha = _hash_fd(
        src_fd, rec_size, deadline=deadline, now_fn=now_fn, monotonic_fn=monotonic_fn,
    )
    if hstatus in ("time_limit", "backup_window"):
        return hstatus, 0, 0
    if hstatus != "ok" or (hbytes, hsha) != (rec_size, rec_sha):
        return "zst_exists", 0, 0
    try:
        zst_fd = safe_open_below(dir_fd, dst_name, os.O_RDONLY)
    except (FileNotFoundError, UnsafeEntryError, OSError):
        return "zst_exists", 0, 0
    try:
        zst_size = os.fstat(zst_fd).st_size
        vstatus = _verify_zst_fd(
            zst_fd,
            expected_size=rec_size,
            expected_sha256=rec_sha,
            deadline=deadline,
            now_fn=now_fn,
            monotonic_fn=monotonic_fn,
        )
        if vstatus in ("time_limit", "backup_window"):
            return vstatus, 0, 0
        if vstatus != "ok":
            return "zst_exists", 0, 0
    finally:
        os.close(zst_fd)
    if not verify_records():
        return "changed", 0, 0
    if not _acquire_exclusive_lease(src_fd):
        return "open_file", 0, 0
    try:
        if (
            _file_identity(os.fstat(src_fd)) != before_id
            or _file_identity(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != before_id
        ):
            return "changed", 0, 0
        _unlink_original(dir_fd, name)
    finally:
        _release_lease(src_fd)
    return "packed", rec_size, zst_size


def _pack_one_file(
    artifacts_fd: int,
    dir_fd: int,
    name: str,
    rel_name: str,
    *,
    apply: bool,
    cutoff: float,
    packed_manifest: dict[str, tuple[int, str]],
    verify_records: Callable[[], bool],
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> tuple[str, int, int, os.stat_result | None]:
    """Evaluate or pack one regular file. Returns ``(outcome, orig_bytes, packed_bytes, stat_info)``."""
    dst_name = f"{name}.zst"
    uid = os.geteuid()
    try:
        src_fd = safe_open_below(dir_fd, name, os.O_RDONLY)
    except (FileNotFoundError, UnsafeEntryError, OSError):
        return "skipped_unsafe", 0, 0, None
    tmp_name: str | None = None
    try:
        src_info = os.fstat(src_fd)
        if not stat.S_ISREG(src_info.st_mode):
            return "non_regular", 0, 0, src_info
        if src_info.st_uid != uid:
            return "foreign_owner", 0, 0, src_info
        if src_info.st_nlink != 1:
            return "multi_linked", 0, 0, src_info
        if (src_info.st_mode & 0o111) != 0:
            return "executable", 0, 0, src_info
        if (src_info.st_mode & 0o7000) != 0:
            return "special_mode", 0, 0, src_info
        if src_info.st_size < MIN_PACK_BYTES:
            return "too_small", 0, 0, src_info
        if src_info.st_mtime > cutoff:
            return "too_recent", 0, 0, src_info
        before_id = _file_identity(src_info)

        if not _probe_not_open(src_fd):
            return "open_file", 0, 0, src_info

        dst_exists = True
        try:
            os.stat(dst_name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            dst_exists = False
        if dst_exists:
            if apply and rel_name in packed_manifest:
                outcome, before_b, after_b = _recover_recorded_pack(
                    dir_fd,
                    name,
                    dst_name,
                    src_fd,
                    src_info,
                    before_id,
                    packed_manifest[rel_name],
                    verify_records,
                    deadline=deadline,
                    now_fn=now_fn,
                    monotonic_fn=monotonic_fn,
                )
                return outcome, before_b, after_b, src_info
            return "zst_exists", 0, 0, src_info

        if not apply:
            status, est_bytes = _estimate_zst_size(
                src_fd, src_info.st_size, deadline=deadline, now_fn=now_fn, monotonic_fn=monotonic_fn,
            )
            if status != "ok":
                return status, 0, 0, src_info
            if _file_identity(os.fstat(src_fd)) != before_id or not _probe_not_open(src_fd):
                return "changed", 0, 0, src_info
            if est_bytes * 100 > src_info.st_size * MAX_PACKED_RATIO_PCT:
                return "incompressible", src_info.st_size, est_bytes, src_info
            return "would_pack", src_info.st_size, est_bytes, src_info

        tmp_name = f"{_PACK_TMP_PREFIX}{os.getpid()}.{secrets.token_hex(8)}.tmp"
        status, packed_bytes, digest = _write_and_verify_temp(
            dir_fd,
            src_fd,
            src_info,
            tmp_name,
            deadline=deadline,
            now_fn=now_fn,
            monotonic_fn=monotonic_fn,
        )
        if status != "ok":
            return status, src_info.st_size, packed_bytes, src_info
        if stop := _stop_reason(deadline, now_fn, monotonic_fn):
            return stop, 0, 0, src_info

        # Final pre-commit checks: records, source identity, and zero concurrent openers.
        if not verify_records():
            return "changed", 0, 0, src_info
        if (
            _file_identity(os.fstat(src_fd)) != before_id
            or _file_identity(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != before_id
        ):
            return "changed", 0, 0, src_info
        if not _probe_not_open(src_fd):
            return "open_file", 0, 0, src_info

        try:
            _place_zst(dir_fd, tmp_name, dst_name)
        except FileExistsError:
            return "zst_exists", 0, 0, src_info
        tmp_name = None  # Moved into place; never unlink dst_name on cleanup.

        _append_packed_manifest(artifacts_fd, rel_name, src_info.st_size, digest)
        packed_manifest[rel_name] = (src_info.st_size, digest)

        # Final identity + non-open check right before removing the original.
        if not _probe_not_open(src_fd):
            return "open_file", 0, 0, src_info
        if (
            _file_identity(os.fstat(src_fd)) != before_id
            or _file_identity(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != before_id
        ):
            return "changed", 0, 0, src_info
        _unlink_original(dir_fd, name)
        return "packed", src_info.st_size, packed_bytes, src_info
    finally:
        if tmp_name is not None:
            with contextlib.suppress(FileNotFoundError, OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        _release_lease(src_fd)
        os.close(src_fd)


@dataclass
class _HardlinkCandidate:
    task_id: str
    parent: str  # "" or "archive"
    folder_name: str
    rel_parts: tuple[str, ...]  # relative path inside folder (including filename)
    info: os.stat_result
    records: dict[tuple[str, str], tuple[dict[str, Any], str]]
    sha256: str = ""
    first_id: tuple[int, int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0, 0)


@contextlib.contextmanager
def _open_candidate_parent(
    fds: Mapping[str, int],
    cand: _HardlinkCandidate,
    *,
    root_dev: int,
    root_mount: int,
):
    """Descriptor-safe walk to ``cand``'s parent directory without following symlinks or crossing mounts."""
    uid = os.geteuid()
    stack = ExitStack()
    try:
        cur_fd = fds[cand.parent]
        for component in (cand.folder_name, *cand.rel_parts[:-1]):
            child = os.open(component, _DIR_FLAGS, dir_fd=cur_fd)
            stack.callback(os.close, child)
            st = os.fstat(child)
            if st.st_uid != uid or st.st_dev != root_dev or fd_mount_id(child) != root_mount:
                raise OSError("unsafe directory component")
            cur_fd = child
        yield cur_fd
    finally:
        stack.close()


def _first_hash_candidate(
    fds: Mapping[str, int],
    cand: _HardlinkCandidate,
    *,
    root_dev: int,
    root_mount: int,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> str:
    """First read for hardlink grouping: safely open, record identity, hash bytes."""
    uid = os.geteuid()
    try:
        with _open_candidate_parent(fds, cand, root_dev=root_dev, root_mount=root_mount) as dir_fd:
            fd = safe_open_below(dir_fd, cand.rel_parts[-1], os.O_RDONLY)
            try:
                before = os.fstat(fd)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_uid != uid
                    or before.st_size != cand.info.st_size
                    or before.st_dev != root_dev
                    or (before.st_mode & 0o7111) != 0
                ):
                    return "skip"
                before_id = _file_identity(before)
                hstatus, _hbytes, hsha = _hash_fd(
                    fd, before.st_size, deadline=deadline, now_fn=now_fn, monotonic_fn=monotonic_fn,
                )
                if hstatus in ("time_limit", "backup_window"):
                    return hstatus
                if hstatus != "ok" or _file_identity(os.fstat(fd)) != before_id:
                    return "skip"
                cand.sha256 = hsha
                cand.first_id = before_id
                cand.info = before
                return "ok"
            finally:
                os.close(fd)
    except (OSError, UnsafeEntryError):
        return "skip"


def _compare_and_hardlink_pair(
    fds: dict[str, int],
    keep: _HardlinkCandidate,
    src: _HardlinkCandidate,
    *,
    apply: bool,
    root_dev: int,
    root_mount: int,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> str:
    """Second read + byte-for-byte comparison of ``keep`` and ``src``, then atomic hardlink replace."""
    uid = os.geteuid()
    with ExitStack() as stack:
        for task_id in sorted({keep.task_id, src.task_id}):
            if retention._lock_task(fds[""], task_id, apply=apply, stack=stack) is not None:
                return "lock_busy"
        try:
            if not retention._unchanged(fds, keep.records) or not retention._unchanged(fds, src.records):
                return "changed"
            keep_dir = stack.enter_context(_open_candidate_parent(fds, keep, root_dev=root_dev, root_mount=root_mount))
            src_dir = stack.enter_context(_open_candidate_parent(fds, src, root_dev=root_dev, root_mount=root_mount))
            keep_name, src_name = keep.rel_parts[-1], src.rel_parts[-1]
            keep_fd = safe_open_below(keep_dir, keep_name, os.O_RDONLY)
            stack.callback(os.close, keep_fd)
            src_fd = safe_open_below(src_dir, src_name, os.O_RDONLY)
            stack.callback(os.close, src_fd)

            keep_st, src_st = os.fstat(keep_fd), os.fstat(src_fd)
            if keep_st.st_ino == src_st.st_ino and keep_st.st_dev == src_st.st_dev:
                return "already_linked"
            if (
                keep_st.st_uid != uid
                or src_st.st_uid != uid
                or src_st.st_nlink != 1
                or keep_st.st_nlink >= _MAX_HARDLINKS
                or keep_st.st_dev != src_st.st_dev
                or (keep_st.st_mode, keep_st.st_uid, keep_st.st_gid) != (src_st.st_mode, src_st.st_uid, src_st.st_gid)
                or keep_st.st_size != src_st.st_size
            ):
                return "ineligible"
            if _file_identity(keep_st) != keep.first_id or _file_identity(src_st) != src.first_id:
                return "changed"

            if not _probe_not_open(src_fd) or not _probe_not_open(keep_fd):
                return "open_file"

            # Second read: simultaneous byte-for-byte comparison + SHA-256 verification against first read.
            os.lseek(keep_fd, 0, os.SEEK_SET)
            os.lseek(src_fd, 0, os.SEEK_SET)
            hasher = hashlib.sha256()
            total = 0
            while True:
                if stop := _stop_reason(deadline, now_fn, monotonic_fn):
                    return stop
                left = os.read(keep_fd, _CHUNK_BYTES)
                right = os.read(src_fd, _CHUNK_BYTES)
                if left != right:
                    return "changed"
                if not left:
                    break
                total += len(left)
                if total > keep_st.st_size:
                    return "changed"
                hasher.update(left)
            if total != keep_st.st_size or hasher.hexdigest() != keep.sha256:
                return "changed"
            if stop := _stop_reason(deadline, now_fn, monotonic_fn):
                return stop

            if (
                _file_identity(os.fstat(keep_fd)) != keep.first_id
                or _file_identity(os.fstat(src_fd)) != src.first_id
                or _file_identity(os.stat(keep_name, dir_fd=keep_dir, follow_symlinks=False)) != keep.first_id
                or _file_identity(os.stat(src_name, dir_fd=src_dir, follow_symlinks=False)) != src.first_id
            ):
                return "changed"
            if not _probe_not_open(src_fd) or not _probe_not_open(keep_fd):
                return "open_file"
            if not retention._unchanged(fds, keep.records) or not retention._unchanged(fds, src.records):
                return "changed"
            if not apply:
                return "would_hardlink"

            tmp_name = f"{_LINK_TMP_PREFIX}{os.getpid()}.{secrets.token_hex(8)}.tmp"
            try:
                os.link(keep_name, tmp_name, src_dir_fd=keep_dir, dst_dir_fd=src_dir)
                linked_st = os.stat(tmp_name, dir_fd=src_dir, follow_symlinks=False)
                if (linked_st.st_dev, linked_st.st_ino) != (keep_st.st_dev, keep_st.st_ino):
                    return "changed"
                os.replace(tmp_name, src_name, src_dir_fd=src_dir, dst_dir_fd=src_dir)
                os.fsync(src_dir)
                tmp_name = ""
            finally:
                if tmp_name:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.unlink(tmp_name, dir_fd=src_dir)
            # Update keep.first_id so subsequent links to keep see its new ctime/nlink accurately.
            keep_after = os.fstat(keep_fd)
            keep.info = keep_after
            keep.first_id = _file_identity(keep_after)
            return "hardlinked"
        except (OSError, UnsafeEntryError):
            return "error"


@dataclass
class PackResult:
    mode: str = "report"
    folders_scanned: int = 0
    folders_eligible: int = 0
    folders_held: int = 0
    held_by_reason: Counter[str] = field(default_factory=Counter)
    files_scanned: int = 0
    would_pack_files: int = 0
    would_pack_before_bytes: int = 0
    would_pack_after_bytes: int = 0
    packed_files: int = 0
    packed_before_bytes: int = 0
    packed_after_bytes: int = 0
    incompressible_files: int = 0
    cached_incompressible_files: int = 0
    skipped_by_reason: Counter[str] = field(default_factory=Counter)
    would_hardlink_files: int = 0
    would_hardlink_bytes: int = 0
    hardlinked_files: int = 0
    hardlinked_bytes: int = 0
    cleaned_tmp: int = 0
    stopped_reason: str = "complete"
    withheld: str = "none"
    withheld_error: str = "none"
    errors: int = 0
    duration_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": (
                "withheld"
                if self.withheld != "none"
                else "partial"
                if self.errors
                else self.stopped_reason
            ),
            "stopped_reason": self.stopped_reason,
            "folders_scanned": self.folders_scanned,
            "folders_eligible": self.folders_eligible,
            "folders_held": self.folders_held,
            "held_by_reason": dict(sorted(self.held_by_reason.items())),
            "files_scanned": self.files_scanned,
            "would_pack_files": self.would_pack_files,
            "would_pack_before_bytes": self.would_pack_before_bytes,
            "would_pack_after_bytes": self.would_pack_after_bytes,
            "packed_files": self.packed_files,
            "packed_before_bytes": self.packed_before_bytes,
            "packed_after_bytes": self.packed_after_bytes,
            "incompressible_files": self.incompressible_files,
            "cached_incompressible_files": self.cached_incompressible_files,
            "skipped_by_reason": dict(sorted(self.skipped_by_reason.items())),
            "would_hardlink_files": self.would_hardlink_files,
            "would_hardlink_bytes": self.would_hardlink_bytes,
            "hardlinked_files": self.hardlinked_files,
            "hardlinked_bytes": self.hardlinked_bytes,
            "cleaned_tmp": self.cleaned_tmp,
            "withheld_source": self.withheld,
            "withheld_error": self.withheld_error,
            "errors": self.errors,
            "duration_s": round(self.duration_s, 3),
        }


def _discover_artifact_folders(
    fds: Mapping[str, int],
    *,
    root_dev: int,
    mounts: frozenset[str],
    task_root: Path,
) -> list[tuple[str, str, str, os.stat_result]]:
    """Return sorted ``(parent, folder_name, task_id, lstat)`` for ``*.artifacts`` directories."""
    found: list[tuple[str, str, str, os.stat_result]] = []
    uid = os.geteuid()
    for parent, fd in fds.items():
        for name in sorted(os.listdir(fd)):
            if not name.endswith(".artifacts"):
                continue
            task_id = name[: -len(".artifacts")]
            if not retention._task_id(task_id):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_dev != root_dev:
                continue
            full = task_root / parent / name if parent else task_root / name
            if str(full) in mounts:
                continue
            found.append((parent, name, task_id, info))
    return found


def _family_entries_for_task(
    task_id: str,
    folder_parent: str,
    folder_name: str,
    folder_info: os.stat_result,
    parents: list[tuple[str, int, list[str]]],
) -> list[retention.Entry]:
    """Build minimal Entry list (records + .artifacts folder) to feed ``task_log_retention._history`` and ``_family_hold``."""
    entries = [retention.Entry(folder_parent, folder_name, ".artifacts", task_id, folder_info, 0)]
    for parent, fd, names in parents:
        for name in retention._record_names(names, task_id):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                record, _ = retention._read_record(fd, name)
            except (OSError, ValueError):
                continue
            if record is not None and record.get("task_id") == task_id:
                entries.append(retention.Entry(parent, name, retention._RECORD, task_id, info, 0))
    return entries


def _is_bare_git_dir(dir_fd: int, names: list[str]) -> bool:
    if not _BARE_GIT_REQUIRED.issubset(names):
        return False
    try:
        fd = safe_open_below(dir_fd, "config", os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            head = stream.read(4096)
        return re.search(rb"(?mi)^\s*bare\s*=\s*true\b", head) is not None
    except (OSError, UnsafeEntryError):
        return False


def _is_reader_protected(rel_parts: tuple[str, ...], protected_paths: set[str]) -> bool:
    rel_posix = "/".join(rel_parts)
    return rel_posix in protected_paths or (len(rel_parts) == 1 and rel_parts[0].startswith(_PROTECTED_TOP_PREFIXES))


def _cleanup_stale_tmp(dir_fd: int, name: str) -> bool:
    """Unlink an abandoned ``.task-pack.*`` or ``.task-link.*`` temp file we own if nobody holds it open."""
    try:
        fd = safe_open_below(dir_fd, name, os.O_RDONLY)
    except (FileNotFoundError, UnsafeEntryError, OSError):
        return False
    try:
        if not _acquire_exclusive_lease(fd):
            return False
        os.unlink(name, dir_fd=dir_fd)
        os.fsync(dir_fd)
        return True
    except OSError:
        return False
    finally:
        _release_lease(fd)
        os.close(fd)


def _walk_and_pack_folder(
    task_root: Path,
    fds: dict[str, int],
    *,
    task_id: str,
    parent: str,
    folder_name: str,
    records: dict[tuple[str, str], tuple[dict[str, Any], str]],
    apply: bool,
    cutoff: float,
    root_dev: int,
    root_mount: int,
    mounts: frozenset[str],
    published_roots: regenerable_output.PublishedArtifactRoots,
    skip_cache: dict[tuple[str, str], tuple[int, int, int, int, int]],
    skip_dirty: list[bool],
    hardlink_candidates: list[_HardlinkCandidate],
    result: PackResult,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> None:
    uid = os.geteuid()
    folder_rel = f"{parent}/{folder_name}" if parent else folder_name
    protected_paths = _record_protected_artifact_paths(records, folder_name)

    def _verify_records() -> bool:
        try:
            return retention._unchanged(fds, records)
        except (OSError, ValueError):
            return False

    with ExitStack() as locks:
        if retention._lock_task(fds[""], task_id, apply=apply, stack=locks) is not None:
            result.folders_held += 1
            result.held_by_reason["task_lock_busy"] += 1
            return
        if not _verify_records():
            result.folders_held += 1
            result.held_by_reason["task_record_changed"] += 1
            return
        try:
            artifacts_fd = os.open(folder_name, _DIR_FLAGS, dir_fd=fds[parent])
        except OSError:
            result.folders_held += 1
            result.held_by_reason["folder_unreadable"] += 1
            return
        locks.callback(os.close, artifacts_fd)
        art_st = os.fstat(artifacts_fd)
        if art_st.st_uid != uid or art_st.st_dev != root_dev or fd_mount_id(artifacts_fd) != root_mount:
            result.folders_held += 1
            result.held_by_reason["unsafe_folder"] += 1
            return

        # Leave published-duplicate folders intact so task_log_retention can reclaim them at its 7-day floor.
        if (published_roots.repos or published_roots.audio_roots) and os.listdir(artifacts_fd):
            proof = regenerable_output.prove_reclaimable_artifacts(
                fds[parent],
                folder_name,
                task_root / folder_rel,
                roots=published_roots,
                expected_dev=root_dev,
                expected_mount=root_mount,
            )
            if proof.reclaimable:
                result.folders_held += 1
                result.held_by_reason["reclaimable_published"] += 1
                return

        result.folders_eligible += 1
        packed_manifest = _read_packed_manifest(artifacts_fd)

        def _walk_dir(cur_fd: int, rel_prefix: tuple[str, ...]) -> None:
            if result.stopped_reason != "complete":
                return
            try:
                names = sorted(os.listdir(cur_fd))
            except OSError:
                result.errors += 1
                return
            if _is_bare_git_dir(cur_fd, names):
                result.skipped_by_reason["git_tree"] += 1
                return
            for name in names:
                if stop := _stop_reason(deadline, now_fn, monotonic_fn):
                    result.stopped_reason = stop
                    return
                try:
                    info = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                except OSError:
                    continue
                if info.st_dev != root_dev or info.st_uid != uid:
                    result.skipped_by_reason["unsafe_entry"] += 1
                    continue
                rel_parts = (*rel_prefix, name)
                full_path = task_root / folder_rel / Path(*rel_parts)
                if str(full_path) in mounts:
                    result.skipped_by_reason["mount_point"] += 1
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if name == ".git":
                        result.skipped_by_reason["git_tree"] += 1
                        continue
                    if not _is_utf8_safe(name):
                        result.skipped_by_reason["unsafe_name"] += 1
                        continue
                    try:
                        child_fd = os.open(name, _DIR_FLAGS, dir_fd=cur_fd)
                    except OSError:
                        result.skipped_by_reason["dir_unreadable"] += 1
                        continue
                    try:
                        cst = os.fstat(child_fd)
                        if cst.st_uid != uid or cst.st_dev != root_dev or fd_mount_id(child_fd) != root_mount:
                            result.skipped_by_reason["unsafe_entry"] += 1
                            continue
                        _walk_dir(child_fd, rel_parts)
                    finally:
                        os.close(child_fd)
                    if result.stopped_reason != "complete":
                        return
                    continue
                if not stat.S_ISREG(info.st_mode):
                    result.skipped_by_reason["non_regular"] += 1
                    continue
                if _PACK_TMP_RE.fullmatch(name) or _LINK_TMP_RE.fullmatch(name):
                    if apply and _cleanup_stale_tmp(cur_fd, name):
                        result.cleaned_tmp += 1
                    continue
                if rel_parts == (PACKED_MANIFEST_NAME,):
                    continue
                rel_posix = "/".join(rel_parts)
                if not _is_utf8_safe(rel_posix):
                    result.skipped_by_reason["unsafe_name"] += 1
                    continue
                if _is_reader_protected(rel_parts, protected_paths):
                    result.skipped_by_reason["reader_protected"] += 1
                    continue

                result.files_scanned += 1
                is_zst = name.endswith(".zst")
                would_pack = False
                packed_now = False
                if not is_zst:
                    cache_key = _skip_cache_key(folder_rel, rel_posix)
                    file_sig = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    if skip_cache.get(cache_key) == file_sig:
                        result.cached_incompressible_files += 1
                        result.skipped_by_reason["cached_incompressible"] += 1
                    else:
                        outcome, before_b, after_b, used_info = _pack_one_file(
                            artifacts_fd,
                            cur_fd,
                            name,
                            rel_posix,
                            apply=apply,
                            cutoff=cutoff,
                            packed_manifest=packed_manifest,
                            verify_records=_verify_records,
                            deadline=deadline,
                            now_fn=now_fn,
                            monotonic_fn=monotonic_fn,
                        )
                        if outcome in ("time_limit", "backup_window"):
                            result.stopped_reason = outcome
                            return
                        if outcome == "packed":
                            result.packed_files += 1
                            result.packed_before_bytes += before_b
                            result.packed_after_bytes += after_b
                            packed_now = True
                            # Check whether the newly created .zst file itself is > 1 MiB for hardlink dedup.
                            try:
                                zst_info = os.stat(f"{name}.zst", dir_fd=cur_fd, follow_symlinks=False)
                                if (
                                    stat.S_ISREG(zst_info.st_mode)
                                    and zst_info.st_size > MIN_HARDLINK_BYTES
                                    and zst_info.st_uid == uid
                                    and (zst_info.st_mode & 0o7111) == 0
                                    and zst_info.st_mtime <= cutoff
                                ):
                                    hardlink_candidates.append(
                                        _HardlinkCandidate(
                                            task_id, parent, folder_name, (*rel_prefix, f"{name}.zst"), zst_info, records,
                                        )
                                    )
                            except OSError:
                                pass
                        elif outcome == "would_pack":
                            result.would_pack_files += 1
                            result.would_pack_before_bytes += before_b
                            result.would_pack_after_bytes += after_b
                            would_pack = True
                        elif outcome == "incompressible":
                            result.incompressible_files += 1
                            result.skipped_by_reason["incompressible"] += 1
                            if apply and used_info is not None:
                                skip_cache[cache_key] = (
                                    used_info.st_dev,
                                    used_info.st_ino,
                                    used_info.st_size,
                                    used_info.st_mtime_ns,
                                    used_info.st_ctime_ns,
                                )
                                skip_dirty[0] = True
                        elif outcome == "verify_failed":
                            result.errors += 1
                            result.skipped_by_reason["verify_failed"] += 1
                        else:
                            result.skipped_by_reason[outcome] += 1

                # Collect > 1 MiB remaining regular files (raw incompressible or existing .zst) for hardlink dedup.
                if (
                    not packed_now
                    and not would_pack
                    and info.st_size > MIN_HARDLINK_BYTES
                    and (info.st_mode & 0o7111) == 0
                    and info.st_mtime <= cutoff
                ):
                    hardlink_candidates.append(
                        _HardlinkCandidate(task_id, parent, folder_name, rel_parts, info, records)
                    )

        _walk_dir(artifacts_fd, ())


def _deduplicate_hardlinks(
    fds: dict[str, int],
    candidates: list[_HardlinkCandidate],
    *,
    apply: bool,
    root_dev: int,
    root_mount: int,
    result: PackResult,
    deadline: float,
    now_fn: Callable[[], datetime],
    monotonic_fn: Callable[[], float],
) -> None:
    """Group >1 MiB candidates by metadata+hash, then compare byte-for-byte and hardlink."""
    by_meta: dict[tuple[int, int, int, int, int], list[_HardlinkCandidate]] = defaultdict(list)
    for cand in candidates:
        key = (cand.info.st_dev, cand.info.st_size, cand.info.st_mode, cand.info.st_uid, cand.info.st_gid)
        by_meta[key].append(cand)

    for group in by_meta.values():
        distinct_inodes = {(c.info.st_dev, c.info.st_ino) for c in group}
        if len(distinct_inodes) < 2:
            continue
        by_sha: dict[str, list[_HardlinkCandidate]] = defaultdict(list)
        for cand in group:
            if stop := _stop_reason(deadline, now_fn, monotonic_fn):
                result.stopped_reason = stop
                return
            hstatus = _first_hash_candidate(
                fds,
                cand,
                root_dev=root_dev,
                root_mount=root_mount,
                deadline=deadline,
                now_fn=now_fn,
                monotonic_fn=monotonic_fn,
            )
            if hstatus in ("time_limit", "backup_window"):
                result.stopped_reason = hstatus
                return
            if hstatus == "ok":
                by_sha[cand.sha256].append(cand)

        for sha_group in by_sha.values():
            if len({(c.info.st_dev, c.info.st_ino) for c in sha_group}) < 2:
                continue
            # Prefer an already-multi-linked or oldest inode as the staying copy.
            sha_group.sort(
                key=lambda c: (-c.info.st_nlink, c.info.st_mtime_ns, c.parent, c.folder_name, c.rel_parts)
            )
            keeper = sha_group[0]
            for src in sha_group[1:]:
                if stop := _stop_reason(deadline, now_fn, monotonic_fn):
                    result.stopped_reason = stop
                    return
                if keeper.info.st_nlink >= _MAX_HARDLINKS:
                    keeper = src
                    continue
                if src.info.st_ino == keeper.info.st_ino:
                    continue
                if src.info.st_nlink != 1:
                    result.skipped_by_reason["hardlink_multi_linked"] += 1
                    continue
                outcome = _compare_and_hardlink_pair(
                    fds,
                    keeper,
                    src,
                    apply=apply,
                    root_dev=root_dev,
                    root_mount=root_mount,
                    deadline=deadline,
                    now_fn=now_fn,
                    monotonic_fn=monotonic_fn,
                )
                if outcome in ("time_limit", "backup_window"):
                    result.stopped_reason = outcome
                    return
                if outcome == "hardlinked":
                    result.hardlinked_files += 1
                    result.hardlinked_bytes += src.info.st_size
                elif outcome == "would_hardlink":
                    result.would_hardlink_files += 1
                    result.would_hardlink_bytes += src.info.st_size
                elif outcome == "error":
                    result.errors += 1
                    result.skipped_by_reason["hardlink_error"] += 1
                elif outcome != "already_linked":
                    result.skipped_by_reason[f"hardlink_{outcome}"] += 1


def sweep(
    task_root: Path,
    *,
    apply: bool = False,
    min_age_days: float = DEFAULT_MIN_AGE_DAYS,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    as_of: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    started_monotonic: float | None = None,
) -> PackResult:
    """Report or apply lossless zstd packing and >1 MiB hardlink dedup on settled ``.artifacts`` folders."""
    if not task_root.is_absolute():
        raise ValueError("task root must be absolute")
    if not math.isfinite(min_age_days) or min_age_days < DEFAULT_MIN_AGE_DAYS:
        raise ValueError(f"min_age_days must be finite and at least {DEFAULT_MIN_AGE_DAYS}")
    if not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("max_seconds must be finite and positive")

    clock_utc = now_fn if now_fn is not None else ((lambda: as_of) if as_of is not None else (lambda: datetime.now(UTC)))
    clock_mono = monotonic_fn if monotonic_fn is not None else time.monotonic
    started_mono = clock_mono() if started_monotonic is None else started_monotonic
    deadline = started_mono + max_seconds
    started_utc = clock_utc()
    if started_utc.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")

    result = PackResult(mode="apply" if apply else "report")
    if stop := _stop_reason(deadline, clock_utc, clock_mono):
        result.stopped_reason = stop
        result.duration_s = max(0.0, clock_mono() - started_mono)
        return result

    mounts = mount_points()
    if mounts is None:
        result.withheld, result.errors = "mount_inventory", 1
        result.duration_s = max(0.0, clock_mono() - started_mono)
        return result

    cutoff = started_utc.timestamp() - min_age_days * 86400
    with ExitStack() as roots:
        tasks_fd = os.open(task_root, _DIR_FLAGS)
        roots.callback(os.close, tasks_fd)
        root_st = os.fstat(tasks_fd)
        root_dev = root_st.st_dev
        root_mount = fd_mount_id(tasks_fd)
        if root_mount is None:
            result.withheld, result.errors = "mount_inventory", 1
            result.duration_s = max(0.0, clock_mono() - started_mono)
            return result

        fds: dict[str, int] = {"": tasks_fd}
        if (arch_fd := retention._open_child(tasks_fd, ARCHIVE_DIR_NAME, roots)) is not None:
            fds[ARCHIVE_DIR_NAME] = arch_fd

        keep = retention._keep_set(task_root, apply=False, include_stats=False)
        if keep.withheld != "none":
            result.withheld = keep.withheld
            result.withheld_error = keep.withheld_error
            result.errors = 1
            result.duration_s = max(0.0, clock_mono() - started_mono)
            return result
        if stop := _stop_reason(deadline, clock_utc, clock_mono):
            result.stopped_reason = stop
            result.duration_s = max(0.0, clock_mono() - started_mono)
            return result

        folders = _discover_artifact_folders(fds, root_dev=root_dev, mounts=mounts, task_root=task_root)
        result.folders_scanned = len(folders)
        if not folders:
            result.duration_s = max(0.0, clock_mono() - started_mono)
            return result
        if stop := _stop_reason(deadline, clock_utc, clock_mono):
            result.stopped_reason = stop
            result.duration_s = max(0.0, clock_mono() - started_mono)
            return result

        skip_cache = _load_skip_cache(task_root.parent)
        skip_dirty = [False]
        existing_folders = {f"{p}/{n}" if p else n for p, n, _, _ in folders}
        stale_keys = [k for k in skip_cache if k[0] not in existing_folders]
        if stale_keys:
            for k in stale_keys:
                del skip_cache[k]
            skip_dirty[0] = True

        hardlink_candidates: list[_HardlinkCandidate] = []
        for offset in range(0, len(folders), _LOCK_BATCH_SIZE):
            if in_backup_window(clock_utc()):
                result.stopped_reason = "backup_window"
                break
            if clock_mono() >= deadline:
                result.stopped_reason = "time_limit"
                break
            batch = folders[offset : offset + _LOCK_BATCH_SIZE]
            eligible_batch: list[tuple[str, str, str, dict[tuple[str, str], tuple[dict[str, Any], str]]]] = []

            # Classify the batch under shared archive lock + per-task locks, then release before compression I/O.
            with ExitStack() as locks:
                locks.enter_context(task_archive_lock(task_root, moving=False))
                if not os.path.samestat(task_root.lstat(), os.fstat(tasks_fd)) or not retention._archive_matches(
                    tasks_fd, fds.get(ARCHIVE_DIR_NAME),
                ):
                    result.withheld, result.errors = "task_inventory_changed", result.errors + 1
                    break
                parents = [(p, fd, sorted(os.listdir(fd))) for p, fd in fds.items()]
                for parent, folder_name, task_id, folder_info in batch:
                    if task_id.startswith(_COORDINATOR_PREFIX):
                        result.folders_held += 1
                        result.held_by_reason["coordinator"] += 1
                        continue
                    with ExitStack() as task_lock:
                        lock_reason = retention._lock_task(tasks_fd, task_id, apply=apply, stack=task_lock)
                        if lock_reason is not None:
                            result.folders_held += 1
                            result.held_by_reason[lock_reason] += 1
                            continue
                        family = _family_entries_for_task(task_id, parent, folder_name, folder_info, parents)
                        if retention._family_hold(task_id, family, keep):
                            result.folders_held += 1
                            result.held_by_reason["batch_state_hold"] += 1
                            continue
                        reason, records, _newest = retention._history(task_id, parents, family, cutoff, keep)
                        if reason is not None:
                            result.folders_held += 1
                            result.held_by_reason[reason] += 1
                            continue
                        if not records:
                            result.folders_held += 1
                            result.held_by_reason["task_record_missing"] += 1
                            continue
                        if _is_coordinator_family(task_id, records):
                            result.folders_held += 1
                            result.held_by_reason["coordinator"] += 1
                            continue
                        keep_reason: str | None = None
                        for rec, _ in records.values():
                            if keep._record_has_open_pr(rec):
                                keep_reason = "open_pr"
                                break
                            if ref_reason := keep.reference_reason(task_id):
                                keep_reason = ref_reason
                                break
                        if keep_reason is not None:
                            result.folders_held += 1
                            result.held_by_reason[keep_reason] += 1
                            continue
                        eligible_batch.append((parent, folder_name, task_id, records))

            if result.withheld != "none":
                break
            for parent, folder_name, task_id, records in eligible_batch:
                if stop := _stop_reason(deadline, clock_utc, clock_mono):
                    result.stopped_reason = stop
                    break
                _walk_and_pack_folder(
                    task_root,
                    fds,
                    task_id=task_id,
                    parent=parent,
                    folder_name=folder_name,
                    records=records,
                    apply=apply,
                    cutoff=cutoff,
                    root_dev=root_dev,
                    root_mount=root_mount,
                    mounts=mounts,
                    published_roots=keep.published_roots,
                    skip_cache=skip_cache,
                    skip_dirty=skip_dirty,
                    hardlink_candidates=hardlink_candidates,
                    result=result,
                    deadline=deadline,
                    now_fn=clock_utc,
                    monotonic_fn=clock_mono,
                )
                if result.stopped_reason != "complete":
                    break

        if result.withheld == "none" and result.stopped_reason == "complete" and hardlink_candidates:
            _deduplicate_hardlinks(
                fds,
                hardlink_candidates,
                apply=apply,
                root_dev=root_dev,
                root_mount=root_mount,
                result=result,
                deadline=deadline,
                now_fn=clock_utc,
                monotonic_fn=clock_mono,
            )

        if apply and skip_dirty[0] and result.withheld == "none":
            with contextlib.suppress(OSError, UnsafeEntryError):
                _save_skip_cache(task_root.parent, skip_cache)

    result.duration_s = max(0.0, clock_mono() - started_mono)
    return result


def _journal(result: PackResult) -> None:
    held = ",".join(f"{k}:{v}" for k, v in sorted(result.held_by_reason.items())) or "none"
    skipped = ",".join(f"{k}:{v}" for k, v in sorted(result.skipped_by_reason.items())) or "none"
    status = "withheld" if result.withheld != "none" else "partial" if result.errors else result.stopped_reason
    print(
        f"task-folder-pack mode={result.mode} status={status} stopped_reason={result.stopped_reason} "
        f"folders_scanned={result.folders_scanned} folders_eligible={result.folders_eligible} "
        f"folders_held={result.folders_held} files_scanned={result.files_scanned} "
        f"would_pack_files={result.would_pack_files} would_pack_before_bytes={result.would_pack_before_bytes} "
        f"would_pack_after_bytes={result.would_pack_after_bytes} "
        f"packed_files={result.packed_files} packed_before_bytes={result.packed_before_bytes} "
        f"packed_after_bytes={result.packed_after_bytes} "
        f"incompressible_files={result.incompressible_files} "
        f"cached_incompressible_files={result.cached_incompressible_files} "
        f"would_hardlink_files={result.would_hardlink_files} would_hardlink_bytes={result.would_hardlink_bytes} "
        f"hardlinked_files={result.hardlinked_files} hardlinked_bytes={result.hardlinked_bytes} "
        f"cleaned_tmp={result.cleaned_tmp} errors={result.errors} duration_s={result.duration_s:.3f} "
        f"held_by_reason={held} skipped_by_reason={skipped} "
        f"withheld_source={result.withheld} withheld_error={result.withheld_error}"
    )


def scheduled_main(
    *,
    apply: bool,
    as_of: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> int:
    """Entry point invoked daily from ``task_log_retention --scheduled``."""
    started = time.monotonic()
    lower_process_priority()
    try:
        result = sweep(tasks_dir(), apply=apply, as_of=as_of, now_fn=now_fn, started_monotonic=started)
    except (OSError, ValueError, RuntimeError, OverflowError) as error:
        result = PackResult(
            mode="apply" if apply else "report",
            withheld="task_inventory",
            withheld_error=retention._error_code(error),
            errors=1,
            duration_s=max(0.0, time.monotonic() - started),
        )
    _journal(result)
    return int(bool(result.errors))


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(
        description=(
            "Report or pack cold files (>=32 KiB) and hard-link large duplicates (>1 MiB) "
            "inside settled task .artifacts folders."
        ),
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.maintenance.task_folder_pack\n"
            "  .venv/bin/python -m lu_machinery.maintenance.task_folder_pack --apply\n"
            "  .venv/bin/python -m lu_machinery.maintenance.task_folder_pack --tasks-dir /path/to/tasks --json\n"
            "Outputs: aggregate public summary line (or --json) without task or file names.\n"
            "Exit codes: 0 complete or stopped at time/backup boundary, 1 withheld or errors, 2 invalid arguments.\n"
            "Related: docs/runbooks/tmp-retention.md, infra #2484."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--apply", action="store_true", help="Pack files to .zst and hard-link duplicates. Default is report-only.")
    parser.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory (default: LU_TASKS_DIR or state tasks dir).")
    parser.add_argument(
        "--min-age-days",
        type=float,
        default=DEFAULT_MIN_AGE_DAYS,  # not-a-parameter: fixed 2-day minimum floor
        help="Minimum days since task settlement and file mtime (minimum 2, default 2).",
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=DEFAULT_MAX_SECONDS,  # not-a-parameter: fixed 10-minute run cap
        help="Self-stop time limit in seconds (default 600, max 600).",
    )
    parser.add_argument("--json", action="store_true", help="Print aggregate JSON summary instead of journal line.")
    args = parser.parse_args(argv)
    if not math.isfinite(args.min_age_days) or args.min_age_days < DEFAULT_MIN_AGE_DAYS:
        parser.error(f"--min-age-days must be finite and at least {DEFAULT_MIN_AGE_DAYS}")
    if not math.isfinite(args.max_seconds) or not (0 < args.max_seconds <= DEFAULT_MAX_SECONDS):
        parser.error(f"--max-seconds must be finite, positive, and at most {DEFAULT_MAX_SECONDS}")
    lower_process_priority()
    target = args.tasks_dir.resolve() if args.tasks_dir is not None else tasks_dir()
    try:
        result = sweep(
            target,
            apply=args.apply,
            min_age_days=args.min_age_days,
            max_seconds=args.max_seconds,
            started_monotonic=started,
        )
    except (OSError, ValueError, RuntimeError, OverflowError) as error:
        result = PackResult(
            mode="apply" if args.apply else "report",
            withheld="task_inventory",
            withheld_error=retention._error_code(error),
            errors=1,
            duration_s=max(0.0, time.monotonic() - started),
        )
    if args.json:
        print(json.dumps(result.as_dict(), sort_keys=True))
    else:
        _journal(result)
    return int(bool(result.errors))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
