"""Immutable-name generations behind the ``data/sources.db`` selector.

Layout: each published Sources store is one file under the real directory
``data/sources-generations/`` named ``sources.<utc>-<sha12>.db``; a name is
never reused. ``data/sources.db`` is a relative symlink, the selector, whose
text is exactly ``sources-generations/<name>``. SQLite resolves the link when it
opens the database and names the ``-wal``/``-shm`` sidecars after the
generation, so an opener that read the selector before a switch keeps a whole
old generation and can never pair it with another generation's sidecars.

Writers: one store-wide writer lock, ``data/.sources-writer.lock``, which is
never a generation file. A writer takes the lock, then resolves the selector,
and closes its connections before it releases the lock (``store_writer``).
The publisher holds the same lock from the moment it fingerprints the current
generation until the selector is switched, and refuses when the current
generation changed under it (``publish_generation``). A writable open of the
store without the lock is refused by ``scripts.lib.readonly_sqlite``.

Every function takes the selector path (``data/sources.db``) it works on. The
selector checks and ``live_store_path`` live in ``scripts.storage.topology`` (the
resolver); the lock bookkeeping the write guard reads lives in ``scripts.lib.readonly_sqlite``.

Retention: publication keeps every generation. Pruning is a separate,
operator-run command and is not part of this module.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from lu_machinery.common import json_depth
from lu_machinery.lib.readonly_sqlite import (
    ENV_STORE_WRITER_FD,
    ENV_STORE_WRITER_SELECTOR,
    STORE_WRITER_LOCK_NAME,
    SQLiteConnection,
    inherited_store_writer,
    open_readonly,
    register_store_writer,
    unregister_store_writer,
    writable_store_refusal,
)
from lu_machinery.storage.topology import (
    GENERATIONS_DIRNAME,
    SELECTOR_NAME,
    Layout,
    SelectorState,
    StoreKind,
    StoreRef,
    inspect_selector,
    is_generation_name,
    live_store_path,
    store_kind,
)
from lu_machinery.storage.wal_permissions import get_companion_paths, hold_database, lift_database

__all__ = [
    "GENERATIONS_DIRNAME",
    "SELECTOR_NAME",
    "GenerationError",
    "HeldWriter",
    "Layout",
    "Publication",
    "SelectorState",
    "SelectorSwitchNotDurable",
    "StoreKind",
    "StoreRef",
    "inspect_selector",
    "is_generation_name",
    "live_store_path",
    "one_generation",
    "publish_generation",
    "reader_pin",
    "store_kind",
    "store_writer",
    "writable_open_refusal",
    "writer_lock",
]

# The write guard in scripts.lib.readonly_sqlite owns the check; this is its name here.
writable_open_refusal = writable_store_refusal

WRITER_LOCK_NAME = STORE_WRITER_LOCK_NAME
RECEIPT_SUFFIX = ".receipt.json"
RECEIPT_SCHEMA = "sources-generation.receipt.v1"
# A process started by ``python -m scripts.storage write`` inherits the
# parent's locked descriptor and the selector it locked.
ENV_WRITER_FD = ENV_STORE_WRITER_FD
ENV_WRITER_SELECTOR = ENV_STORE_WRITER_SELECTOR

_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_MAX_RECEIPT_BYTES = 1024 * 1024
_LOG = logging.getLogger(__name__)

PublishMode = Literal["publish", "bootstrap", "restore"]


class GenerationError(RuntimeError):
    """A refused store operation. ``reason`` is a stable, path-free code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


class SelectorSwitchNotDurable(GenerationError):
    """The selector moved, but its directory fsync failed."""

    def __init__(self) -> None:
        super().__init__("selector_switch_not_durable")


def generation_name(sha256_hex: str, published_at: datetime) -> str:
    stamp = published_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"sources.{stamp}-{sha256_hex[:12]}.db"


def _wal_identity(generation: Path) -> tuple[int, int, int] | None:
    """An empty or absent WAL carries no frames, so both compare equal."""
    try:
        info = Path(f"{generation}-wal").lstat()
    except FileNotFoundError:
        return None
    if info.st_size == 0:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def fingerprint(generation: Path) -> tuple[Any, ...]:
    """Identity and content stamp of a generation and its WAL (the ``-shm`` index is excluded)."""
    info = generation.lstat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, _wal_identity(generation))


def is_held(generation: Path) -> bool:
    """True when the generation and every existing companion are read-only (0444-style)."""
    return all(not path.lstat().st_mode & _WRITE_BITS for path in (generation, *get_companion_paths(generation)))


@dataclass
class HeldWriter:
    """The store-wide writer lock, held by this process (or inherited from its parent)."""

    selector: Path
    layout: Layout
    generation: Path | None
    fingerprint: tuple[Any, ...] | None
    lifted: bool = False
    inherited: bool = False
    _fd: int = -1
    _connections: list[SQLiteConnection] = field(default_factory=list)
    _released: bool = False

    @property
    def data_dir(self) -> Path:
        return self.selector.parent

    @property
    def fd(self) -> int:
        """The locked descriptor; ``scripts.storage write`` passes it to its child."""
        return self._fd

    def track(self, connection: SQLiteConnection) -> None:
        """Close ``connection`` when the lock is released, if its owner has not."""
        self._connections.append(connection)


_held: dict[Path, HeldWriter] = {}
_held_lock = threading.Lock()


def _key(directory: Path) -> Path:
    return Path(os.path.realpath(directory))


def _lock_path(directory: Path) -> Path:
    return directory / WRITER_LOCK_NAME


def _open_lock(directory: Path) -> int:
    fd = os.open(_lock_path(directory), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise GenerationError("writer_lock_not_regular_file")
    return fd


def _current(directory: Path) -> HeldWriter | None:
    with _held_lock:
        held = _held.get(_key(directory))
    if held is not None:
        return held
    inherited = inherited_store_writer(directory)
    if inherited is None:
        return None
    fd, selector = inherited
    state = inspect_selector(selector)
    if state.layout not in ("selector", "legacy_file"):
        return None
    return HeldWriter(selector, state.layout, state.generation, None, inherited=True, _fd=fd)  # type: ignore[arg-type]


@contextlib.contextmanager
def writer_lock(
    selector: Path,
    *,
    lift: bool = False,
    allow_missing: bool = False,
    allow_selected_receipt_mismatch: bool = False,
) -> Iterator[HeldWriter]:
    """Hold the store-wide writer lock; resolve the selector only after it is held.

    The lock is never waited for: a busy lock is the refusal ``writer_lock_busy``.
    ``lift`` makes a held (read-only) generation writable for this holder and
    holds it again on release. Connections passed to ``HeldWriter.track`` are
    closed before the lock is released. An owner recovers interrupted publications
    before yielding. A verified restore can bypass a mismatched legacy selected
    receipt so it can select a verified target under the same lock.
    """
    selector = Path(os.path.abspath(selector))
    if selector.name != SELECTOR_NAME:
        # The lock binds the canonical selector; another link in the directory never carries it.
        raise GenerationError("selector_not_canonical")
    directory = selector.parent
    key = _key(directory)
    with _held_lock:
        if key in _held:
            raise GenerationError("writer_lock_busy", "already held by this process")
    inherited = inherited_store_writer(directory)
    fd = inherited[0] if inherited is not None else _open_lock(directory)
    try:
        if inherited is None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise GenerationError("writer_lock_busy") from None
        state = inspect_selector(selector)
        if state.layout == "invalid" or (state.layout == "missing" and not allow_missing):
            raise GenerationError(state.reason)
        if inherited is None:
            _recover_publication(selector, state, allow_selected_receipt_mismatch=allow_selected_receipt_mismatch)
        generation = state.generation
        held = HeldWriter(
            selector,
            state.layout,  # type: ignore[arg-type]
            generation,
            None if generation is None else fingerprint(generation),
            inherited=inherited is not None,
            _fd=fd,
        )
        if lift and generation is not None and inherited is None and is_held(generation):
            lift_database(generation)
            held.lifted = True
        with _held_lock:
            _held[key] = held
            register_store_writer(selector)
        try:
            yield held
        finally:
            with _held_lock:
                _held.pop(key, None)
                unregister_store_writer(selector)
            held._released = True
            errors: list[Exception] = []
            for connection in held._connections:
                try:
                    connection.close()
                except sqlite3.Error as error:
                    errors.append(error)
            if held.lifted and held.generation is not None:
                try:
                    hold_database(held.generation, strict=False)
                except OSError as error:
                    errors.append(error)
            if errors:
                raise ExceptionGroup("writer lock release", errors)
    finally:
        if inherited is None:
            os.close(fd)


@contextlib.contextmanager
def store_writer(path: str | os.PathLike[str]) -> Iterator[Path]:
    """Yield the file a writer may open for ``path``, under the writer lock when it is the store.

    The store (selector or pre-bootstrap live file) is resolved after the lock
    is held, and its held generation is lifted for the duration. Any other path
    (a fixture, a staged copy) is yielded unchanged with no lock. Naming a
    generation file directly is refused: a writer must go through the selector.
    """
    ref = store_kind(path)
    if ref.kind == "other":
        yield Path(path)
        return
    if ref.kind == "generation" or ref.selector is None or ref.lock_dir is None:
        raise GenerationError("generation_named_directly", "open the selector data/sources.db instead")
    current = _current(ref.lock_dir)
    if current is not None and current.inherited:
        if current.generation is None:
            raise GenerationError("selector_missing")
        yield current.generation
        return
    with writer_lock(ref.selector, lift=True) as held:
        assert held.generation is not None
        yield held.generation


def track_connection(path: str | os.PathLike[str], connection: SQLiteConnection) -> None:
    """Register a writable store connection so the lock's release closes it."""
    ref = store_kind(path)
    if ref.kind == "other" or ref.lock_dir is None:
        return
    held = _current(ref.lock_dir)
    if held is not None and not held.inherited:
        held.track(connection)


@dataclass
class ReaderPin:
    """One Sources generation for one lookup or request.

    Shared by every thread of the lookup and by both import names of
    ``scripts.wiki.sources_db`` (each has its own connection cache): the first
    reader fixes ``generation``, and every later one gets a connection to it.
    """

    generation: Path | None = None
    readers: dict[str, Any] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)


_reader_pin: contextvars.ContextVar[ReaderPin | None] = contextvars.ContextVar("sources_reader_pin", default=None)


@contextlib.contextmanager
def one_generation() -> Iterator[None]:
    """Read one generation throughout this block; a nested block keeps the outer pin.

    The pin is filled at the first read, so a missing store still fails there.
    Worker threads see it when they run in a copy of this context.
    """
    if _reader_pin.get() is not None:
        yield
        return
    token = _reader_pin.set(ReaderPin())
    try:
        yield
    finally:
        _reader_pin.reset(token)


def reader_pin() -> ReaderPin | None:
    return _reader_pin.get()


# A pinned snapshot keeps the WAL from being checkpointed past its read mark, so
# `data/sources.db-wal` grows for as long as one evidence session runs while the
# ULIF walk commits. The steady-state WAL is ~16 MB and the live file is 9.4 GB;
# 4 GiB is far above any honest session and well below the free-disk floor, so
# a stalled or runaway reader is stopped before it can fill the data volume.
# Decision: #8527 critique SHOULD 1, taken by the driver 2026-09-24.
WAL_CEILING_BYTES = 4 * 1024**3
WAL_CEILING_ENV = "LU_EVIDENCE_WAL_CEILING_BYTES"

# The walk needs room to commit and a checkpoint needs room to fold the WAL back;
# below 10 GiB free on the volume that holds sources.db the reader releases its
# snapshot rather than compete with the writer for the last of the disk.
# Decision: #8527 critique SHOULD 1, taken by the driver 2026-09-24.
FREE_DISK_FLOOR_BYTES = 10 * 1024**3
FREE_DISK_FLOOR_ENV = "LU_EVIDENCE_FREE_DISK_FLOOR_BYTES"


# Restore switches the selector to an already-present generation file and writes
# at most a small receipt and symlink, so rollback only needs a metadata margin.
RESTORE_MARGIN_BYTES = 1024**2
RESTORE_MARGIN_ENV = "LU_SOURCES_RESTORE_MARGIN_BYTES"


def _limit(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{env_name} must be a non-negative byte count, got {raw!r}")
    return value


def wal_ceiling_bytes() -> int:
    """Current WAL ceiling: the environment override or the recorded default."""
    return _limit(WAL_CEILING_ENV, WAL_CEILING_BYTES)


def free_disk_floor_bytes() -> int:
    """Current free-disk floor: the environment override or the recorded default."""
    return _limit(FREE_DISK_FLOOR_ENV, FREE_DISK_FLOOR_BYTES)


def restore_margin_bytes() -> int:
    """Current free-disk metadata margin required for restore."""
    return _limit(RESTORE_MARGIN_ENV, RESTORE_MARGIN_BYTES)


def required_free_bytes(generation_bytes: int) -> int:
    """A generation, plus the evidence readers' free-disk floor, plus room for a full WAL."""
    return generation_bytes + free_disk_floor_bytes() + wal_ceiling_bytes()


def require_free_space(directory: Path, generation_bytes: int) -> None:
    needed = required_free_bytes(generation_bytes)
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise GenerationError("insufficient_free_space", f"{free} bytes free, {needed} required")


def require_restore_space(directory: Path) -> None:
    needed = restore_margin_bytes()
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise GenerationError("insufficient_free_space", f"{free} bytes free, {needed} required")


def _fsync_path(path: Path, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | (os.O_DIRECTORY if directory else 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _open_candidate(path: Path) -> Iterator[int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise GenerationError("candidate_missing") from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise GenerationError("candidate_not_regular_file") from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise GenerationError("candidate_not_regular_file")
        yield fd
    finally:
        os.close(fd)


def _file_stamp(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _hash_held_fd(fd: int) -> tuple[str, int]:
    before = os.fstat(fd)
    if before.st_mode & _WRITE_BITS:
        raise GenerationError("candidate_not_held")
    digest = hashlib.sha256()
    total = 0
    while chunk := os.read(fd, 1 << 20):
        digest.update(chunk)
        total += len(chunk)
    after = os.fstat(fd)
    if total != before.st_size or _file_stamp(after) != _file_stamp(before) or after.st_ctime_ns != before.st_ctime_ns:
        raise GenerationError("candidate_changed_during_hash")
    return digest.hexdigest(), before.st_size


def _hash_held(path: Path) -> tuple[str, int]:
    """Hash a held regular file without following symlinks; refuse if writable or mutated mid-read."""
    with _open_candidate(path) as fd:
        return _hash_held_fd(fd)


def receipt_path(generation: Path) -> Path:
    return generation.with_name(generation.name + RECEIPT_SUFFIX)


def read_receipt(generation: Path) -> dict[str, Any] | None:
    target = receipt_path(generation)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise GenerationError("receipt_not_regular_file") from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GenerationError("receipt_not_regular_file")
        if info.st_size > _MAX_RECEIPT_BYTES:
            raise GenerationError("receipt_malformed")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_RECEIPT_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_RECEIPT_BYTES:
        raise GenerationError("receipt_malformed")
    try:
        text = raw.decode("utf-8")
        loaded = json_depth.loads(text, max_depth=512)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise GenerationError("receipt_malformed") from None
    if not isinstance(loaded, dict):
        raise GenerationError("receipt_malformed")
    return loaded


def _write_receipt(generation: Path, payload: dict[str, Any]) -> None:
    target = receipt_path(generation)
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
        raise
    _fsync_path(target.parent, directory=True)


def _ensure_generations_dir(selector: Path) -> Path:
    directory = selector.parent / GENERATIONS_DIRNAME
    try:
        directory.mkdir(mode=0o755)
        _fsync_path(selector.parent, directory=True)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise GenerationError("generations_dir_not_real_directory")
    return directory


def _header_journal_mode(path: Path) -> str | None:
    """Bytes 18-19 of the SQLite header: 2,2 is WAL; 1,1 is rollback/DELETE."""
    with _open_candidate(path) as fd:
        return _sqlite_header_mode(os.pread(fd, 20, 0))


def _sqlite_header_mode(header: bytes) -> str | None:
    if len(header) < 20 or header[:16] != b"SQLite format 3\x00":
        return None
    if header[18] == 2 and header[19] == 2:
        return "wal"
    if header[18] == 1 and header[19] == 1:
        return "delete"
    return "unknown"


def _inspect_companions(path: Path, *, sidecar_error: str) -> dict[str, os.stat_result]:
    companions: dict[str, os.stat_result] = {}
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise GenerationError(sidecar_error, suffix)
        companions[suffix] = info
    return companions


def _is_live_restore_target(selector: Path, layout: Layout) -> bool:
    """True when ``selector`` is the configured live store (or an existing selector with no root configured)."""
    try:
        live = live_store_path()
    except (OSError, RuntimeError, ValueError):
        return layout == "selector"
    return _key(selector.parent) == _key(live.parent) and selector.name == live.name


def _validate_restore_read_state(candidate: Path, *, live: bool) -> Literal["wal", "delete"]:
    """Validate SQLite header and companion files before restoring a generation.

    Rejects non-SQLite headers, non-regular sidecars, any rollback ``-journal``,
    and any non-empty ``-wal`` (unauthenticated frames visible to ``mode=ro``).
    DELETE generations must carry no sidecars; live WAL restores require held
    ``-shm`` and held empty ``-wal`` so read-only mounts (AGY) can open them.
    """
    journal = _header_journal_mode(candidate)
    if journal not in ("wal", "delete"):
        raise GenerationError("candidate_not_sqlite")
    companions = _inspect_companions(candidate, sidecar_error="restore_sidecar_not_regular_file")
    if "-journal" in companions:
        raise GenerationError("restore_journal_present")
    wal = companions.get("-wal")
    if wal is not None and wal.st_size > 0:
        raise GenerationError("restore_wal_not_empty", f"{wal.st_size} bytes")
    if journal == "delete":
        if "-wal" in companions or "-shm" in companions:
            raise GenerationError("restore_sidecars_unexpected", "DELETE generation must not carry -wal or -shm")
        return "delete"
    if live:
        shm = companions.get("-shm")
        if shm is None or wal is None or (shm.st_mode & _WRITE_BITS) or (wal.st_mode & _WRITE_BITS):
            raise GenerationError(
                "restore_wal_without_sidecars",
                "live WAL restore requires held -shm and empty -wal; use rebaseline --source to convert to DELETE",
            )
    return "wal"


def _normalize_expected_sha256(expect_sha256: str | None, *, mode: PublishMode) -> str | None:
    if expect_sha256 is None:
        return None
    if mode != "restore":
        raise GenerationError("expect_sha256_only_for_restore")
    if not isinstance(expect_sha256, str) or _SHA256_RE.fullmatch(expect_sha256) is None:
        raise GenerationError("invalid_expected_sha256")
    return expect_sha256.lower()


def _receipt_matches(
    receipt: dict[str, Any],
    generation_name_: str,
    digest: str,
    size_bytes: int,
    *,
    state: str,
) -> bool:
    return (
        receipt.get("schema") == RECEIPT_SCHEMA
        and receipt.get("generation") == generation_name_
        and receipt.get("state") == state
        and isinstance(receipt.get("sha256"), str)
        and receipt["sha256"] == digest
        and type(receipt.get("size_bytes")) is int
        and receipt["size_bytes"] == size_bytes
    )


def _verify_selected_legacy_receipt(previous: Path) -> None:
    """Verify and promote a legacy staged receipt for the selected generation."""
    try:
        receipt = read_receipt(previous)
    except GenerationError:
        raise GenerationError("selected_receipt_mismatch") from None
    if receipt is None or receipt.get("state") == "published":
        return
    if receipt.get("state") != "staged":
        raise GenerationError("selected_receipt_mismatch", f"unexpected state={receipt.get('state')!r}")
    try:
        _validate_restore_read_state(previous, live=False)
        prev_digest, prev_size = _hash_held(previous)
    except GenerationError:
        raise GenerationError("selected_receipt_mismatch") from None
    if not _receipt_matches(receipt, previous.name, prev_digest, prev_size, state="staged"):
        raise GenerationError("selected_receipt_mismatch")
    _write_receipt(previous, {**receipt, "state": "published"})


def _recover_publication(selector: Path, state: SelectorState, *, allow_selected_receipt_mismatch: bool) -> None:
    data = selector.parent
    directory = data / GENERATIONS_DIRNAME
    try:
        _fsync_path(data, directory=True)
        try:
            info = directory.lstat()
        except FileNotFoundError:
            info = None
        if info is not None:
            if not stat.S_ISDIR(info.st_mode):
                raise GenerationError("generations_dir_not_real_directory")
            _fsync_path(directory, directory=True)

        cleanup: list[tuple[Path, tuple[str, ...]]] = [(data, (".sources-staging.*", f".{selector.name}.*.link"))]
        if info is not None:
            cleanup.append((directory, (f".*{RECEIPT_SUFFIX}.*.tmp",)))
        for parent, patterns in cleanup:
            removed = False
            for path in parent.iterdir():
                if not any(path.match(pattern) for pattern in patterns):
                    continue
                size = path.lstat().st_size
                path.unlink()
                removed = True
                _LOG.warning("publication_recovery_removed %r (%d bytes)", path.name, size)
            if removed:
                _fsync_path(parent, directory=True)

        if state.layout == "selector" and state.generation is not None:
            try:
                _verify_selected_legacy_receipt(state.generation)
            except GenerationError as error:
                if error.reason != "selected_receipt_mismatch" or not allow_selected_receipt_mismatch:
                    raise
        if info is not None:
            for path in directory.iterdir():
                if path == state.generation or not is_generation_name(path.name):
                    continue
                try:
                    receipt = read_receipt(path)
                except GenerationError as error:
                    _LOG.warning("orphan_generation %s (%s)", path.name, error.reason)
                    continue
                if receipt is None or receipt.get("state") == "staged":
                    _LOG.warning("orphan_generation %s", path.name)
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error


def _ensure_restore_receipt(
    generation: Path,
    *,
    digest: str,
    size_bytes: int,
    previous: Path | None,
    stamp: datetime,
    expected_sha256: str | None,
    live: bool,
) -> None:
    """Keep a verified published receipt byte-identical; re-attest only when expected_sha256 matches."""
    malformed = False
    try:
        receipt = read_receipt(generation)
    except GenerationError as error:
        if error.reason == "receipt_not_regular_file":
            raise
        malformed = True
        receipt = None

    if not malformed and receipt is not None:
        if _receipt_matches(receipt, generation.name, digest, size_bytes, state="published"):
            if expected_sha256 is not None and expected_sha256 != digest:
                raise GenerationError("restore_expected_digest_mismatch")
            return
        if _receipt_matches(receipt, generation.name, digest, size_bytes, state="staged"):
            if expected_sha256 is not None and expected_sha256 != digest:
                raise GenerationError("restore_expected_digest_mismatch")
            _write_receipt(
                generation,
                {
                    **receipt,
                    "schema": RECEIPT_SCHEMA,
                    "generation": generation.name,
                    "sha256": digest,
                    "size_bytes": size_bytes,
                    "state": "published",
                },
            )
            return
        if expected_sha256 is None:
            raise GenerationError("restore_receipt_mismatch")
        if expected_sha256 != digest:
            raise GenerationError("restore_expected_digest_mismatch")
        prior_sha = receipt.get("sha256") if isinstance(receipt.get("sha256"), str) else None
        prior_prev = receipt.get("previous") if isinstance(receipt.get("previous"), str) else None
        prev_name = prior_prev if previous == generation else (None if previous is None else previous.name)
        _write_receipt(
            generation,
            {
                "schema": RECEIPT_SCHEMA,
                "generation": generation.name,
                "previous": prev_name,
                "sha256": digest,
                "size_bytes": size_bytes,
                "published_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "mode": "restore",
                "state": "published",
                "reattested_from_sha256": prior_sha,
            },
        )
        return

    if malformed:
        if expected_sha256 is None:
            raise GenerationError("restore_receipt_mismatch", "receipt is malformed")
        if expected_sha256 != digest:
            raise GenerationError("restore_expected_digest_mismatch")
        prev_name = None if previous is None or previous == generation else previous.name
        _write_receipt(
            generation,
            {
                "schema": RECEIPT_SCHEMA,
                "generation": generation.name,
                "previous": prev_name,
                "sha256": digest,
                "size_bytes": size_bytes,
                "published_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "mode": "restore",
                "state": "published",
                "reattested_from_sha256": None,
            },
        )
        return

    # Absent receipt (for example a fresh restic scratch restore).
    if expected_sha256 is not None and expected_sha256 != digest:
        raise GenerationError("restore_expected_digest_mismatch")
    if live and not generation.name.endswith(f"-{digest[:12]}.db"):
        raise GenerationError("restore_generation_name_hash_mismatch")
    prev_name = None if previous is None or previous == generation else previous.name
    _write_receipt(
        generation,
        {
            "schema": RECEIPT_SCHEMA,
            "generation": generation.name,
            "previous": prev_name,
            "sha256": digest,
            "size_bytes": size_bytes,
            "published_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "restore",
            "state": "published",
        },
    )


def _check_quick_integrity(connection: sqlite3.Connection) -> None:
    try:
        result = connection.execute("PRAGMA quick_check").fetchall()
    except sqlite3.Error as error:
        raise GenerationError("stage_integrity_check_failed") from error
    if result != [("ok",)]:
        raise GenerationError("stage_integrity_check_failed")


def _require_bound_seal(candidate: Path, fd: int, sealed: os.stat_result) -> None:
    try:
        current = candidate.lstat()
    except FileNotFoundError:
        raise GenerationError("stage_changed_after_seal") from None
    for info in (current, os.fstat(fd)):
        if _file_stamp(info) != _file_stamp(sealed) or info.st_ctime_ns != sealed.st_ctime_ns:
            raise GenerationError("stage_changed_after_seal")


def _prove_stage_quiescent(fd: int, sealed: os.stat_result) -> None:
    setlease = getattr(fcntl, "F_SETLEASE", None)
    if setlease is None:
        raise GenerationError("stage_quiescence_unprovable")
    try:
        fcntl.fcntl(fd, setlease, fcntl.F_RDLCK)
    except OSError as error:
        reason = "stage_writable_handle_open" if error.errno == errno.EAGAIN else "stage_quiescence_unprovable"
        raise GenerationError(reason) from error
    try:
        current = os.fstat(fd)
        if _file_stamp(current) != _file_stamp(sealed) or current.st_ctime_ns != sealed.st_ctime_ns:
            raise GenerationError("stage_changed_after_seal")
    finally:
        # The lease checks existing descriptors. Mode 0444 prevents new
        # writable opens by cooperating, unprivileged processes after release.
        fcntl.fcntl(fd, setlease, fcntl.F_UNLCK)


def _require_no_stage_sidecars(candidate: Path) -> None:
    if _inspect_companions(candidate, sidecar_error="candidate_sidecar_not_regular_file"):
        raise GenerationError("stage_sidecars_present")


def _seal_candidate(candidate: Path, fd: int, initial: os.stat_result) -> os.stat_result:
    """Checkpoint and validate a private SQLite file, then prove its held inode is quiescent."""
    if initial.st_nlink != 1:
        raise GenerationError("candidate_is_store_file", "candidate must have a single private link")
    _require_bound_seal(candidate, fd, initial)
    journal = _sqlite_header_mode(os.pread(fd, 20, 0))
    if journal not in ("wal", "delete"):
        raise GenerationError("candidate_not_sqlite")
    companions = _inspect_companions(candidate, sidecar_error="candidate_sidecar_not_regular_file")
    if "-journal" in companions:
        raise GenerationError("candidate_has_journal")
    if journal == "delete" and companions:
        raise GenerationError("stage_sidecars_present")
    if not initial.st_mode & stat.S_IWUSR:
        os.fchmod(fd, stat.S_IMODE(initial.st_mode) | stat.S_IWUSR)
    try:
        with contextlib.closing(
            sqlite3.connect(candidate.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0)
        ) as connection:
            # Initialize the pager so a WAL carried in from a closed writer is seen.
            connection.execute("PRAGMA schema_version").fetchone()
            busy, log, checkpointed = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy or log != checkpointed:
                raise GenerationError("stage_checkpoint_busy")
            if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise GenerationError("stage_not_delete")
            _check_quick_integrity(connection)
    except sqlite3.Error as error:
        raise GenerationError("stage_seal_failed", str(error)) from error

    _require_no_stage_sidecars(candidate)
    after_seal = os.fstat(fd)
    _require_bound_seal(candidate, fd, after_seal)
    os.fchmod(fd, 0o444)
    held = os.fstat(fd)
    if _file_stamp(held) != _file_stamp(after_seal):
        raise GenerationError("stage_changed_after_seal")
    _prove_stage_quiescent(fd, held)

    # Recheck the sealed bytes. SQLite's writable connection has closed and
    # another descriptor could have changed the file before the lease succeeded.
    _require_bound_seal(candidate, fd, held)
    if _sqlite_header_mode(os.pread(fd, 20, 0)) != "delete":
        raise GenerationError("stage_not_delete")
    _require_no_stage_sidecars(candidate)
    try:
        with contextlib.closing(open_readonly(candidate, timeout=0)) as connection:
            _check_quick_integrity(connection)
    except sqlite3.Error as error:
        raise GenerationError("stage_integrity_check_failed") from error
    _require_no_stage_sidecars(candidate)
    _require_bound_seal(candidate, fd, held)
    return held


def _switch_selector(selector: Path, name: str) -> None:
    temporary = selector.parent / f".{selector.name}.{secrets.token_hex(6)}.link"
    os.symlink(f"{GENERATIONS_DIRNAME}/{name}", temporary)
    try:
        os.replace(temporary, selector)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    try:
        _fsync_path(selector.parent, directory=True)
    except OSError as error:
        raise SelectorSwitchNotDurable() from error


@dataclass(frozen=True)
class Publication:
    generation: Path
    previous: Path | None
    sha256: str
    mode: PublishMode


def publish_generation(
    candidate: Path,
    held: HeldWriter,
    *,
    mode: PublishMode = "publish",
    now: datetime | None = None,
    expect_sha256: str | None = None,
) -> Publication:
    """Make ``candidate`` the selected generation, or refuse with ``GenerationError``.

    ``publish``: ``candidate`` is a complete, closed SQLite file on the store's
    filesystem, built from the current generation while ``held`` was held. It is
    held read-only before hashing, linked into the generation directory under a
    new name, and the staging name is removed before the selector moves.
    ``bootstrap``: the selector is still the legacy regular file, which becomes
    the first generation (maintenance window only). ``restore``: ``candidate`` is
    an existing generation file, restored under its own name after verifying its
    SQLite read state and receipt (preserving a verified ``published`` receipt
    byte-identical, and re-attesting a mismatch only when ``expect_sha256``
    matches the held file's digest). A live restore without a receipt verifies
    the digest prefix in the generation name before creating the receipt.

    Order: refuse on a changed or writable current generation and on low disk;
    hold read-only before hashing; fsync the generation and its directory; write
    or verify the final ``published`` receipt before replacing the selector;
    replace the selector with a temporary link through ``os.replace`` and fsync
    the data directory (the commit point).
    """
    expected_sha256 = _normalize_expected_sha256(expect_sha256, mode=mode)
    selector = held.selector
    with _held_lock:
        owns = _held.get(_key(held.data_dir)) is held
    if not owns or held._released or held.inherited:
        raise GenerationError("writer_lock_not_held")
    if held.lifted:
        raise GenerationError("publisher_lifted_generation")
    linked: Path | None = None
    stage_unlinked = False
    try:
        state = inspect_selector(selector)
        if state.layout == "invalid":
            raise GenerationError(state.reason)
        allowed = {"publish": ("selector",), "bootstrap": ("legacy_file",), "restore": ("selector", "missing")}[mode]
        if state.layout not in allowed:
            raise GenerationError("selector_is_regular_file" if state.layout == "legacy_file" else state.reason)
        previous = state.generation
        if previous is not None:
            if previous != held.generation or fingerprint(previous) != held.fingerprint:
                raise GenerationError("current_generation_changed")
            if not is_held(previous):
                raise GenerationError("current_generation_writable")
            if mode == "publish" and state.layout == "selector":
                _verify_selected_legacy_receipt(previous)

        candidate = Path(os.path.abspath(candidate))
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            raise GenerationError("candidate_missing") from None
        if not stat.S_ISREG(info.st_mode):
            raise GenerationError("candidate_not_regular_file")
        if info.st_dev != held.data_dir.stat().st_dev:
            raise GenerationError("candidate_on_other_filesystem")
        stamp = (now or datetime.now(UTC)).astimezone(UTC)

        directory = _ensure_generations_dir(selector)
        if mode == "restore":
            if candidate.parent != directory or not is_generation_name(candidate.name):
                raise GenerationError("restore_candidate_not_generation")
            require_restore_space(held.data_dir)
            live = _is_live_restore_target(selector, state.layout)
            journal = _validate_restore_read_state(candidate, live=live)
            generation = candidate
            hold_database(generation)
            digest, size_bytes = _hash_held(generation)
            if _validate_restore_read_state(generation, live=live) != journal:
                raise GenerationError("candidate_changed_during_hash")
            _fsync_path(generation)
            _fsync_path(directory, directory=True)
            _ensure_restore_receipt(
                generation,
                digest=digest,
                size_bytes=size_bytes,
                previous=previous,
                stamp=stamp,
                expected_sha256=expected_sha256,
                live=live,
            )
        else:
            if mode == "bootstrap":
                if candidate != selector:
                    raise GenerationError("bootstrap_candidate_not_selector")
                if _header_journal_mode(candidate) != "wal":
                    raise GenerationError("candidate_not_wal")
                if _inspect_companions(candidate, sidecar_error="candidate_sidecar_not_regular_file"):
                    raise GenerationError("store_in_use", "bootstrap requires a checkpointed file without sidecars")
            elif candidate.parent.resolve() == directory.resolve() or candidate == selector:
                raise GenerationError("candidate_is_store_file")

            with _open_candidate(candidate) as fd:
                sealed = _seal_candidate(candidate, fd, info) if mode == "publish" else info
                digest, size_bytes = _hash_held_fd(fd)
                require_free_space(held.data_dir, size_bytes)
                generation = directory / generation_name(digest, stamp)
                if os.path.lexists(receipt_path(generation)):
                    raise GenerationError("generation_name_taken")
                _require_no_stage_sidecars(candidate)
                _require_bound_seal(candidate, fd, sealed)
                try:
                    os.link(candidate, generation, follow_symlinks=False)
                except FileExistsError:
                    raise GenerationError("generation_name_taken") from None
                linked = generation
                if _file_stamp(generation.lstat()) != _file_stamp(sealed):
                    raise GenerationError("stage_changed_after_seal")
                _require_no_stage_sidecars(generation)
                os.fsync(fd)
            _fsync_path(directory, directory=True)
            if mode == "publish":
                if _file_stamp(candidate.lstat()) != _file_stamp(sealed):
                    raise GenerationError("stage_changed_after_seal")
                candidate.unlink()
                stage_unlinked = True
                _fsync_path(candidate.parent, directory=True)
            _write_receipt(
                generation,
                {
                    "schema": RECEIPT_SCHEMA,
                    "generation": generation.name,
                    "previous": None if previous is None or mode == "bootstrap" else previous.name,
                    "sha256": digest,
                    "size_bytes": size_bytes,
                    "published_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "mode": mode,
                    "state": "published",
                },
            )

        generation_fingerprint = fingerprint(generation)
        _switch_selector(selector, generation.name)
    except SelectorSwitchNotDurable:
        # Either selector may survive a crash. Both generations must stay intact.
        raise
    except (GenerationError, OSError) as error:
        if linked is not None:
            try:
                # The generation may now be the only link to the sealed bytes.
                # Restore the original name durably before considering that link disposable.
                if stage_unlinked:
                    os.link(linked, candidate, follow_symlinks=False)
                    _fsync_path(candidate.parent, directory=True)
                receipt_path(linked).unlink(missing_ok=True)
                linked.unlink()
                _fsync_path(linked.parent, directory=True)
            except OSError as rollback_error:
                raise GenerationError("publish_rollback_failed", linked.name) from rollback_error
        if isinstance(error, OSError):
            raise GenerationError("publish_failed_retryable", error.strerror or "") from error
        raise

    held.generation = generation
    held.fingerprint = generation_fingerprint
    held.layout = "selector"
    return Publication(generation, None if mode == "bootstrap" else previous, digest, mode)


def checkpoint_legacy_store(held: HeldWriter) -> None:
    """Fold the pre-bootstrap file's WAL into it; refuse while any other connection has it open.

    SQLite deletes the WAL and the shared-memory index when the last connection
    in WAL mode closes. A sidecar still present after this connection closes
    therefore means another process still has the store open, idle or not.
    """
    if held.layout != "legacy_file" or held.generation is None or held.lifted:
        raise GenerationError("bootstrap_requires_legacy_file")
    was_held = is_held(held.generation)
    if was_held:
        lift_database(held.generation)
    try:
        connection = sqlite3.connect(held.generation.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
        try:
            busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            connection.close()
    finally:
        if was_held:
            hold_database(held.generation, strict=False)
    if busy:
        raise GenerationError("store_in_use", "a reader or writer is still connected")
    if any(Path(f"{held.generation}{suffix}").exists() for suffix in ("-wal", "-shm")):
        raise GenerationError("store_in_use", "another connection still has the store open")
    held.fingerprint = fingerprint(held.generation)


def generation_status(selector: Path) -> dict[str, Any]:
    """Read-only summary for operators: selector state, selected generation, retained files."""
    state = inspect_selector(selector)
    directory = selector.parent / GENERATIONS_DIRNAME
    retained: list[dict[str, Any]] = []
    if directory.is_dir() and not directory.is_symlink():
        for path in sorted(directory.iterdir()):
            if is_generation_name(path.name):
                try:
                    receipt = read_receipt(path) or {}
                except GenerationError as error:
                    receipt = {"state": error.reason}
                retained.append(
                    {
                        "name": path.name,
                        "size_bytes": path.lstat().st_size,
                        "selected": state.generation is not None and path == state.generation,
                        "receipt_state": receipt.get("state"),
                        "previous": receipt.get("previous"),
                    }
                )
    return {
        "layout": state.layout,
        "reason": state.reason,
        "selected": None if state.generation is None else state.generation.name,
        "held": None if state.generation is None else is_held(state.generation),
        "generations": retained,
    }
