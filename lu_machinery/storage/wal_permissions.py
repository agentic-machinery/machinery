"""Hold or lift a SQLite database and its existing companion files together.

Callers must quiesce database clients and prevent concurrent file creation,
replacement, or removal. POSIX has no atomic multi-file chmod: these operations
restore original modes on failure, but cannot survive a process crash atomically.
Existing SQLite connections can retain writable descriptors after a hold; reopen
connections after changing permissions. Privileged users can bypass mode bits.
"""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from pathlib import Path

from lu_machinery.storage.topology import store_kind

_SUFFIXES = ("-wal", "-shm", "-journal")


class StorePermissionRefused(RuntimeError):
    """Raised when ``hold_database`` or ``lift_database`` refuses a Sources store file.

    ``reason`` is a stable, path-free code (``selected_generation_immutable`` or
    ``store_alias``).
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _require_non_store_paths(paths: list[Path]) -> None:
    """Refuse the Sources store, its generations, stages, and hard-link aliases under any name."""
    for path in paths:
        ref = store_kind(path)
        if ref.kind == "other":
            continue
        if ref.kind == "alias":
            # A mode change reaches every name of the file, including any generation it may be.
            raise StorePermissionRefused("store_alias")
        raise StorePermissionRefused("selected_generation_immutable")


def get_companion_paths(db_path: Path | str) -> list[Path]:
    """Return existing WAL, shared-memory, and rollback-journal paths, in order."""
    companions = []
    for suffix in _SUFFIXES:
        path = Path(f"{db_path}{suffix}")
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        companions.append(path)
    return companions


def _set_permissions(
    db_path: Path | str,
    mode: int,
    *,
    strict: bool,
    allow_store_file: bool = False,
) -> list[Path]:
    if type(allow_store_file) is not bool:
        raise TypeError("allow_store_file must be a bool")
    paths = [Path(db_path), *get_companion_paths(db_path)]
    if not allow_store_file:
        _require_non_store_paths(paths)
    with ExitStack() as stack:
        targets = []
        for path in paths:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                if strict:
                    raise
                continue
            stack.callback(os.close, fd)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise OSError(f"Not a regular database component: {path}")
            if not allow_store_file and metadata.st_nlink >= 2:
                raise StorePermissionRefused("store_alias")
            targets.append((path, fd, stat.S_IMODE(metadata.st_mode)))

        changed = []
        try:
            for path, fd, original in targets:
                os.fchmod(fd, mode)
                changed.append((path, fd, original))
        except OSError as error:
            failures = []
            for path, fd, original in reversed(changed):
                try:
                    os.fchmod(fd, original)
                except OSError as rollback_error:
                    rollback_error.add_note(f"Could not restore permissions: {path}")
                    failures.append(rollback_error)
            if failures:
                raise ExceptionGroup("Permission change and rollback failed", [error, *failures]) from error
            raise
    return [path for path, _, _ in changed]


def hold_database(db_path: Path | str, *, strict: bool = True, allow_store_file: bool = False) -> list[Path]:
    """Set db and existing companions to 0444; return the affected paths.

    Refuses the Sources store, its generations, stages, and hard-link aliases
    with ``StorePermissionRefused`` unless the publisher passes
    ``allow_store_file=True``. Missing companions are optional. With strict=True
    a missing database or a discovered component disappearing raises
    FileNotFoundError before any chmod. strict=False skips missing paths; other
    errors always raise and roll back. Symlinks and non-regular files are
    refused before any chmod.
    """
    return _set_permissions(db_path, 0o444, strict=strict, allow_store_file=allow_store_file)


def lift_database(db_path: Path | str, *, strict: bool = True, allow_store_file: bool = False) -> list[Path]:
    """Set db and existing companions to 0644; use hold_database's strict and store-refusal policy."""
    return _set_permissions(db_path, 0o644, strict=strict, allow_store_file=allow_store_file)


def inspect_database_permissions(db_path: Path | str) -> dict[str, int | None]:
    """Map the db and all three companion path strings to modes, or None if absent.

    Symlinks are inspected without following them. Other stat errors propagate.
    """
    modes = {}
    for path in [Path(db_path), *(Path(f"{db_path}{suffix}") for suffix in _SUFFIXES)]:
        try:
            modes[str(path)] = stat.S_IMODE(path.lstat().st_mode)
        except FileNotFoundError:
            modes[str(path)] = None
    return modes
