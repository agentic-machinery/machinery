"""Immutable-name generations behind the ``data/sources.db`` selector.

Layout: each generation is a read-only (``0444``) SQLite file under the real
directory ``data/sources-generations/``, named ``sources.<utc>-<sha12>.db``
(never reused), with a sibling ``<name>.receipt.json`` receipt. New
publications (``store_writer``, ``publish_generation(mode="publish")``,
``rebaseline_generation``) are sealed in ``DELETE`` journal mode with no
sidecars; legacy ``WAL`` generations from ``bootstrap`` remain readable and
restorable. ``data/sources.db`` is a relative symlink, the selector, whose text
is exactly ``sources-generations/<name>``. Openers follow the selector once at
open time and keep the generation they opened across later switches.

Writers: one non-blocking store-wide writer lock, ``data/.sources-writer.lock``
(``writer_lock``; busy raises ``writer_lock_busy``). For the Sources selector,
``store_writer`` acquires the lock, verifies the selected ``DELETE`` generation
and its ``published`` receipt, copies it to an exclusive private stage
(``.sources-staging.<16 hex>.db``) beside the selector, yields that stage, and
on normal exit closes tracked connections, seals to ``DELETE`` and ``0444`` with
an ``F_SETLEASE`` quiescence check, skips publication on a byte-identical no-op,
and otherwise checks post-growth headroom, links the stage into
``data/sources-generations/``, unlinks the stage, writes the ``published``
receipt, and atomically replaces the selector. Pre-switch exceptions discard the
stage and leave the selector unchanged; ``SelectorSwitchNotDurable`` keeps the
already-replaced selector and new generation. An inherited child
(``python -m lu_machinery.storage write``) receives the parent's bound stage and
never publishes. ``publish_generation`` (``publish``, ``bootstrap``,
``restore``) and ``rebaseline_generation`` require the same ``HeldWriter`` lock
and refuse if the current generation changed or is writable.
``lu_machinery.lib.readonly_sqlite`` refuses any writable open of the selector,
any generation, or the pre-bootstrap live file
(``selected_generation_immutable``), under any name, permitting writable opens
only on the lock holder's bound stage. A hard link that may be another name of
a store file (``store_kind`` ``alias``) is refused as ``store_alias``.

Store operations work against a selector path (``data/sources.db``) or a
``HeldWriter`` bound to one. The selector checks and ``live_store_path`` live in
``lu_machinery.storage.topology``; the lock and stage bookkeeping the write
guard reads lives in ``lu_machinery.lib.readonly_sqlite``.

Retention: publication itself never deletes a generation. After backup, prune
requires a completed snapshot with byte-identical readback for each removal.
Every selector switch first records, in
``data/sources-generations/.last-switch.json``, the generation it displaces,
bound to the new selector link's identity, with the previously committed
answer as ``prior``. ``plan_prune`` (read-only apart from momentary write-lease
probes) gives every present generation and ``.<name>.pruning`` quarantine one
keep or remove row with reason codes, classifying each name together with its
quarantine, and hashes the whole plan; it refuses when no record proves what
the last switch displaced. ``apply_prune``, invoked through
``storage prune --apply --expect-plan <hash>``, re-derives the plan under the
writer lock, refuses ``prune_plan_changed`` if the hash differs, and removes
only the planned rows: a verified duplicate quarantine under a write lease,
and a generation by hashing it, holding write leases on it and its sidecars,
writing a ``pruned`` tombstone receipt, renaming it to ``.<name>.pruning``,
re-checking the leases and unlinking it. Owner lock recovery renames an
ordinary interrupted quarantine back to its vacant name.
``pin_generation``/``unpin_generation`` write and remove ``<name>.pin.json``
under the same lock. The state table and reason codes are in
``agents_extensions/shared/rules/storage-topology.md``.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import ProductRootError, product_root
from lu_machinery.lib.readonly_sqlite import (
    ENV_STORE_WRITER_FD,
    ENV_STORE_WRITER_SELECTOR,
    ENV_STORE_WRITER_STAGING,
    ENV_STORE_WRITER_STAGING_ID,
    STORE_WRITER_LOCK_NAME,
    SQLiteConnection,
    corpus_database_name,
    inherited_store_writer,
    open_readonly,
    register_store_writer,
    unregister_store_writer,
    writable_store_refusal,
)
from lu_machinery.storage.generation_backups import GenerationBackups
from lu_machinery.storage.topology import (
    ENV_SOURCES_DB,
    GENERATIONS_DIRNAME,
    SELECTOR_NAME,
    STAGING_NAME_PREFIX,
    STORE_FILES,
    Layout,
    SelectorState,
    StoreKind,
    StoreRef,
    inspect_selector,
    is_generation_name,
    is_network_filesystem_path,
    is_stage_name,
    live_store_path,
    store_kind,
)
from lu_machinery.storage.wal_permissions import get_companion_paths, hold_database, lift_database

__all__ = [
    "ENV_WRITER_FD",
    "ENV_WRITER_SELECTOR",
    "ENV_WRITER_STAGING",
    "ENV_WRITER_STAGING_ID",
    "GENERATIONS_DIRNAME",
    "SELECTION_VERIFY_SCHEMA",
    "SELECTOR_NAME",
    "STAGE_GROWTH_BYTES",
    "STAGE_GROWTH_ENV",
    "GenerationError",
    "HeldWriter",
    "Layout",
    "Publication",
    "SelectionVerification",
    "SelectorState",
    "SelectorSwitchNotDurable",
    "StoreKind",
    "StoreRef",
    "apply_prune",
    "inspect_selector",
    "is_generation_name",
    "is_stage_name",
    "live_store_path",
    "one_generation",
    "pin_generation",
    "plan_prune",
    "publish_generation",
    "reader_pin",
    "rebaseline_generation",
    "require_copy_space",
    "require_headroom_after_growth",
    "stage_growth_bytes",
    "store_kind",
    "store_writer",
    "unpin_generation",
    "verify_selection",
    "verify_selection_hash",
    "writable_open_refusal",
    "writer_lock",
]

# The write guard in lu_machinery.lib.readonly_sqlite owns the check; this is its name here.
writable_open_refusal = writable_store_refusal

WRITER_LOCK_NAME = STORE_WRITER_LOCK_NAME
RECEIPT_SUFFIX = ".receipt.json"
RECEIPT_SCHEMA = "sources-generation.receipt.v1"
PIN_SUFFIX = ".pin.json"
PIN_SCHEMA = "sources-generation.pin.v1"
LAST_SWITCH_NAME = ".last-switch.json"
# ``prune --apply`` renames a generation to ``.<name>.pruning`` just before unlinking it.
QUARANTINE_SUFFIX = ".pruning"
LAST_SWITCH_SCHEMA = "sources-generation.last-switch.v1"
PRUNE_PLAN_SCHEMA = "sources-generation.prune-plan.v1"
PRUNE_RESULT_SCHEMA = "sources-generation.prune-result.v1"
SELECTION_VERIFY_SCHEMA = "sources-generation.selection-verify.v1"
# Rollback comes from a verified backup. The selection always stays local.
DEFAULT_KEEP_NEWEST = 1
# A process started by ``python -m lu_machinery.storage write`` inherits the
# parent's locked descriptor, selector and bound stage path/inode.
ENV_WRITER_FD = ENV_STORE_WRITER_FD
ENV_WRITER_SELECTOR = ENV_STORE_WRITER_SELECTOR
ENV_WRITER_STAGING = ENV_STORE_WRITER_STAGING
ENV_WRITER_STAGING_ID = ENV_STORE_WRITER_STAGING_ID
ENV_REBASELINE_CANDIDATE = "LU_SOURCES_CANDIDATE"

_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_MAX_RECEIPT_BYTES = 1024 * 1024
_LOG = logging.getLogger(__name__)

PublishMode = Literal["publish", "bootstrap", "restore", "rebaseline"]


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
    stage: Path | None = None
    stage_id: tuple[int, int] | None = None
    inherited: bool = False
    _fd: int = -1
    _connections: list[SQLiteConnection] = field(default_factory=list)
    _released: bool = False

    @property
    def data_dir(self) -> Path:
        return self.selector.parent

    @property
    def fd(self) -> int:
        """The locked descriptor; ``lu_machinery.storage write`` passes it to its child."""
        return self._fd

    def track(self, connection: SQLiteConnection) -> None:
        """Close ``connection`` before sealing or when the lock is released."""
        self._connections.append(connection)

    def close_tracked_connections(self) -> None:
        """Close every tracked connection and clear the list."""
        connections = list(self._connections)
        self._connections.clear()
        errors: list[Exception] = []
        for connection in connections:
            try:
                connection.close()
            except sqlite3.Error as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup("writer lock release", errors)

    def bind_stage(self, stage: Path, stage_id: tuple[int, int]) -> None:
        """Bind an active staging copy to this lock holder."""
        with _held_lock:
            self.stage = stage
            self.stage_id = stage_id
            if not self._released:
                register_store_writer(self.selector, stage=stage, stage_id=stage_id)

    def clear_stage(self) -> None:
        """Unbind any active staging copy from this lock holder."""
        with _held_lock:
            self.stage = None
            self.stage_id = None
            if not self._released:
                register_store_writer(self.selector, stage=None, stage_id=None)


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
    state = inspect_selector(inherited.selector)
    if state.layout not in ("selector", "legacy_file"):
        return None
    return HeldWriter(
        inherited.selector,
        state.layout,  # type: ignore[arg-type]
        state.generation,
        None,
        stage=inherited.stage,
        stage_id=inherited.stage_id,
        inherited=True,
        _fd=inherited.fd,
    )


@contextlib.contextmanager
def writer_lock(
    selector: Path,
    *,
    allow_missing: bool = False,
    allow_selected_receipt_mismatch: bool = False,
) -> Iterator[HeldWriter]:
    """Hold the store-wide writer lock; resolve the selector only after it is held.

    The lock is never waited for: a busy lock is the refusal ``writer_lock_busy``.
    The selected generation is never lifted in place. Connections passed to
    ``HeldWriter.track`` are closed before sealing or on release. An owner
    recovers interrupted publications before yielding. A verified restore or
    rebaseline can bypass a mismatched legacy selected receipt so it can select
    a verified target under the same lock.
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
    fd = inherited.fd if inherited is not None else _open_lock(directory)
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
            stage=None if inherited is None else inherited.stage,
            stage_id=None if inherited is None else inherited.stage_id,
            inherited=inherited is not None,
            _fd=fd,
        )
        with _held_lock:
            _held[key] = held
            register_store_writer(selector, stage=held.stage, stage_id=held.stage_id)
        try:
            yield held
        finally:
            with _held_lock:
                _held.pop(key, None)
                unregister_store_writer(selector)
            held._released = True
            held.close_tracked_connections()
    finally:
        if inherited is None:
            os.close(fd)


def _discard_stage(stage: Path) -> None:
    """Remove a private staging file and any SQLite sidecars on a best-effort basis."""
    removed = False
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = Path(f"{stage}{suffix}")
        try:
            target.unlink()
            removed = True
        except FileNotFoundError:
            continue
    if removed:
        with contextlib.suppress(OSError):
            _fsync_path(stage.parent, directory=True)


def _resolve_active_selector(selector: Path | None = None) -> Path:
    if selector is not None:
        return Path(os.path.abspath(os.fspath(selector)))
    override = os.environ.get(ENV_SOURCES_DB)
    resolved = Path(override).expanduser() if override else live_store_path()
    if not resolved.is_absolute():
        # The Sources unit starts in the product checkout.
        resolved = product_root() / resolved
    return resolved


@dataclass(frozen=True)
class SelectionVerification:
    """Typed, path-free, alert-ready result of checking the selected generation against its receipt."""

    ok: bool
    alert: bool
    reason: str
    generation: str | None = None
    expected_sha256: str | None = None
    actual_sha256: str | None = None
    expected_size_bytes: int | None = None
    actual_size_bytes: int | None = None
    hash_checked: bool = False
    checked_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SELECTION_VERIFY_SCHEMA,
            "ok": self.ok,
            "alert": self.alert,
            "reason": self.reason,
            "generation": self.generation,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "expected_size_bytes": self.expected_size_bytes,
            "actual_size_bytes": self.actual_size_bytes,
            "hash_checked": self.hash_checked,
            "checked_at": self.checked_at,
        }


def verify_selection() -> None:
    """Check the active selector and its receipt without SQLite opens, locks, or hashing."""
    try:
        selector = _resolve_active_selector()
        state = inspect_selector(selector)
        if state.layout != "selector" or state.generation is None:
            raise GenerationError(state.reason)
        if is_network_filesystem_path(state.generation):
            raise GenerationError("selection_unknown")
        _verify_selected_generation(state.generation)
    except GenerationError:
        raise
    except (OSError, ProductRootError, RuntimeError, UnicodeError):
        raise GenerationError("selection_unknown") from None


def _read_valid_selected_receipt(selected: Path) -> tuple[str, int]:
    """Read and validate the selected generation's published receipt without comparing file size."""
    try:
        receipt = read_receipt(selected)
    except GenerationError:
        raise GenerationError("selected_receipt_mismatch") from None
    if (
        receipt is None
        or receipt.get("schema") != RECEIPT_SCHEMA
        or receipt.get("generation") != selected.name
        or receipt.get("state") != "published"
        or not isinstance(receipt.get("sha256"), str)
        or _SHA256_RE.fullmatch(receipt["sha256"]) is None
        or type(receipt.get("size_bytes")) is not int
    ):
        raise GenerationError("selected_receipt_mismatch")
    return receipt["sha256"].lower(), receipt["size_bytes"]


def _verify_selected_fd(selected: Path, fd: int) -> tuple[str, int, os.stat_result]:
    """Validate an open selected generation descriptor's mode, header, sidecars, and published receipt."""
    before = os.fstat(fd)
    if (before.st_mode & _WRITE_BITS) or not is_held(selected):
        raise GenerationError("current_generation_writable")
    journal = _sqlite_header_mode(os.pread(fd, 20, 0))
    if journal == "wal":
        raise GenerationError("selected_generation_legacy_wal")
    if journal != "delete":
        raise GenerationError("candidate_not_sqlite")
    if _inspect_companions(selected, sidecar_error="selected_sidecar_not_regular_file"):
        raise GenerationError("selected_sidecars_present")
    expected_sha256, expected_size = _read_valid_selected_receipt(selected)
    return expected_sha256, expected_size, before


def verify_selection_hash(selector: Path | None = None) -> SelectionVerification:
    """Verify the selected generation's mode, header, sidecars, receipt, and full SHA-256.

    Read-only: takes no locks and opens no SQLite connection. Returns a typed,
    path-free ``SelectionVerification`` with ``alert=True`` on any mismatch or
    unhealthy selection state.
    """
    checked_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def fail(
        reason: str,
        *,
        generation: str | None = None,
        expected_sha256: str | None = None,
        actual_sha256: str | None = None,
        expected_size_bytes: int | None = None,
        actual_size_bytes: int | None = None,
        hash_checked: bool = False,
    ) -> SelectionVerification:
        return SelectionVerification(
            ok=False,
            alert=True,
            reason=reason,
            generation=generation,
            expected_sha256=expected_sha256,
            actual_sha256=actual_sha256,
            expected_size_bytes=expected_size_bytes,
            actual_size_bytes=actual_size_bytes,
            hash_checked=hash_checked,
            checked_at=checked_at,
        )

    generation_name_: str | None = None
    expected_sha256: str | None = None
    expected_size_bytes: int | None = None
    actual_size_bytes: int | None = None
    try:
        resolved = _resolve_active_selector(selector)
        state = inspect_selector(resolved)
        if state.layout != "selector" or state.generation is None:
            return fail(state.reason)
        selected = state.generation
        generation_name_ = selected.name
        if is_network_filesystem_path(selected):
            return fail("selection_unknown", generation=generation_name_)
        with _open_candidate(selected) as fd:
            actual_size_bytes = os.fstat(fd).st_size
            expected_sha256, expected_size_bytes, before = _verify_selected_fd(selected, fd)
            actual_size_bytes = before.st_size
            if expected_size_bytes != actual_size_bytes:
                return fail(
                    "selected_receipt_mismatch",
                    generation=generation_name_,
                    expected_sha256=expected_sha256,
                    expected_size_bytes=expected_size_bytes,
                    actual_size_bytes=actual_size_bytes,
                )
            actual_sha256, hashed_size = _hash_held_fd(fd)
            try:
                current = selected.lstat()
            except FileNotFoundError:
                return fail(
                    "candidate_changed_during_hash",
                    generation=generation_name_,
                    expected_sha256=expected_sha256,
                    expected_size_bytes=expected_size_bytes,
                    actual_size_bytes=hashed_size,
                )
            if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
                return fail(
                    "candidate_changed_during_hash",
                    generation=generation_name_,
                    expected_sha256=expected_sha256,
                    expected_size_bytes=expected_size_bytes,
                    actual_size_bytes=hashed_size,
                )
            if actual_sha256 != expected_sha256 or hashed_size != expected_size_bytes:
                return fail(
                    "selected_hash_mismatch",
                    generation=generation_name_,
                    expected_sha256=expected_sha256,
                    actual_sha256=actual_sha256,
                    expected_size_bytes=expected_size_bytes,
                    actual_size_bytes=hashed_size,
                    hash_checked=True,
                )
            return SelectionVerification(
                ok=True,
                alert=False,
                reason="ok",
                generation=generation_name_,
                expected_sha256=expected_sha256,
                actual_sha256=actual_sha256,
                expected_size_bytes=expected_size_bytes,
                actual_size_bytes=hashed_size,
                hash_checked=True,
                checked_at=checked_at,
            )
    except GenerationError as error:
        return fail(
            error.reason,
            generation=generation_name_,
            expected_sha256=expected_sha256,
            expected_size_bytes=expected_size_bytes,
            actual_size_bytes=actual_size_bytes,
        )
    except (OSError, ProductRootError, RuntimeError, UnicodeError):
        return fail(
            "selection_unknown",
            generation=generation_name_,
            expected_sha256=expected_sha256,
            expected_size_bytes=expected_size_bytes,
            actual_size_bytes=actual_size_bytes,
        )


def _verify_selected_generation(selected: Path) -> tuple[str, int]:
    """Require a held DELETE selected generation with no sidecars and a valid published receipt."""
    with _open_candidate(selected) as fd:
        expected_sha256, expected_size, before = _verify_selected_fd(selected, fd)
    if expected_size != before.st_size:
        raise GenerationError("selected_receipt_mismatch")
    return expected_sha256, expected_size


def _create_stage_copy(
    source: Path,
    data_dir: Path,
    *,
    expected_sha256: str,
    expected_size: int | None,
    mismatch_reason: str,
) -> tuple[Path, tuple[int, int], bytes]:
    """Preallocate and copy ``source`` to an exclusive stage while verifying its SHA-256."""
    with _open_candidate(source) as src_fd:
        src_stat = os.fstat(src_fd)
        src_size = src_stat.st_size
        if expected_size is not None and src_size != expected_size:
            raise GenerationError(mismatch_reason)
        require_copy_space(data_dir, src_size)
        stage = data_dir / f"{STAGING_NAME_PREFIX}{secrets.token_hex(8)}.db"
        try:
            try:
                with stage.open("xb") as dst:
                    dst_fd = dst.fileno()
                    if src_size > 0:
                        os.posix_fallocate(dst_fd, 0, src_size)
                    digest = hashlib.sha256()
                    copied = 0
                    header = bytearray()
                    while chunk := os.read(src_fd, 1 << 20):
                        if len(header) < 20:
                            header.extend(chunk[: 20 - len(header)])
                        digest.update(chunk)
                        view = memoryview(chunk)
                        while view:
                            written = os.write(dst_fd, view)
                            if written <= 0:
                                raise OSError(errno.EIO, "short write during stage copy")
                            view = view[written:]
                        copied += len(chunk)
                    stage_stat = os.fstat(dst_fd)
            except OSError as error:
                raise GenerationError("stage_copy_failed", error.strerror or "") from error
            after_src = os.fstat(src_fd)
            if (
                copied != src_size
                or _file_stamp(after_src) != _file_stamp(src_stat)
                or after_src.st_ctime_ns != src_stat.st_ctime_ns
            ):
                raise GenerationError(mismatch_reason, "source changed during copy")
            if digest.hexdigest() != expected_sha256:
                raise GenerationError(mismatch_reason)
            if len(header) < 20 or header[:16] != b"SQLite format 3\x00":
                raise GenerationError("candidate_not_sqlite")
            return stage, (stage_stat.st_dev, stage_stat.st_ino), bytes(header[18:20])
        except BaseException:
            _discard_stage(stage)
            raise


@contextlib.contextmanager
def _stage_session(selector: Path) -> Iterator[HeldWriter]:
    """Run one staged write session: copy, yield stage, close connections, seal and publish."""
    with writer_lock(selector) as held:
        if held.layout == "legacy_file":
            raise GenerationError("selector_is_regular_file")
        if held.generation is None:
            raise GenerationError("selector_missing")
        expected_sha256, expected_size = _verify_selected_generation(held.generation)
        stage, stage_id, initial_header_mode_bytes = _create_stage_copy(
            held.generation,
            held.data_dir,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            mismatch_reason="selected_receipt_mismatch",
        )
        held.bind_stage(stage, stage_id)
        committed = False
        try:
            yield held
        except BaseException:
            held.clear_stage()
            try:
                held.close_tracked_connections()
            except Exception as close_error:
                _LOG.warning("stage_session_close_failed: %s", close_error)
            _discard_stage(stage)
            raise
        try:
            held.close_tracked_connections()
            held.clear_stage()
            publication = _publish_session_stage(
                stage,
                held,
                stage_id=stage_id,
                initial_header_mode_bytes=initial_header_mode_bytes,
                verified_input_sha256=expected_sha256,
            )
            committed = publication is not None
        except SelectorSwitchNotDurable:
            committed = True
            raise
        finally:
            held.clear_stage()
            if not committed:
                _discard_stage(stage)


@contextlib.contextmanager
def store_writer(path: str | os.PathLike[str]) -> Iterator[Path]:
    """Yield the file a writer may open for ``path``, staging writes when it is the store.

    When ``path`` names the Sources selector, this acquires the writer lock,
    copies the verified DELETE generation to an exclusive private stage, yields
    that stage, and on normal exit closes tracked connections, seals, checks
    for no-op and headroom, and publishes a new generation. Any pre-switch
    exception discards the stage; ``SelectorSwitchNotDurable`` keeps the
    replaced selector and new generation. An inherited child receives the
    parent's stage and never publishes. Naming a generation, stage, or
    pre-bootstrap regular file is refused, under any name: a hard link that
    may be another name of a store file is ``store_alias``. Any other path (a
    fixture or external build) is yielded unchanged with no lock.
    """
    ref = store_kind(path)
    if ref.kind == "other":
        yield Path(path)
        return
    if ref.kind == "alias":
        raise GenerationError("store_alias", "a hard-linked file may be another name of a published generation")
    if ref.kind == "stage":
        raise GenerationError("stage_named_directly", "open the selector data/sources.db instead")
    if ref.kind == "generation" or ref.selector is None or ref.lock_dir is None:
        raise GenerationError("generation_named_directly", "open the selector data/sources.db instead")
    current = _current(ref.lock_dir)
    if current is not None and current.inherited:
        if current.stage is None:
            raise GenerationError("stage_missing")
        yield current.stage
        return
    with _stage_session(ref.selector) as held:
        assert held.stage is not None
        yield held.stage


def track_connection(path: str | os.PathLike[str], connection: SQLiteConnection) -> None:
    """Register a writable store connection so sealing or lock release closes it."""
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

# Copy admission requires room for the copy, the free-disk floor, and stage
# growth headroom (default 4 GiB, matching the former WAL ceiling).
STAGE_GROWTH_BYTES = 4 * 1024**3
STAGE_GROWTH_ENV = "LU_SOURCES_STAGE_GROWTH_BYTES"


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


def stage_growth_bytes() -> int:
    """Current growth headroom required before copying a stage."""
    return _limit(STAGE_GROWTH_ENV, STAGE_GROWTH_BYTES)


def required_free_bytes(generation_bytes: int) -> int:
    """A generation, plus the evidence readers' free-disk floor, plus room for a full WAL."""
    return generation_bytes + free_disk_floor_bytes() + wal_ceiling_bytes()


def require_free_space(directory: Path, generation_bytes: int) -> None:
    needed = required_free_bytes(generation_bytes)
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise GenerationError("insufficient_free_space", f"{free} bytes free, {needed} required")


def require_copy_space(directory: Path, source_bytes: int) -> None:
    """Require source size + free-disk floor + stage growth headroom before copying."""
    needed = source_bytes + free_disk_floor_bytes() + stage_growth_bytes()
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise GenerationError("insufficient_free_space", f"{free} bytes free, {needed} required")


def require_headroom_after_growth(directory: Path) -> None:
    """Require at least the free-disk floor after the stage has already been written."""
    needed = free_disk_floor_bytes()
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise GenerationError("insufficient_headroom_after_growth", f"{free} bytes free, {needed} required")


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
    return _read_json_file(receipt_path(generation), kind="receipt")


def _read_json_file(target: Path, *, kind: str) -> dict[str, Any] | None:
    """Read a bounded JSON object without following a symlink; ``None`` when absent."""
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise GenerationError(f"{kind}_not_regular_file") from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GenerationError(f"{kind}_not_regular_file")
        if info.st_size > _MAX_RECEIPT_BYTES:
            raise GenerationError(f"{kind}_malformed")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_RECEIPT_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_RECEIPT_BYTES:
        raise GenerationError(f"{kind}_malformed")
    try:
        text = raw.decode("utf-8")
        loaded = json_depth.loads(text, max_depth=512)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise GenerationError(f"{kind}_malformed") from None
    if not isinstance(loaded, dict):
        raise GenerationError(f"{kind}_malformed")
    return loaded


def _write_receipt(generation: Path, payload: dict[str, Any]) -> None:
    _write_json_atomic(receipt_path(generation), payload)


def _write_json_atomic(target: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` beside ``target`` under a dot temporary name, fsync, replace, fsync the directory."""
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
            cleanup.append(
                (directory, (f".*{RECEIPT_SUFFIX}.*.tmp", f".*{PIN_SUFFIX}.*.tmp", f".{LAST_SWITCH_NAME}.*.tmp"))
            )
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

        if info is not None:
            # A prune interrupted between its rename and unlink: give the file its name back.
            _recover_quarantines(directory)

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
    if not hasattr(fcntl, "F_SETLEASE"):
        raise GenerationError("stage_quiescence_unprovable")
    # Route this private descriptor's lease notification to the calling thread.
    # A standard signal remains pending even if Linux cannot allocate siginfo.
    notification = signal.SIGURG
    if signal.getsignal(notification) not in (signal.SIG_DFL, signal.SIG_IGN):
        raise GenerationError("stage_quiescence_unprovable")
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {notification})
    try:
        if notification in previous_mask:
            raise GenerationError("stage_quiescence_unprovable")
        owner = struct.pack("ii", fcntl.F_OWNER_TID, threading.get_native_id())
        try:
            fcntl.fcntl(fd, fcntl.F_SETOWN_EX, owner)
            fcntl.fcntl(fd, fcntl.F_SETSIG, notification)
        except OSError as error:
            raise GenerationError("stage_quiescence_unprovable") from error
        try:
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        except OSError as error:
            reason = "stage_writable_handle_open" if error.errno == errno.EAGAIN else "stage_quiescence_unprovable"
            raise GenerationError(reason) from error
        try:
            current = os.fstat(fd)
            if _file_stamp(current) != _file_stamp(sealed) or current.st_ctime_ns != sealed.st_ctime_ns:
                raise GenerationError("stage_changed_after_seal")
        finally:
            # Mode 0444 prevents new writable opens by cooperating processes
            # after release. Check for a break only after closing the lease window.
            try:
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
            except OSError as error:
                # The kernel can expire a broken lease before we release it.
                if notification not in signal.sigpending():
                    raise GenerationError("stage_quiescence_unprovable") from error
        if notification in signal.sigpending():
            raise GenerationError("stage_writable_handle_open")
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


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


def _selector_identity(info: os.stat_result) -> list[int]:
    """The selector link's identity: a rename keeps device, inode and mtime; every new link gets its own."""
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


def _switch_selector(selector: Path, name: str, *, displaced: Path | None) -> None:
    """Record the generation this switch displaces, bound to the new link's identity, then replace the selector.

    The record names the new link by device, inode and mtime,
    which ``os.replace`` keeps, so a switch made any other way (an older
    tool, a hand edit) leaves no record matching the live link and prune
    refuses instead of guessing. ``prior`` carries the committed answer that
    matched the live link, so a crash between the record and the replace
    still resolves. Re-selecting the selected generation carries the
    committed answer forward; when none is provable no record is written and
    prune refuses until the next switch. ``displaced`` is ``None`` when no
    generation was selected (bootstrap, a restore onto a missing selector).
    A failed replace puts the previous record back.
    """
    directory = selector.parent / GENERATIONS_DIRNAME
    record = directory / LAST_SWITCH_NAME
    temporary = selector.parent / f".{selector.name}.{secrets.token_hex(6)}.link"
    os.symlink(f"{GENERATIONS_DIRNAME}/{name}", temporary)
    old: dict[str, Any] | None = None
    written = False
    try:
        with contextlib.suppress(GenerationError):
            old = _read_json_file(record, kind="last_switch")
        committed: dict[str, Any] | None = None
        if displaced is not None:
            with contextlib.suppress(GenerationError, OSError):
                # A malformed or unresolvable record leaves prior unknown (null).
                committed = _resolve_last_switch(directory, selector, displaced.name)
        if displaced is not None and displaced.name == name:
            payload = None if committed is None else {**committed, "selected": name}
        else:
            payload = {"selected": name, "displaced": None if displaced is None else displaced.name}
        if payload is not None:
            _write_json_atomic(
                record,
                {
                    "schema": LAST_SWITCH_SCHEMA,
                    **payload,
                    "selector_identity": _selector_identity(temporary.lstat()),
                    "prior": committed,
                    "switched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
            written = True
        os.replace(temporary, selector)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        if written:
            # The switch did not happen: put the previous record back (a malformed one is not restored).
            with contextlib.suppress(OSError):
                if old is None:
                    record.unlink()
                else:
                    _write_json_atomic(record, old)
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


def _assert_owns_lock(held: HeldWriter) -> None:
    with _held_lock:
        owns = _held.get(_key(held.data_dir)) is held
    if not owns or held._released or held.inherited:
        raise GenerationError("writer_lock_not_held")


def _commit_sealed_candidate(
    candidate: Path,
    fd: int,
    sealed: os.stat_result,
    *,
    digest: str,
    size_bytes: int,
    held: HeldWriter,
    directory: Path,
    previous: Path | None,
    stamp: datetime,
    mode: Literal["publish", "bootstrap", "rebaseline"],
    preserve_candidate_on_failure: bool,
    extra_receipt_fields: dict[str, Any] | None = None,
) -> Publication:
    """Link an already-sealed, hashed candidate into generations, write its final receipt and switch."""
    selector = held.selector
    linked: Path | None = None
    stage_unlinked = False
    try:
        if mode == "bootstrap":
            require_free_space(held.data_dir, size_bytes)
        else:
            require_headroom_after_growth(held.data_dir)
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
        if mode in ("publish", "rebaseline"):
            if _file_stamp(candidate.lstat()) != _file_stamp(sealed):
                raise GenerationError("stage_changed_after_seal")
            candidate.unlink()
            stage_unlinked = True
            _fsync_path(candidate.parent, directory=True)
        payload: dict[str, Any] = {
            "schema": RECEIPT_SCHEMA,
            "generation": generation.name,
            "previous": None if previous is None or mode == "bootstrap" else previous.name,
            "sha256": digest,
            "size_bytes": size_bytes,
            "published_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": mode,
            "state": "published",
        }
        if extra_receipt_fields:
            payload.update(extra_receipt_fields)
        _write_receipt(generation, payload)
        generation_fingerprint = fingerprint(generation)
        _switch_selector(selector, generation.name, displaced=None if mode == "bootstrap" else previous)
    except SelectorSwitchNotDurable:
        # Either selector may survive a crash. Both generations must stay intact.
        raise
    except (GenerationError, OSError) as error:
        if linked is not None:
            try:
                if preserve_candidate_on_failure and stage_unlinked:
                    # The generation may now be the only link to the sealed bytes.
                    # Restore the original name durably before considering that link disposable.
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


def _publish_session_stage(
    stage: Path,
    held: HeldWriter,
    *,
    stage_id: tuple[int, int],
    initial_header_mode_bytes: bytes,
    verified_input_sha256: str,
    now: datetime | None = None,
) -> Publication | None:
    """Seal and publish a session's private stage, or return ``None`` on a byte-identical no-op."""
    _assert_owns_lock(held)
    selector = held.selector
    state = inspect_selector(selector)
    if state.layout != "selector" or state.generation is None:
        raise GenerationError(state.reason)
    previous = state.generation
    if previous != held.generation or fingerprint(previous) != held.fingerprint:
        raise GenerationError("current_generation_changed")
    if not is_held(previous):
        raise GenerationError("current_generation_writable")
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    directory = _ensure_generations_dir(selector)
    with _open_candidate(stage) as fd:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != stage_id:
            raise GenerationError("stage_changed_after_seal")
        header = os.pread(fd, 20, 0)
        if len(header) < 20 or header[:16] != b"SQLite format 3\x00":
            raise GenerationError("candidate_not_sqlite")
        if header[18:20] != initial_header_mode_bytes:
            raise GenerationError("stage_journal_mode_changed")
        sealed = _seal_candidate(stage, fd, info)
        digest, size_bytes = _hash_held_fd(fd)
        if digest == verified_input_sha256:
            return None
        return _commit_sealed_candidate(
            stage,
            fd,
            sealed,
            digest=digest,
            size_bytes=size_bytes,
            held=held,
            directory=directory,
            previous=previous,
            stamp=stamp,
            mode="publish",
            preserve_candidate_on_failure=False,
        )


def _check_full_integrity(path: Path) -> None:
    try:
        with contextlib.closing(open_readonly(path, timeout=0)) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.Error as error:
        raise GenerationError("stage_integrity_check_failed") from error
    if result != [("ok",)]:
        raise GenerationError("stage_integrity_check_failed")


def _run_rebaseline_gate(gate_argv: Sequence[str], stage: Path, *, timeout: float) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {ENV_WRITER_FD, ENV_WRITER_SELECTOR, ENV_WRITER_STAGING, ENV_WRITER_STAGING_ID}
    }
    env[ENV_REBASELINE_CANDIDATE] = str(stage)
    try:
        # Operator-supplied gate argv (no shell) with scrubbed writer env, isolated session, and bounded timeout.
        proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            list(gate_argv),
            env=env,
            start_new_session=True,
        )
    except OSError as error:
        raise GenerationError("rebaseline_gate_failed", error.strerror or "") from error
    timed_out = False
    returncode = 0
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        if proc.poll() is None:
            proc.wait()
    if timed_out:
        raise GenerationError("rebaseline_gate_timed_out")
    if returncode != 0:
        raise GenerationError("rebaseline_gate_failed", f"exit {returncode}")


def rebaseline_generation(
    held: HeldWriter,
    *,
    expect_sha256: str,
    gate_command: str | Sequence[str],
    source: Path | None = None,
    now: datetime | None = None,
    gate_timeout: float = 24 * 60 * 60,
) -> Publication:
    """Convert a verified source (or selected generation) into a new DELETE generation.

    Steps under ``held``:
    1. Verify the source file's SHA-256 against ``expect_sha256`` during the
       preallocated stage copy (refusing non-empty WAL or rollback journal).
    2. Seal the stage to DELETE, prove quiescence via read lease, and run a full
       ``PRAGMA integrity_check``.
    3. Run ``gate_command`` with ``LU_SOURCES_CANDIDATE`` set to the held stage.
    4. On gate exit 0, re-verify the held stage and publish with
       ``previous_receipt_verified: false`` and ``source_sha256``.
    """
    _assert_owns_lock(held)
    if not isinstance(expect_sha256, str) or _SHA256_RE.fullmatch(expect_sha256) is None:
        raise GenerationError("invalid_expected_sha256")
    expected_sha256 = expect_sha256.lower()
    if isinstance(gate_command, str):
        try:
            gate_argv = shlex.split(gate_command)
        except ValueError as error:
            raise GenerationError("rebaseline_gate_command_invalid", str(error)) from None
    else:
        gate_argv = list(gate_command)
    if not gate_argv:
        raise GenerationError("rebaseline_gate_command_missing")
    if not math.isfinite(gate_timeout) or gate_timeout <= 0:
        raise GenerationError("invalid_timeout")

    selector = held.selector
    state = inspect_selector(selector)
    if state.layout == "invalid":
        raise GenerationError(state.reason)
    allowed = ("selector", "missing") if source is not None else ("selector",)
    if state.layout not in allowed:
        raise GenerationError("selector_is_regular_file" if state.layout == "legacy_file" else state.reason)
    previous = state.generation
    if previous is not None:
        if previous != held.generation or fingerprint(previous) != held.fingerprint:
            raise GenerationError("current_generation_changed")
        if not is_held(previous):
            raise GenerationError("current_generation_writable")

    source_path = Path(os.path.abspath(source)) if source is not None else previous
    assert source_path is not None
    companions = _inspect_companions(source_path, sidecar_error="rebaseline_sidecar_not_regular_file")
    if "-journal" in companions:
        raise GenerationError("rebaseline_journal_present")
    wal = companions.get("-wal")
    if wal is not None and wal.st_size > 0:
        raise GenerationError("rebaseline_wal_not_empty", f"{wal.st_size} bytes")

    stage, stage_id, _initial_mode = _create_stage_copy(
        source_path,
        held.data_dir,
        expected_sha256=expected_sha256,
        expected_size=None,
        mismatch_reason="rebaseline_expected_digest_mismatch",
    )
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    directory = _ensure_generations_dir(selector)
    committed = False
    try:
        with _open_candidate(stage) as fd:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != stage_id:
                raise GenerationError("stage_changed_after_seal")
            sealed = _seal_candidate(stage, fd, info)
            _check_full_integrity(stage)
            _require_no_stage_sidecars(stage)
            _require_bound_seal(stage, fd, sealed)
            _run_rebaseline_gate(gate_argv, stage, timeout=gate_timeout)
            # The gate may create and remove a temporary hardlink (e.g. inside a 0555 dir),
            # which updates st_ctime_ns while keeping st_nlink == 1, mode 0444 and the exact
            # (dev, ino, size, mtime_ns). Re-prove quiescence and header/sidecar state after.
            after_fd = os.fstat(fd)
            try:
                after_path = stage.lstat()
            except FileNotFoundError:
                raise GenerationError("stage_changed_after_seal") from None
            if (
                not stat.S_ISREG(after_path.st_mode)
                or stat.S_IMODE(after_fd.st_mode) != 0o444
                or stat.S_IMODE(after_path.st_mode) != 0o444
                or after_fd.st_nlink != 1
                or _file_stamp(after_fd) != _file_stamp(sealed)
                or _file_stamp(after_path) != _file_stamp(sealed)
            ):
                raise GenerationError("stage_changed_after_seal")
            _prove_stage_quiescent(fd, after_fd)
            if _sqlite_header_mode(os.pread(fd, 20, 0)) != "delete":
                raise GenerationError("stage_not_delete")
            _require_no_stage_sidecars(stage)
            digest, size_bytes = _hash_held_fd(fd)
            publication = _commit_sealed_candidate(
                stage,
                fd,
                after_fd,
                digest=digest,
                size_bytes=size_bytes,
                held=held,
                directory=directory,
                previous=previous,
                stamp=stamp,
                mode="rebaseline",
                preserve_candidate_on_failure=False,
                extra_receipt_fields={
                    "previous_receipt_verified": False,
                    "source_sha256": expected_sha256,
                },
            )
            committed = True
            return publication
    except SelectorSwitchNotDurable:
        committed = True
        raise
    finally:
        if not committed:
            _discard_stage(stage)


def _is_store_database(candidate: Path, info: os.stat_result) -> bool:
    """True when ``candidate`` is any store's database, so publishing it would take it from that store.

    That is a Sources file under any name (a generation, stage or hard link that
    may be one), a file named like a store (``sources.db``, ``vesum.db``,
    ``lexdata.db``), or the file a store's environment override names.
    """
    if corpus_database_name(candidate) is not None:
        return True
    if candidate.name in {filename for filename, _key in STORE_FILES.values()}:
        return True
    for _filename, key in STORE_FILES.values():
        configured = os.environ.get(key, "")
        if not configured:
            continue
        try:
            store = os.stat(os.path.expanduser(configured))
        except (OSError, ValueError):
            continue
        if (store.st_dev, store.st_ino) == (info.st_dev, info.st_ino):
            return True
    return False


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
    filesystem, built from the current generation while ``held`` was held, and
    never a database of this or another store (``_is_store_database``:
    ``candidate_is_store_file``, refused before it is opened). It is sealed to ``DELETE`` mode and ``0444`` with an ``F_SETLEASE`` quiescence
    check (``_seal_candidate``), hashed, checked for post-growth headroom,
    linked into the generation directory under a new name, and unlinked from its
    staging name before the selector moves.
    ``bootstrap``: the selector is still the legacy regular ``WAL`` file
    (already held read-only with no sidecars), which becomes the first
    generation (maintenance window only, requiring ``require_free_space``).
    ``restore``: ``candidate`` is an existing generation file, restored under
    its own name after verifying its SQLite read state and receipt (preserving a
    verified ``published`` receipt byte-identical, and re-attesting a mismatch
    only when ``expect_sha256`` matches the held file's digest). A live restore
    without a receipt verifies the digest prefix in the generation name before
    creating the receipt. ``rebaseline`` is refused here (use
    ``rebaseline_generation``).

    Order: refuse on a changed or writable current generation; verify, hold
    read-only (sealing ``publish`` candidates to ``DELETE``), hash, and check
    disk headroom before linking or switching; fsync the generation and its
    directory; write or verify the final ``published`` receipt before replacing
    the selector; replace the selector with a temporary link through
    ``os.replace`` and fsync the data directory (the commit point;
    ``SelectorSwitchNotDurable`` keeps the switched selector).
    """
    if mode == "rebaseline":
        raise GenerationError("use_rebaseline_generation")
    expected_sha256 = _normalize_expected_sha256(expect_sha256, mode=mode)
    selector = held.selector
    _assert_owns_lock(held)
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
            hold_database(generation, allow_store_file=True)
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
            generation_fingerprint = fingerprint(generation)
            _switch_selector(selector, generation.name, displaced=previous)
            held.generation = generation
            held.fingerprint = generation_fingerprint
            held.layout = "selector"
            return Publication(generation, previous, digest, mode)

        if mode == "bootstrap":
            if candidate != selector:
                raise GenerationError("bootstrap_candidate_not_selector")
            if _header_journal_mode(candidate) != "wal":
                raise GenerationError("candidate_not_wal")
            if _inspect_companions(candidate, sidecar_error="candidate_sidecar_not_regular_file"):
                raise GenerationError("store_in_use", "bootstrap requires a checkpointed file without sidecars")
        elif candidate.parent.resolve() == directory.resolve() or candidate == selector or _is_store_database(candidate, info):
            raise GenerationError("candidate_is_store_file")

        with _open_candidate(candidate) as fd:
            sealed = _seal_candidate(candidate, fd, info) if mode == "publish" else info
            digest, size_bytes = _hash_held_fd(fd)
            return _commit_sealed_candidate(
                candidate,
                fd,
                sealed,
                digest=digest,
                size_bytes=size_bytes,
                held=held,
                directory=directory,
                previous=previous,
                stamp=stamp,
                mode=mode,
                preserve_candidate_on_failure=True,
            )
    except SelectorSwitchNotDurable:
        # Either selector may survive a crash. Both generations must stay intact.
        raise
    except OSError as error:
        raise GenerationError("publish_failed_retryable", error.strerror or "") from error


def checkpoint_legacy_store(held: HeldWriter) -> None:
    """Fold the pre-bootstrap file's WAL into it; refuse while any other connection has it open.

    SQLite deletes the WAL and the shared-memory index when the last connection
    in WAL mode closes. A sidecar still present after this connection closes
    therefore means another process still has the store open, idle or not.
    """
    if held.layout != "legacy_file" or held.generation is None:
        raise GenerationError("bootstrap_requires_legacy_file")
    if held.generation.lstat().st_nlink != 1:
        # Lifting or checkpointing would change every other name of the file, which may be a generation.
        raise GenerationError("store_alias", "the pre-bootstrap file has other names")
    was_held = is_held(held.generation)
    if was_held:
        lift_database(held.generation, allow_store_file=True)
    try:
        connection = sqlite3.connect(held.generation.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
        try:
            busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            connection.close()
    finally:
        if was_held:
            hold_database(held.generation, strict=False, allow_store_file=True)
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
        present = {path.name for path in directory.iterdir() if is_generation_name(path.name)}
        # A pruned generation leaves only its tombstone receipt.
        tombstones = {
            path.name.removesuffix(RECEIPT_SUFFIX)
            for path in directory.iterdir()
            if path.name.endswith(RECEIPT_SUFFIX) and is_generation_name(path.name.removesuffix(RECEIPT_SUFFIX))
        }
        for name in sorted(present | tombstones):
            path = directory / name
            try:
                receipt = read_receipt(path) or {}
            except GenerationError as error:
                receipt = {"state": error.reason}
            exists = name in present
            retained.append(
                {
                    "name": name,
                    "present": exists,
                    "size_bytes": path.lstat().st_size if exists else receipt.get("size_bytes"),
                    "selected": state.generation is not None and path == state.generation,
                    "pinned": _present(_pin_path(directory, name)),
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


def _pin_path(directory: Path, name: str) -> Path:
    return directory / f"{name}{PIN_SUFFIX}"


def _require_generation_name(name: str) -> str:
    if not isinstance(name, str) or not is_generation_name(name):
        raise GenerationError("invalid_generation_name", "give the bare name sources.<utc>-<sha12>.db")
    return name


def _generations_directory(selector: Path) -> Path:
    directory = selector.parent / GENERATIONS_DIRNAME
    try:
        info = directory.lstat()
    except FileNotFoundError:
        raise GenerationError("generations_dir_missing") from None
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error
    if not stat.S_ISDIR(info.st_mode):
        raise GenerationError("generations_dir_not_real_directory")
    return directory


def pin_generation(held: HeldWriter, name: str, *, reason: str, now: datetime | None = None) -> Path:
    """Write ``<name>.pin.json`` so ``prune`` keeps the generation; requires the held writer lock."""
    _assert_owns_lock(held)
    _require_generation_name(name)
    if not isinstance(reason, str) or not reason.strip():
        raise GenerationError("pin_reason_required")
    directory = _generations_directory(held.selector)
    try:
        info = (directory / name).lstat()
    except FileNotFoundError:
        raise GenerationError("generation_missing") from None
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error
    if not stat.S_ISREG(info.st_mode):
        raise GenerationError("generation_not_regular_file")
    pin = _pin_path(directory, name)
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        _write_json_atomic(
            pin,
            {
                "schema": PIN_SCHEMA,
                "generation": name,
                "reason": reason.strip(),
                "pinned_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error
    return pin


def unpin_generation(held: HeldWriter, name: str) -> None:
    """Remove ``<name>.pin.json``; requires the held writer lock."""
    _assert_owns_lock(held)
    _require_generation_name(name)
    directory = _generations_directory(held.selector)
    try:
        _pin_path(directory, name).unlink()
        _fsync_path(directory, directory=True)
    except FileNotFoundError:
        raise GenerationError("not_pinned") from None
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error


@contextlib.contextmanager
def _lease_probes_allowed() -> Iterator[bool]:
    """Ignore ``SIGIO`` while probing leases; off the main thread no probe is safe, so none is made.

    A process that opens a file while this one holds a lease on it makes the
    kernel send ``SIGIO`` here, whose default action ends the process.
    """
    if threading.current_thread() is not threading.main_thread():
        yield False
        return
    previous = signal.signal(signal.SIGIO, signal.SIG_IGN)
    try:
        yield True
    finally:
        if previous is not None:
            # None: a handler installed outside Python, which Python cannot reinstall; SIGIO stays ignored.
            signal.signal(signal.SIGIO, previous)


@contextlib.contextmanager
def _write_leases(paths: Sequence[Path]) -> Iterator[tuple[str, list[int]]]:
    """Hold a write lease on every path, yielding ``("free", fds)``, or ``("busy"|"unprovable", [])``.

    The kernel grants a write lease only when the lease taker's descriptor is
    the file's only open file description, whoever (any UID or namespace) holds
    another, so ``busy`` means some process has the file open. Any other
    failure (not the owner, no lease support) is ``unprovable``. Leases end
    when the descriptors close on exit. Callers ignore ``SIGIO``
    (``_lease_probes_allowed``): an opener breaking a lease signals this process.
    """
    setlease = getattr(fcntl, "F_SETLEASE", None)
    if setlease is None:
        yield ("unprovable", [])
        return
    fds: list[int] = []
    try:
        state = "free"
        for path in paths:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError:
                state = "unprovable"
                break
            fds.append(fd)
            try:
                fcntl.fcntl(fd, setlease, fcntl.F_WRLCK)
            except OSError as error:
                state = "busy" if error.errno == errno.EAGAIN else "unprovable"
                break
        yield (state, fds if state == "free" else [])
    finally:
        for fd in fds:
            os.close(fd)


def _leases_intact(fds: Sequence[int]) -> bool:
    """False once any held write lease is being broken by an opener (or was revoked)."""
    getlease = getattr(fcntl, "F_GETLEASE", None)
    if getlease is None:
        return False
    try:
        return all(fcntl.fcntl(fd, getlease) == fcntl.F_WRLCK for fd in fds)
    except OSError:
        return False


def _generation_lease(paths: Sequence[Path], *, can_probe: bool) -> str:
    """Momentary write-lease state of ``paths``: ``free``, ``busy`` (open somewhere) or ``unprovable``."""
    if not can_probe:
        return "unprovable"
    with _write_leases(paths) as (state, _fds):
        return state


def _quarantine_path(generation: Path) -> Path:
    return generation.with_name(f".{generation.name}{QUARANTINE_SUFFIX}")


def _quarantine_generation(entry_name: str) -> str | None:
    """The generation name a ``.<name>.pruning`` entry belongs to, or ``None`` for any other entry."""
    if entry_name.startswith(".") and entry_name.endswith(QUARANTINE_SUFFIX):
        original = entry_name[1 : -len(QUARANTINE_SUFFIX)]
        if is_generation_name(original):
            return original
    return None


def _lstat_or_error(path: Path) -> os.stat_result | OSError:
    """``lstat`` without following a link, or the failure (``FileNotFoundError`` is confirmed absence)."""
    try:
        return path.lstat()
    except OSError as error:
        return error


def _present(path: Path) -> bool:
    """True when the entry exists (a dangling link counts); only ENOENT is absence, any other failure raises."""
    info = _lstat_or_error(path)
    if isinstance(info, FileNotFoundError):
        return False
    if isinstance(info, OSError):
        raise info
    return True


def _census_lstat(path: Path) -> os.stat_result | OSError:
    """``lstat`` of an entry the census listed; a vanished entry refuses the plan instead of dropping its row."""
    info = _lstat_or_error(path)
    if isinstance(info, FileNotFoundError):
        raise GenerationError("store_census_changed", f"{path.name} changed during the scan; rerun the dry run")
    return info


def _stamp(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _content_stamp(path: Path) -> tuple[str, list[int]]:
    """SHA-256 of the file through one descriptor, with the identity and times it had while hashed."""
    with _open_candidate(path) as fd:
        digest, _size = _hash_held_fd(fd)
        info = os.fstat(fd)
    return digest, _stamp(info)


def _verified_receipt(path: Path, info: os.stat_result) -> dict[str, Any] | None:
    """The receipt when it names this file, is ``published`` or ``pruned`` and matches its size."""
    try:
        receipt = read_receipt(path)
    except (GenerationError, OSError):
        return None
    if (
        receipt is None
        or receipt.get("schema") != RECEIPT_SCHEMA
        or receipt.get("generation") != path.name
        or receipt.get("state") not in ("published", "pruned")
        or not isinstance(receipt.get("sha256"), str)
        or _SHA256_RE.fullmatch(receipt["sha256"]) is None
        or type(receipt.get("size_bytes")) is not int
        or receipt["size_bytes"] != info.st_size
    ):
        return None
    return receipt


def _verified_copy(generation: Path, digest: str) -> list[int] | None:
    """The stamp of ``generation`` when it is a regular file whose receipt and bytes both match ``digest``."""
    try:
        info = generation.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        receipt = _verified_receipt(generation, info)
        if receipt is None or receipt["sha256"].lower() != digest:
            return None
        actual, stamp = _content_stamp(generation)
    except (GenerationError, OSError):
        return None
    if actual != digest or stamp[:2] != [info.st_dev, info.st_ino]:
        return None
    return stamp


def _sidecars(path: Path) -> dict[str, os.stat_result]:
    """The existing ``-wal``/``-shm``/``-journal`` entries at ``path``; a non-regular one raises."""
    return _inspect_companions(path, sidecar_error="sidecar_not_regular_file")


def _sidecar_identities(companions: dict[str, os.stat_result]) -> list[list[Any]]:
    return [[suffix, info.st_dev, info.st_ino, info.st_size] for suffix, info in companions.items()]


def _quarantine_structure(quarantine: Path, generation: Path, info: os.stat_result | OSError) -> tuple[str | None, bool]:
    """``(reason the quarantine must stay where it is, whether sidecars exist at the generation's name)``.

    Inspected before any content or lease probe: unreadable metadata, a
    non-regular entry, extra links, or any sidecar at the quarantine's own
    name keep it in place. Sidecars at the generation's name are reported
    separately: they are expected beside a vacant name (an interrupted apply
    unlinks them after the rename) but block duplicate cleanup.
    """
    if isinstance(info, OSError):
        return "lease_unprovable", False
    if not stat.S_ISREG(info.st_mode):
        return "not_regular_file", False
    if info.st_nlink != 1:
        return "other_links", False
    try:
        own = _sidecars(quarantine)
        named = _sidecars(generation)
    except GenerationError:
        return "sidecar_not_regular_file", False
    except OSError:
        return "lease_unprovable", False
    if own:
        return "quarantine_sidecars_present", bool(named)
    return None, bool(named)


def _recover_quarantines(directory: Path) -> None:
    """Rename each ``.<name>.pruning`` an interrupted apply left back to its vacant name (writer lock held).

    Only an ordinary quarantine (regular, one link, no sidecars of its own)
    moves, and only into a vacant name; any other stays visible and the dry
    run keeps it with its reason. Its tombstone receipt stays, so only
    another authorized prune removes the file.
    """
    restored = False
    for path in sorted(directory.iterdir()):
        original = _quarantine_generation(path.name)
        if original is None:
            continue
        target = directory / original
        info = _lstat_or_error(path)
        if isinstance(info, FileNotFoundError):
            continue
        reason, _named_sidecars = _quarantine_structure(path, target, info)
        if reason is None and _present(target):
            reason = "name_taken"
        if reason is not None:
            _LOG.warning("prune_quarantine_left %r (%s)", path.name, reason)
            continue
        os.rename(path, target)
        restored = True
        _LOG.warning("prune_quarantine_restored %r", original)
    if restored:
        _fsync_path(directory, directory=True)


def _valid_switch_entry(value: Any) -> bool:
    identity = value.get("selector_identity") if isinstance(value, dict) else None
    return (
        isinstance(value, dict)
        and isinstance(value.get("selected"), str)
        and is_generation_name(value["selected"])
        and (value.get("displaced") is None or (isinstance(value["displaced"], str) and is_generation_name(value["displaced"])))
        and isinstance(identity, list)
        and len(identity) == 3
        and all(type(item) is int for item in identity)
    )


def _resolve_last_switch(directory: Path, selector: Path, selected: str) -> dict[str, Any] | None:
    """The committed switch record that names the live selector link, or ``None`` when none does.

    A record answers only when it names both the selected generation and the
    live link's identity; otherwise the selection was made without a record
    (before records existed, by another tool, by hand) and what it displaced
    cannot be proved. ``prior`` answers when the newest switch was recorded
    but never committed.
    """
    record = _read_json_file(directory / LAST_SWITCH_NAME, kind="last_switch")
    if record is None:
        return None
    prior = record.get("prior")
    if record.get("schema") != LAST_SWITCH_SCHEMA or not _valid_switch_entry(record):
        raise GenerationError("last_switch_malformed")
    if prior is not None and not _valid_switch_entry(prior):
        raise GenerationError("last_switch_malformed")
    identity = _selector_identity(selector.lstat())
    for entry in (record, prior):
        if entry is not None and entry["selected"] == selected and entry["selector_identity"] == identity:
            return {key: entry[key] for key in ("selected", "displaced", "selector_identity")}
    return None


def _plan_sha256(plan: dict[str, Any]) -> str:
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def plan_prune(selector: Path, *, keep_newest: int = DEFAULT_KEEP_NEWEST) -> dict[str, Any]:
    """Read-only: give every present generation and quarantine one keep or remove row with reasons, and hash the plan.

    Each generation name is classified together with its ``.<name>.pruning``
    quarantine (the state table in ``storage-topology.md``): a retained
    quarantine keeps the generation at its name (``quarantine_present``), and
    a removable quarantine is listed before its generation, which apply
    removes only after the quarantine is gone. Lease probes run only for an
    entry no other reason keeps, so readers of kept generations are never
    probed. The hash covers the whole plan: every row, reason and identity.
    """
    try:
        return _plan_prune(selector, keep_newest=keep_newest)
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error


def _plan_prune(selector: Path, *, keep_newest: int) -> dict[str, Any]:
    if type(keep_newest) is not int or keep_newest < DEFAULT_KEEP_NEWEST:
        raise GenerationError("invalid_keep_newest", f"keep at least the newest {DEFAULT_KEEP_NEWEST}")
    selector = Path(os.path.abspath(selector))
    state = inspect_selector(selector)
    if state.layout == "missing":
        raise GenerationError("selector_missing")
    if state.layout == "legacy_file":
        raise GenerationError("selector_is_regular_file")
    if state.layout != "selector" or state.generation is None:
        raise GenerationError(state.reason)
    selected = state.generation
    directory = _generations_directory(selector)
    last_switch = _resolve_last_switch(directory, selector, selected.name)
    if last_switch is None:
        raise GenerationError(
            "last_switch_unresolved",
            "no switch record names the live selector link, so the displaced generation cannot be proved; "
            "the next publish or restore records it",
        )
    entries = sorted(path.name for path in directory.iterdir())
    named = [name for name in entries if is_generation_name(name)]
    quarantined = {original for name in entries if (original := _quarantine_generation(name)) is not None}
    # One means the selection alone, including after a restore to an older name.
    newest = set(named[-keep_newest:]) if keep_newest > 1 else set()
    backups = GenerationBackups(directory)
    keep: list[dict[str, Any]] = []
    remove: list[dict[str, Any]] = []
    with _lease_probes_allowed() as can_probe:
        for name in sorted(set(named) | quarantined):
            marks = [
                mark
                for mark, applies in (
                    ("selected", name == selected.name),
                    ("newest", name in newest),
                    ("pinned", _present(_pin_path(directory, name))),
                )
                if applies
            ]
            name_keep, name_remove = _plan_name(
                directory, name, occupied=name in named, quarantined=name in quarantined, marks=marks,
                can_probe=can_probe, backups=backups,
            )
            keep.extend(name_keep)
            remove.extend(name_remove)
    plan: dict[str, Any] = {
        "schema": PRUNE_PLAN_SCHEMA,
        "selected": selected.name,
        "keep_newest": keep_newest,
        "last_switch": last_switch,
        "keep": keep,
        "remove": remove,
        "remove_bytes": sum(row["size_bytes"] + row["sidecar_bytes"] for row in remove),
    }
    plan["plan_sha256"] = _plan_sha256(plan)
    return plan


def _keep_row(kind: str, entry: str, name: str, info: os.stat_result | OSError | None, reasons: list[str]) -> dict[str, Any]:
    size = info.st_size if isinstance(info, os.stat_result) else None
    return {"kind": kind, "name": entry, "generation": name, "size_bytes": size, "reasons": reasons}


def _plan_name(
    directory: Path, name: str, *, occupied: bool, quarantined: bool, marks: list[str], can_probe: bool,
    backups: GenerationBackups,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep and remove rows for one generation name: its quarantine first, then the entry at the name."""
    generation = directory / name
    keep: list[dict[str, Any]] = []
    remove: list[dict[str, Any]] = []
    info = _census_lstat(generation) if occupied else None
    if quarantined:
        quarantine = _quarantine_path(generation)
        q_info = _census_lstat(quarantine)
        reason, named_sidecars = _quarantine_structure(quarantine, generation, q_info)
        if info is None:
            # Vacant name: the next writer lock renames an ordinary quarantine back; nothing here is removable.
            keep.append(_keep_row("quarantine", quarantine.name, name, q_info, [*marks, reason or "quarantine_recovery_pending"]))
            return keep, remove
        if reason is None and named_sidecars:
            reason = "quarantine_sidecars_present"
        if reason is None:
            lease = _generation_lease([quarantine], can_probe=can_probe)
            reason = {"busy": "open_reader", "unprovable": "lease_unprovable"}.get(lease)
        proof: tuple[str, list[int]] | None = None
        if reason is None:
            proof = _duplicate_proof(quarantine, q_info, generation)
            if proof is None:
                reason = "restored_copy_unverified"
        if reason is not None or proof is None or not isinstance(q_info, os.stat_result):
            keep.append(_keep_row("quarantine", quarantine.name, name, q_info, [reason or "restored_copy_unverified"]))
        else:
            remove.append(
                {
                    "kind": "quarantine",
                    "name": quarantine.name,
                    "generation": name,
                    "reasons": ["verified_quarantine_duplicate"],
                    "size_bytes": q_info.st_size,
                    "sidecar_bytes": 0,
                    "sha256": proof[0],
                    "identity": [q_info.st_dev, q_info.st_ino],
                    "replacement": proof[1],
                    "requires": None,
                }
            )
    if info is None:
        return keep, remove
    reasons = list(marks)
    if keep:
        # A retained quarantine keeps the generation at its name: apply never removes one beside it.
        reasons.append("quarantine_present")
    row = _plan_generation(
        generation, info, reasons, can_probe=can_probe, requires=remove[0]["name"] if remove else None, backups=backups
    )
    (remove if row["reasons"] == ["eligible_for_prune"] else keep).append(row)
    return keep, remove


def _duplicate_proof(quarantine: Path, info: os.stat_result | OSError, generation: Path) -> tuple[str, list[int]] | None:
    """``(digest, replacement stamp)`` when the generation's receipt and both files' bytes agree, else ``None``."""
    if not isinstance(info, os.stat_result):
        return None
    try:
        digest, stamp = _content_stamp(quarantine)
    except (GenerationError, OSError):
        return None
    if stamp[:2] != [info.st_dev, info.st_ino]:
        return None
    replacement = _verified_copy(generation, digest)
    return None if replacement is None else (digest, replacement)


def _plan_generation(
    generation: Path, info: os.stat_result | OSError, reasons: list[str], *, can_probe: bool, requires: str | None,
    backups: GenerationBackups,
) -> dict[str, Any]:
    """One row for the entry at a generation name: keep with every applicable reason, or remove."""
    receipt: dict[str, Any] | None = None
    companions: dict[str, os.stat_result] = {}
    if isinstance(info, OSError):
        reasons.append("lease_unprovable")
    elif not stat.S_ISREG(info.st_mode):
        reasons.append("not_regular_file")
    else:
        receipt = _verified_receipt(generation, info)
        if receipt is None:
            reasons.append("receipt_unverified")
        try:
            companions = _sidecars(generation)
        except GenerationError:
            reasons.append("sidecar_not_regular_file")
        except OSError:
            reasons.append("lease_unprovable")
        if info.st_nlink != 1 or any(item.st_nlink != 1 for item in companions.values()):
            reasons.append("other_links")
    if not reasons:
        lease = _generation_lease(
            [generation, *(Path(f"{generation}{suffix}") for suffix in companions)], can_probe=can_probe
        )
        if lease == "busy":
            reasons.append("open_reader")
        elif lease == "unprovable":
            reasons.append("lease_unprovable")
    if not reasons and receipt is not None and isinstance(info, os.stat_result):
        try:
            digest, stamp = _content_stamp(generation)
        except (GenerationError, OSError):
            digest, stamp = None, []
        if digest != receipt["sha256"].lower() or stamp[:2] != [info.st_dev, info.st_ino]:
            # The bytes on disk are not the bytes the receipt published.
            reasons.append("receipt_unverified")
    if reasons or receipt is None or not isinstance(info, os.stat_result):
        return _keep_row("generation", generation.name, generation.name, info, reasons or ["receipt_unverified"])
    # Snapshot inventories cover the main file only. A nonempty WAL or
    # rollback journal may contain bytes needed for recovery.
    if any(item.st_size for suffix, item in companions.items() if suffix in ("-wal", "-journal")):
        return _keep_row("generation", generation.name, generation.name, info, ["sidecar_data_present"])
    proof = backups.verify(generation, info.st_size, receipt["sha256"].lower())
    if proof is None:
        return _keep_row("generation", generation.name, generation.name, info, ["backup_unverified"])
    return {
        "kind": "generation",
        "backup": proof,
        "name": generation.name,
        "generation": generation.name,
        "reasons": ["eligible_for_prune"],
        "size_bytes": info.st_size,
        "sidecar_bytes": sum(item.st_size for item in companions.values()),
        "sha256": receipt["sha256"].lower(),
        "identity": [info.st_dev, info.st_ino],
        "sidecars": _sidecar_identities(companions),
        "requires": requires,
    }


def _durable(directory: Path) -> str:
    """``removed`` once the directory is synced; a failed sync never reports the deletion as durable."""
    try:
        _fsync_path(directory, directory=True)
    except OSError:
        return "unlinked_not_durable"
    return "removed"


def _sidecars_now(path: Path) -> list[list[Any]] | None:
    """Current sidecar identities at ``path``; ``None`` when one is not a regular file or cannot be read."""
    try:
        return _sidecar_identities(_sidecars(path))
    except (GenerationError, OSError):
        return None


def _prune_quarantine(directory: Path, entry: dict[str, Any], tally: list[int], *, can_probe: bool) -> str:
    """Unlink one planned duplicate quarantine under a write lease, bound to its identity, bytes and replacement.

    Quarantine paths are private to this module (the cooperative pathname
    model, decision C-9274): no reader opens ``.<name>.pruning`` by name. The
    lease still catches a descriptor opened before the rename and a cooperative
    opener before the unlink. The replacement's receipt is never touched.
    """
    quarantine = directory / entry["name"]
    generation = directory / entry["generation"]
    info = _lstat_or_error(quarantine)
    if isinstance(info, FileNotFoundError):
        return "failed:quarantine_missing"
    if isinstance(info, OSError):
        raise info
    if not stat.S_ISREG(info.st_mode) or [info.st_dev, info.st_ino] != entry["identity"] or info.st_nlink != 1:
        return "failed:quarantine_changed"
    if _sidecars_now(quarantine) != [] or _sidecars_now(generation) != []:
        return "failed:quarantine_sidecars_present"
    try:
        digest, hashed = _content_stamp(quarantine)
    except GenerationError as error:
        return f"failed:{error.reason}"
    if digest != entry["sha256"]:
        return "failed:quarantine_changed"
    if _verified_copy(generation, digest) != entry["replacement"]:
        return "failed:restored_copy_unverified"
    if not can_probe:
        return "kept_lease_unprovable"
    with _write_leases([quarantine]) as (lease, fds):
        if lease != "free":
            return "kept_now_busy" if lease == "busy" else "kept_lease_unprovable"
        if _stamp(os.fstat(fds[0])) != hashed:
            return "failed:quarantine_changed"
        # Under the lease: the replacement is still the hashed, receipt-matching file, and nothing else appeared.
        replacement = _lstat_or_error(generation)
        if not isinstance(replacement, os.stat_result) or _stamp(replacement) != entry["replacement"]:
            return "failed:restored_copy_unverified"
        receipt = _verified_receipt(generation, replacement)
        if receipt is None or receipt["sha256"].lower() != digest:
            return "failed:restored_copy_unverified"
        if _sidecars_now(quarantine) != [] or _sidecars_now(generation) != []:
            return "failed:quarantine_sidecars_present"
        current = _lstat_or_error(quarantine)
        if not isinstance(current, os.stat_result) or _stamp(current) != hashed:
            return "failed:quarantine_changed"
        if not _leases_intact(fds):
            return "kept_now_busy"
        quarantine.unlink()
        tally.append(info.st_size)
    return _durable(directory)


def _prune_generation(
    directory: Path, entry: dict[str, Any], tally: list[int], *, plan_sha256: str, can_probe: bool
) -> str:
    """Hash, lease, tombstone, take the name away and unlink one planned generation.

    The content is hashed first; then write leases are taken on the file and
    its sidecars and held to the end, with the hashed identity and times and
    each sidecar's identity required unchanged under them. A lease only
    delays an opener (the kernel revokes it after the lease-break time), so
    the file is renamed to ``.<name>.pruning`` while the leases hold: from
    then on no open by name can reach it. The leases and sidecars are checked
    once more after the rename; an opener that reached the file first broke a
    lease, and the file is renamed back and kept (``kept_now_busy``) with its
    published receipt. A quarantine at the name keeps the generation
    (``kept_quarantine_present``) before anything is written.
    """
    path = directory / entry["name"]
    quarantine = _quarantine_path(path)
    if _present(quarantine):
        return "kept_quarantine_present"
    info = _lstat_or_error(path)
    if isinstance(info, FileNotFoundError):
        return "failed:generation_missing"
    if isinstance(info, OSError):
        raise info
    if not stat.S_ISREG(info.st_mode) or [info.st_dev, info.st_ino] != entry["identity"] or info.st_nlink != 1:
        return "failed:generation_changed"
    if _present(_pin_path(directory, entry["name"])):
        return "kept_now_pinned"
    sidecars = _sidecars_now(path)
    if sidecars != entry["sidecars"]:
        return "failed:sidecars_changed"
    try:
        digest, hashed = _content_stamp(path)
    except GenerationError as error:
        return f"failed:{error.reason}"
    receipt = _verified_receipt(path, info)
    if receipt is None or digest != entry["sha256"] or receipt["sha256"].lower() != digest:
        return "failed:receipt_unverified"
    if not can_probe:
        return "kept_lease_unprovable"
    sidecar_paths = [Path(f"{path}{row[0]}") for row in entry["sidecars"]]
    with _write_leases([path, *sidecar_paths]) as (lease, fds):
        if lease != "free":
            return "kept_now_busy" if lease == "busy" else "kept_lease_unprovable"
        if _stamp(os.fstat(fds[0])) != hashed:
            return "failed:generation_changed"
        if not _leases_intact(fds) or _sidecars_now(path) != entry["sidecars"]:
            return "kept_now_busy"
        if _present(quarantine):
            return "kept_quarantine_present"
        tombstoned = receipt.get("state") != "pruned"
        if tombstoned:
            # Tombstone first: a crash before the unlink leaves a file the next run finishes.
            _write_receipt(
                path,
                {
                    **receipt,
                    "state": "pruned",
                    "pruned_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "prune_plan_sha256": plan_sha256,
                    "backup": entry["backup"],
                },
            )
        aborted: str | None = None
        current = _lstat_or_error(path)
        if _present(quarantine):
            aborted = "kept_quarantine_present"
        elif not isinstance(current, os.stat_result) or _stamp(current)[:2] != hashed[:2]:
            aborted = "failed:generation_changed"
        else:
            os.rename(path, quarantine)
            if not _leases_intact(fds) or _sidecars_now(path) != entry["sidecars"]:
                try:
                    os.rename(quarantine, path)
                    aborted = "kept_now_busy"
                except OSError:
                    # The next writer lock renames it back; the receipt below stays published.
                    aborted = "failed:quarantine_left"
        if aborted is not None:
            if tombstoned:
                # The file stays, so its published receipt comes back.
                _write_receipt(path, receipt)
            return aborted
        for sidecar in sidecar_paths:
            size = sidecar.lstat().st_size
            sidecar.unlink()
            tally.append(size)
        quarantine.unlink()
        tally.append(info.st_size)
    return _durable(directory)


def _free_bytes_or_none(directory: Path) -> int | None:
    """Free bytes after removals; ``None`` if unreadable, so the results already earned are still reported."""
    try:
        return shutil.disk_usage(directory).free
    except OSError:
        return None


def apply_prune(
    held: HeldWriter, *, expect_plan: str | None, keep_newest: int = DEFAULT_KEEP_NEWEST
) -> dict[str, Any]:
    """Remove the planned rows, only if the plan re-derived under ``held`` hashes to ``expect_plan``.

    Rows run in plan order. A generation whose quarantine row is planned runs
    only after that row returned ``removed``; otherwise it is skipped as
    ``kept_quarantine_present``. Every unlinked byte is counted, even when a
    later step of the same row fails. ``complete`` is true only when every
    row returned ``removed``.
    """
    _assert_owns_lock(held)
    if expect_plan is None or expect_plan == "":
        raise GenerationError("expect_plan_required", "run the dry run and quote its plan_sha256")
    if not isinstance(expect_plan, str) or _SHA256_RE.fullmatch(expect_plan) is None:
        raise GenerationError("invalid_expected_plan")
    plan = plan_prune(held.selector, keep_newest=keep_newest)
    if plan["plan_sha256"] != expect_plan.lower():
        raise GenerationError(
            "prune_plan_changed",
            f"the current plan is {plan['plan_sha256']}; rerun the dry run (writer-lock recovery may have renamed "
            "a quarantine back) and get a fresh authorization",
        )
    if held.generation is None or held.generation.name != plan["selected"]:
        raise GenerationError("current_generation_changed")
    directory = _generations_directory(held.selector)
    try:
        free_before = shutil.disk_usage(held.data_dir).free
    except OSError as error:
        raise GenerationError("store_fs_unhealthy", error.strerror or "") from error
    results: list[dict[str, Any]] = []
    outcome: dict[str, str] = {}
    with _lease_probes_allowed() as can_probe:
        for entry in plan["remove"]:
            tally: list[int] = []
            state = inspect_selector(held.selector)
            requires = entry["requires"]
            if (
                state.generation is None
                or state.generation != held.generation
                or (entry["kind"] == "generation" and state.generation.name == entry["name"])
            ):
                # A duplicate quarantine may go while the generation at its name stays selected.
                result = "failed:selector_changed"
            elif requires is not None and outcome.get(requires) != "removed":
                result = "kept_quarantine_present"
            else:
                try:
                    if entry["kind"] == "quarantine":
                        result = _prune_quarantine(directory, entry, tally, can_probe=can_probe)
                    else:
                        result = _prune_generation(
                            directory, entry, tally, plan_sha256=plan["plan_sha256"], can_probe=can_probe
                        )
                except OSError as error:
                    result = f"failed:{errno.errorcode.get(error.errno or 0, 'oserror')}"
                except GenerationError as error:
                    result = f"failed:{error.reason}"
            outcome[entry["name"]] = result
            results.append(
                {
                    "kind": entry["kind"],
                    "name": entry["name"],
                    "generation": entry["generation"],
                    "result": result,
                    "unlinked_bytes": sum(tally),
                }
            )
    return {
        "schema": PRUNE_RESULT_SCHEMA,
        "plan_sha256": plan["plan_sha256"],
        "selected": plan["selected"],
        "results": results,
        "complete": all(row["result"] == "removed" for row in results),
        "unlinked_bytes": sum(row["unlinked_bytes"] for row in results),
        "free_bytes_before": free_before,
        "free_bytes_after": _free_bytes_or_none(held.data_dir),
    }
