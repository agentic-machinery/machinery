"""Descriptor-safe reader for raw and gzip-compressed task stream logs (#3169).

Every lookup prefers the raw log file (``<task-id>.stdout.log`` or ``<task-id>.stderr.log``) and
falls back to ``<name>.gz`` only on ``FileNotFoundError``. Symlinks, FIFOs, directories, foreign
files, and permission errors fail closed immediately without falling back to a compressed copy.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import zlib
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below

__all__ = [
    "CorruptTaskLogError",
    "StaleTaskLogError",
    "TaskLogError",
    "TaskLogInfo",
    "TaskLogStream",
    "TaskLogTooLargeError",
    "UnsafeEntryError",
    "inspect_task_log_below",
    "open_task_log",
    "open_task_log_below",
    "read_task_log_bytes",
    "read_task_log_tail",
    "verify_gzip_fd",
]

_CHUNK_BYTES = 65536  # not-a-parameter: internal streaming I/O buffer size
_GZIP_MAGIC = b"\x1f\x8b"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC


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
        fd = safe_open_below(dir_fd, name, os.O_RDONLY)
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
        fd = safe_open_below(dir_fd, name, os.O_RDONLY)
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
