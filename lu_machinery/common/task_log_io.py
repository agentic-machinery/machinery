"""Descriptor-safe reader for raw and gzip-compressed task stream logs (#3169).

Every lookup prefers the raw log file (``<task-id>.stdout.log`` or ``<task-id>.stderr.log``) and
falls back to ``<name>.gz`` only on ``FileNotFoundError``. Symlinks, FIFOs, directories, foreign
files, and permission errors fail closed immediately without falling back to a compressed copy.
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import hashlib
import io
import math
import os
import re
import secrets
import signal
import stat
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below

__all__ = [
    "COMPRESS_TMP_RE",
    "CorruptTaskLogError",
    "StaleTaskLogError",
    "TaskLogError",
    "TaskLogInfo",
    "TaskLogStream",
    "TaskLogTooLargeError",
    "UnsafeEntryError",
    "cleanup_compress_tmp_below",
    "compress_task_log_below",
    "entry_identity",
    "inspect_task_log_below",
    "open_task_log",
    "open_task_log_below",
    "read_task_log_bytes",
    "read_task_log_tail",
    "run_not_before",
    "transcript_info",
    "transcript_paths",
    "verify_gzip_fd",
]

_CHUNK_BYTES = 65536  # not-a-parameter: internal streaming I/O buffer size
_GZIP_COMPRESS_LEVEL = 6  # not-a-parameter: standard gzip level shared by settlement and retention
_COARSE_CLOCK_SLACK_S = 1.0  # not-a-parameter: Linux coarse filesystem mtime tick tolerance
_GZIP_MAGIC = b"\x1f\x8b"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
COMPRESS_TMP_RE = re.compile(r"\.compress\.(.+)\.[1-9][0-9]*\.[0-9a-f]{16}\.tmp")


class TaskLogError(OSError):
    """Base error for unreadable, corrupt, stale, or over-limit task logs."""


class CorruptTaskLogError(TaskLogError):
    """Compressed task log is empty, malformed, truncated, or has trailing garbage."""


class TaskLogTooLargeError(TaskLogError):
    """Raw or decompressed task log exceeds the caller's hard byte limit."""


class StaleTaskLogError(TaskLogError):
    """Fallback compressed log predates the requested run's start boundary."""


@dataclass(frozen=True, slots=True)
class TaskLogInfo:
    """Metadata for one task log stream without exposing private paths or content."""

    source: str  # "raw" or "gzip"
    stored_bytes: int
    original_bytes: int | None
    mtime_ns: int
    has_raw: bool
    has_compressed: bool


def _not_before_ns(not_before: float | datetime | None) -> int | None:
    if not_before is None:
        return None
    if isinstance(not_before, datetime):
        if not_before.tzinfo is None:
            raise ValueError("not_before datetime must be timezone-aware")
        stamp = not_before.timestamp()
    else:
        stamp = float(not_before)
    if not math.isfinite(stamp):
        raise ValueError("not_before must be finite")
    return int(stamp * 1_000_000_000)


def _validate_max_bytes(max_bytes: int | None, *, name: str = "max_bytes") -> None:
    if max_bytes is not None and (isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0):
        raise ValueError(f"{name} must be a non-negative integer or None")


def _validate_name(name: str) -> None:
    if not name or "/" in name or "\\" in name or "\x00" in name or name in {".", ".."}:
        raise ValueError("task log name must be a single path component")


class _RawBoundedStream(io.RawIOBase):
    """Bounded reader over a regular file descriptor with identical cap semantics to gzip."""

    def __init__(self, source: io.BufferedReader | Any, *, max_bytes: int | None, allow_truncate: bool) -> None:
        super().__init__()
        self._source = source
        self._max_bytes = max_bytes
        self._allow_truncate = allow_truncate
        self.bytes_read = 0
        self.truncated = False
        self._eof = False

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        if not self.closed:
            try:
                self._source.close()
            finally:
                super().close()

    def readinto(self, buffer: Any) -> int:
        if self.closed or self._eof or self.truncated:
            return 0
        size = len(buffer)
        if not size:
            return 0
        budget = size
        if self._max_bytes is not None:
            remaining = self._max_bytes - self.bytes_read
            if remaining <= 0:
                extra = self._source.read(1)
                if not extra:
                    self._eof = True
                    return 0
                if self._allow_truncate:
                    self.truncated = True
                    return 0
                raise TaskLogTooLargeError("task log exceeds configured byte limit")
            budget = min(budget, remaining)
        chunk = self._source.read(budget)
        if not chunk:
            self._eof = True
            return 0
        buffer[: len(chunk)] = chunk
        self.bytes_read += len(chunk)
        if self._max_bytes is not None and self.bytes_read >= self._max_bytes:
            extra = self._source.read(1)
            if not extra:
                self._eof = True
            elif self._allow_truncate:
                self.truncated = True
            else:
                raise TaskLogTooLargeError("task log exceeds configured byte limit")
        return len(chunk)


class _GzipBoundedStream(io.RawIOBase):
    """Strict streaming gzip decoder bounded in decompressed bytes via zlib.decompressobj(31)."""

    def __init__(self, source: Any, *, max_bytes: int | None, allow_truncate: bool) -> None:
        super().__init__()
        self._source = source
        self._max_bytes = max_bytes
        self._allow_truncate = allow_truncate
        self._decoder = zlib.decompressobj(31)
        self._input = b""
        self._source_done = False
        self._between = False
        self._saw_member = False
        self._raw_consumed = 0
        self._eof = False
        self.bytes_read = 0
        self.truncated = False

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        if not self.closed:
            try:
                self._source.close()
            finally:
                super().close()

    def _read_more(self) -> bool:
        if self._source_done:
            return False
        raw = self._source.read(_CHUNK_BYTES)
        if not raw:
            self._source_done = True
            return False
        self._raw_consumed += len(raw)
        self._input += raw
        return True

    def _start_next_member(self) -> bool:
        while len(self._input) < len(_GZIP_MAGIC) and self._read_more():
            pass
        if not self._input:
            self._eof = True
            return False
        if not self._input.startswith(_GZIP_MAGIC):
            raise CorruptTaskLogError("trailing data after gzip stream")
        self._decoder = zlib.decompressobj(31)
        self._between = False
        return True

    def _decompress_chunk(self, budget: int) -> bytes:
        while True:
            if self._between and not self._start_next_member():
                return b""
            if not self._input and not self._read_more():
                try:
                    out = self._decoder.flush(budget)
                except zlib.error as exc:
                    raise CorruptTaskLogError("corrupt gzip stream") from exc
                if out:
                    self._saw_member = True
                    return out
                if self._decoder.eof:
                    self._saw_member = True
                    self._input = self._decoder.unused_data
                    self._between = True
                    continue
                if not self._saw_member and self._raw_consumed == 0:
                    raise CorruptTaskLogError("empty gzip task log")
                raise CorruptTaskLogError("truncated gzip task log")
            try:
                out = self._decoder.decompress(self._input, budget)
            except zlib.error as exc:
                raise CorruptTaskLogError("corrupt gzip stream") from exc
            if self._decoder.eof:
                self._saw_member = True
                self._input = self._decoder.unused_data
                self._between = True
            else:
                self._input = self._decoder.unconsumed_tail
            if out:
                self._saw_member = True
                return out
            if self._between:
                continue
            if self._input:
                raise CorruptTaskLogError("gzip decoder made no progress")

    def readinto(self, buffer: Any) -> int:
        if self.closed or self._eof or self.truncated:
            return 0
        size = len(buffer)
        if not size:
            return 0
        budget = size
        if self._max_bytes is not None:
            remaining = self._max_bytes - self.bytes_read
            if remaining <= 0:
                extra = self._decompress_chunk(1)
                if not extra:
                    return 0
                if self._allow_truncate:
                    self.truncated = True
                    return 0
                raise TaskLogTooLargeError("decompressed task log exceeds configured byte limit")
            budget = min(budget, remaining)
        out = self._decompress_chunk(budget)
        if not out:
            return 0
        buffer[: len(out)] = out
        self.bytes_read += len(out)
        if self._max_bytes is not None and self.bytes_read >= self._max_bytes:
            extra = self._decompress_chunk(1)
            if not extra:
                self._eof = True
            elif self._allow_truncate:
                self.truncated = True
            else:
                raise TaskLogTooLargeError("decompressed task log exceeds configured byte limit")
        return len(out)


class TaskLogStream(io.BufferedReader):
    """Buffered binary stream over a raw or gzip-compressed task log."""

    def __init__(
        self,
        raw: _RawBoundedStream | _GzipBoundedStream,
        *,
        source: str,
        stored_bytes: int,
        mtime_ns: int,
    ) -> None:
        super().__init__(raw, buffer_size=_CHUNK_BYTES)
        self._bounded = raw
        self.source = source
        self.stored_bytes = stored_bytes
        self.mtime_ns = mtime_ns

    @property
    def truncated(self) -> bool:
        return self._bounded.truncated

    @property
    def bytes_read(self) -> int:
        return self._bounded.bytes_read


def _open_raw(directory: int, name: str) -> int:
    try:
        return safe_open_below(directory, name, os.O_RDONLY)
    except BlockingIOError:
        os.sched_yield()  # A nonblocking reader can race the initial lease downgrade.
        return safe_open_below(directory, name, os.O_RDONLY)


def open_task_log_below(
    dir_fd: int,
    name: str,
    *,
    max_bytes: int | None = None,
    allow_truncate: bool = False,
    not_before: float | datetime | None = None,
) -> TaskLogStream:
    """Open raw ``name`` below ``dir_fd``, falling back to ``name.gz`` only on FileNotFoundError."""
    _validate_name(name)
    _validate_max_bytes(max_bytes)
    threshold_ns = _not_before_ns(not_before)
    try:
        fd = _open_raw(dir_fd, name)
        source = "raw"
    except FileNotFoundError:
        if name.endswith(".gz"):
            raise
        fd = safe_open_below(dir_fd, f"{name}.gz", os.O_RDONLY)
        source = "gzip"
    try:
        info = os.fstat(fd)
        if source == "gzip" and threshold_ns is not None and info.st_mtime_ns < threshold_ns:
            raise StaleTaskLogError("compressed task log predates the requested run")
        if source == "raw" and max_bytes is not None and not allow_truncate and info.st_size > max_bytes:
            raise TaskLogTooLargeError("task log exceeds configured byte limit")
        backing = os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise
    bounded: _RawBoundedStream | _GzipBoundedStream
    if source == "raw":
        bounded = _RawBoundedStream(backing, max_bytes=max_bytes, allow_truncate=allow_truncate)
    else:
        bounded = _GzipBoundedStream(backing, max_bytes=max_bytes, allow_truncate=allow_truncate)
    return TaskLogStream(bounded, source=source, stored_bytes=info.st_size, mtime_ns=info.st_mtime_ns)


def open_task_log(
    path: Path,
    *,
    max_bytes: int | None = None,
    allow_truncate: bool = False,
    not_before: float | datetime | None = None,
) -> TaskLogStream:
    """Open raw ``path`` or its ``.gz`` fallback safely through its parent directory descriptor."""
    dir_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        return open_task_log_below(
            dir_fd,
            path.name,
            max_bytes=max_bytes,
            allow_truncate=allow_truncate,
            not_before=not_before,
        )
    finally:
        os.close(dir_fd)


def transcript_paths(root: Path, pattern: str) -> set[Path]:
    """Logical plain names, including during publication when both copies exist."""
    return set(root.glob(pattern)) | {p.with_suffix("") for p in root.glob(pattern + ".gz")}


def transcript_info(path: Path, *, verify: bool = False) -> TaskLogInfo:
    fd = os.open(path.parent, _DIR_FLAGS)
    try:
        return inspect_task_log_below(fd, path.name, verify_gzip=verify)
    finally:
        os.close(fd)


def verify_gzip_fd(
    fd: int,
    *,
    expected_sha256: str | None = None,
    expected_bytes: int | None = None,
    max_bytes: int | None = None,
) -> tuple[int, str]:
    """Verify a complete gzip stream on ``fd`` from offset 0 to EOF, returning ``(bytes, sha256)``."""
    _validate_max_bytes(max_bytes)
    dup_fd = os.dup(fd)
    try:
        os.lseek(dup_fd, 0, os.SEEK_SET)
        backing = os.fdopen(dup_fd, "rb", buffering=0)
    except BaseException:
        os.close(dup_fd)
        raise
    hasher = hashlib.sha256()
    total = 0
    with _GzipBoundedStream(backing, max_bytes=max_bytes, allow_truncate=False) as stream:
        buf = bytearray(_CHUNK_BYTES)
        while n := stream.readinto(buf):
            view = memoryview(buf)[:n]
            hasher.update(view)
            total += n
    digest = hasher.hexdigest()
    if expected_bytes is not None and total != expected_bytes:
        raise CorruptTaskLogError("verified gzip byte count mismatch")
    if expected_sha256 is not None and digest != expected_sha256:
        raise CorruptTaskLogError("verified gzip sha256 mismatch")
    return total, digest


def read_task_log_bytes(
    path: Path,
    *,
    max_bytes: int | None = None,
    allow_truncate: bool = False,
    not_before: float | datetime | None = None,
) -> tuple[bytes, bool]:
    """Read raw or compressed log bytes, returning ``(data, truncated)``."""
    with open_task_log(path, max_bytes=max_bytes, allow_truncate=allow_truncate, not_before=not_before) as stream:
        data = stream.read()
        return data, stream.truncated


def read_task_log_tail(
    path: Path,
    limit: int,
    *,
    max_decompressed_bytes: int | None = None,
    not_before: float | datetime | None = None,
) -> tuple[bytes, bool]:
    """Read at most the last ``limit`` bytes of a raw or compressed log, returning ``(tail, at_line_start)``."""
    _validate_max_bytes(limit, name="limit")
    _validate_max_bytes(max_decompressed_bytes, name="max_decompressed_bytes")
    threshold_ns = _not_before_ns(not_before)
    dir_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        _validate_name(path.name)
        try:
            fd = safe_open_below(dir_fd, path.name, os.O_RDONLY)
            source = "raw"
        except FileNotFoundError:
            if path.name.endswith(".gz"):
                raise
            fd = safe_open_below(dir_fd, f"{path.name}.gz", os.O_RDONLY)
            source = "gzip"
    finally:
        os.close(dir_fd)

    try:
        info = os.fstat(fd)
        if source == "gzip" and threshold_ns is not None and info.st_mtime_ns < threshold_ns:
            raise StaleTaskLogError("compressed task log predates the requested run")
        backing = os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise

    if source == "raw":
        with backing:
            if max_decompressed_bytes is not None and info.st_size > max_decompressed_bytes:
                raise TaskLogTooLargeError("task log exceeds configured byte limit")
            if limit == 0:
                return b"", True
            start = max(0, info.st_size - limit)
            at_line_start = True
            if start:
                backing.seek(start - 1)
                at_line_start = backing.read(1) == b"\n"
            chunks: list[bytes] = []
            remaining = limit
            while remaining > 0 and (piece := backing.read(min(_CHUNK_BYTES, remaining))):
                chunks.append(piece)
                remaining -= len(piece)
            return b"".join(chunks), at_line_start

    # Streaming tail over a complete gzip stream: O(limit) memory, full CRC/trailer proof.
    window: deque[bytes] = deque()
    buffered = 0
    total = 0
    keep = limit + 1 if limit > 0 else 0
    with _GzipBoundedStream(backing, max_bytes=max_decompressed_bytes, allow_truncate=False) as stream:
        buf = bytearray(_CHUNK_BYTES)
        while n := stream.readinto(buf):
            total += n
            if keep == 0:
                continue
            chunk = bytes(memoryview(buf)[:n])
            window.append(chunk)
            buffered += n
            while buffered - len(window[0]) >= keep:
                buffered -= len(window.popleft())
    if limit == 0 or total == 0:
        return b"", True
    joined = b"".join(window)
    if total <= limit:
        return joined, True
    tail_with_prev = joined[-(limit + 1) :]
    return tail_with_prev[1:], tail_with_prev[:1] == b"\n"


def inspect_task_log_below(
    dir_fd: int,
    name: str,
    *,
    verify_gzip: bool = True,
    max_decompressed_bytes: int | None = None,
    not_before: float | datetime | None = None,
) -> TaskLogInfo:
    """Inspect a task log stream below ``dir_fd`` without double-counting raw and ``.gz``."""
    _validate_name(name)
    _validate_max_bytes(max_decompressed_bytes, name="max_decompressed_bytes")
    threshold_ns = _not_before_ns(not_before)
    gz_name = f"{name}.gz"
    has_gz = False
    if not name.endswith(".gz"):
        try:
            os.stat(gz_name, dir_fd=dir_fd, follow_symlinks=False)
            has_gz = True
        except FileNotFoundError:
            has_gz = False
    try:
        fd = _open_raw(dir_fd, name)
    except FileNotFoundError:
        if name.endswith(".gz"):
            raise
        gz_fd = safe_open_below(dir_fd, gz_name, os.O_RDONLY)
        try:
            info = os.fstat(gz_fd)
            if threshold_ns is not None and info.st_mtime_ns < threshold_ns:
                raise StaleTaskLogError("compressed task log predates the requested run")
            original_bytes: int | None = None
            if verify_gzip:
                original_bytes, _ = verify_gzip_fd(gz_fd, max_bytes=max_decompressed_bytes)
            return TaskLogInfo(
                source="gzip",
                stored_bytes=info.st_size,
                original_bytes=original_bytes,
                mtime_ns=info.st_mtime_ns,
                has_raw=False,
                has_compressed=True,
            )
        finally:
            os.close(gz_fd)
    try:
        info = os.fstat(fd)
        return TaskLogInfo(
            source="raw",
            stored_bytes=info.st_size,
            original_bytes=info.st_size,
            mtime_ns=info.st_mtime_ns,
            has_raw=True,
            has_compressed=has_gz,
        )
    finally:
        os.close(fd)


def entry_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Stable inode identity tuple for TOCTOU verification across open/link/unlink."""
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size, stat.S_IFMT(info.st_mode)


def run_not_before(record: Mapping[str, Any]) -> datetime | None:
    """Return a run-start freshness boundary for compressed log fallbacks, or None if unavailable."""
    started = record.get("started_at")
    if not isinstance(started, str) or not started:
        return None
    try:
        when = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when - timedelta(seconds=_COARSE_CLOCK_SLACK_S)


def cleanup_compress_tmp_below(
    logs_fd: int,
    task_id: str,
    *,
    names: Iterable[str] | None = None,
) -> int:
    """Remove abandoned ``.compress.<task_id>.*.tmp`` staging links owned by current UID below ``logs_fd``."""
    uid = os.geteuid()
    cleaned = 0
    candidates = os.listdir(logs_fd) if names is None else names
    for name in candidates:
        match = COMPRESS_TMP_RE.fullmatch(name)
        if match is None or match[1] != task_id:
            continue
        try:
            current = os.stat(name, dir_fd=logs_fd, follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode) or current.st_uid != uid:
                continue
            os.unlink(name, dir_fd=logs_fd)
        except OSError:
            continue
        cleaned += 1
    if cleaned:
        with contextlib.suppress(OSError):
            os.fsync(logs_fd)
    return cleaned


def _hash_fd(src_fd: int) -> tuple[int, str]:
    """Read ``src_fd`` from offset 0 to EOF, returning ``(byte_count, sha256_hex)``."""
    os.lseek(src_fd, 0, os.SEEK_SET)
    hasher = hashlib.sha256()
    total = 0
    while chunk := os.read(src_fd, _CHUNK_BYTES):
        hasher.update(chunk)
        total += len(chunk)
    return total, hasher.hexdigest()


def compress_task_log_below(
    logs_fd: int,
    name: str,
    *,
    task_id: str,
    min_bytes: int,
    expected_info: os.stat_result | None = None,
    verify_unchanged: Callable[[], bool] | None = None,
    transcript: bool = False,
) -> tuple[str, int, int]:
    """Losslessly gzip-compress one regular raw log below ``logs_fd`` with full verification and safe recovery.

    Returns ``(outcome, raw_bytes, compressed_bytes)`` where ``outcome`` is one of:
    ``"compressed"``, ``"missing"``, ``"below_compress_threshold"``, ``"incompressible"``,
    ``"compressed_exists"``, or ``"compress_refused"``.
    """
    _validate_name(name)
    _validate_max_bytes(min_bytes, name="min_bytes")
    if name.endswith(".gz"):
        return "compress_refused", 0, 0
    dst_name = f"{name}.gz"
    tmp_name: str | None = None
    tmp_unlinked = False
    src_fd: int | None = None
    tmp_fd: int | None = None
    expected_id: tuple[int, int, int, int, int] | None = (
        entry_identity(expected_info) if expected_info is not None else None
    )

    def _source_unchanged() -> bool:
        if verify_unchanged is not None and not verify_unchanged():
            return False
        if transcript and src_fd is not None and fcntl.fcntl(src_fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
            return False
        if expected_id is None:
            return True
        if entry_identity(os.stat(name, dir_fd=logs_fd, follow_symlinks=False)) != expected_id:
            return False
        return src_fd is None or entry_identity(os.fstat(src_fd)) == expected_id

    try:
        if verify_unchanged is not None and not verify_unchanged():
            return "compress_refused", 0, 0
        try:
            src_fd = safe_open_below(logs_fd, name, os.O_RDONLY)
        except FileNotFoundError:
            return "missing", 0, 0
        src_info = os.fstat(src_fd)
        if expected_id is None:
            expected_id = entry_identity(src_info)
        elif entry_identity(src_info) != expected_id:
            return "compress_refused", 0, 0
        if transcript:
            # Prove no openers, then admit readers. A writer breaks the read lease.
            if (src_info.st_nlink != 1 or src_info.st_mode & 0o7000 or not hasattr(fcntl, "F_SETLEASE")
                    or signal.getsignal(signal.SIGURG) not in (signal.SIG_DFL, signal.SIG_IGN)):
                return "compress_refused", 0, 0
            fcntl.fcntl(src_fd, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(src_fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
            fcntl.fcntl(src_fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        if src_info.st_size <= min_bytes:
            return "below_compress_threshold", 0, 0
        if not _source_unchanged():
            return "compress_refused", 0, 0

        # Handle preexisting destination (crash recovery after os.link, or ID reuse) without overwriting it.
        dst_exists = True
        try:
            os.stat(dst_name, dir_fd=logs_fd, follow_symlinks=False)
        except FileNotFoundError:
            dst_exists = False
        if dst_exists and transcript:
            return "compressed_exists", 0, 0
        if dst_exists:
            raw_bytes, raw_digest = _hash_fd(src_fd)
            if raw_bytes != src_info.st_size:
                return "compress_refused", 0, 0
            existing_fd = safe_open_below(logs_fd, dst_name, os.O_RDONLY)
            try:
                existing_size = os.fstat(existing_fd).st_size
                decoded_bytes, decoded_digest = verify_gzip_fd(existing_fd)
            finally:
                os.close(existing_fd)
            if (decoded_bytes, decoded_digest) != (raw_bytes, raw_digest):
                return "compressed_exists", 0, 0
            os.fsync(logs_fd)
            if not _source_unchanged():
                return "compress_refused", 0, 0
            os.unlink(name, dir_fd=logs_fd)
            os.fsync(logs_fd)
            return "compressed", raw_bytes, existing_size

        tmp_name = f".compress.{task_id}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        tmp_fd = os.open(
            tmp_name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=logs_fd,
        )
        hasher = hashlib.sha256()
        raw_bytes = 0
        # Duplicate tmp_fd so closing the gzip wrapper never closes tmp_fd before verification and fsync.
        write_dup = os.dup(tmp_fd)
        try:
            raw_out = os.fdopen(write_dup, "wb", buffering=0)
        except BaseException:
            os.close(write_dup)
            raise
        with raw_out:
            with gzip.GzipFile(
                filename="", mode="wb", compresslevel=_GZIP_COMPRESS_LEVEL, mtime=0, fileobj=raw_out,
            ) as gz_out:
                while chunk := os.read(src_fd, _CHUNK_BYTES):
                    hasher.update(chunk)
                    raw_bytes += len(chunk)
                    gz_out.write(chunk)
            raw_out.flush()
        if raw_bytes != src_info.st_size:
            return "compress_refused", 0, 0
        os.fsync(tmp_fd)
        gz_size = os.fstat(tmp_fd).st_size
        if gz_size >= raw_bytes:
            return "incompressible", 0, 0
        raw_digest = hasher.hexdigest()
        verify_gzip_fd(tmp_fd, expected_sha256=raw_digest, expected_bytes=raw_bytes)
        if transcript:
            os.fchown(tmp_fd, -1, src_info.st_gid)
            os.fchmod(tmp_fd, stat.S_IMODE(src_info.st_mode))
        os.utime(tmp_fd, ns=(src_info.st_atime_ns, src_info.st_mtime_ns))
        os.fsync(tmp_fd)
        if not _source_unchanged():
            return "compress_refused", 0, 0

        try:
            os.link(tmp_name, dst_name, src_dir_fd=logs_fd, dst_dir_fd=logs_fd)
        except FileExistsError:
            if transcript:
                return "compressed_exists", 0, 0
            os.unlink(tmp_name, dir_fd=logs_fd)
            tmp_unlinked = True
            existing_fd = safe_open_below(logs_fd, dst_name, os.O_RDONLY)
            try:
                existing_size = os.fstat(existing_fd).st_size
                decoded_bytes, decoded_digest = verify_gzip_fd(existing_fd)
            finally:
                os.close(existing_fd)
            if (decoded_bytes, decoded_digest) != (raw_bytes, raw_digest):
                return "compressed_exists", 0, 0
            gz_size = existing_size
            os.fsync(logs_fd)
        else:
            os.fsync(logs_fd)
            os.unlink(tmp_name, dir_fd=logs_fd)
            tmp_unlinked = True
            os.fsync(logs_fd)

        if transcript and not os.path.samestat(
            os.fstat(tmp_fd), os.stat(dst_name, dir_fd=logs_fd, follow_symlinks=False),
        ):
            return "compress_refused", 0, 0
        if not _source_unchanged():
            return "compress_refused", 0, 0
        os.unlink(name, dir_fd=logs_fd)
        os.fsync(logs_fd)
        return "compressed", raw_bytes, gz_size
    except (OSError, ValueError, CorruptTaskLogError, UnsafeEntryError):
        return "compress_refused", 0, 0
    finally:
        if tmp_fd is not None:
            with contextlib.suppress(OSError):
                os.close(tmp_fd)
        if src_fd is not None:
            with contextlib.suppress(OSError):
                os.close(src_fd)
        if tmp_name is not None and not tmp_unlinked:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=logs_fd)
