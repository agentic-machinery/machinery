"""Attribute unmanaged system-temp directories; preserve every unproven owner (#8755).

The opt-in unattributed-scratch class (#9737, operator retention decision
2026-10-06) also reaps hand-made top-level scratch that no task owns, once it
is proven quiet and unreferenced by every process and every unsettled task.
Every safety fact must be positively known at removal time: an uninspectable
process, an unreadable task record or a path a live task names preserves.

Consistency boundary (#9872): a proven candidate is first renamed into a
per-run quarantine directory, so no process can newly reach it by its old
path. The holder, task and write checks then re-run against the quarantined
entry; anything found or unknown renames it back.

Recoverable retention (#9887): a clean result keeps the entry in quarantine
instead of deleting it. Each step is recorded in the append-only ledger of
:mod:`scripts.hygiene.tmp_sweep_ledger`, the first record before the entry
leaves its path. ``restore <ledger-id>`` puts an entry back; the purge pass
at the start of a later run deletes it only once the window (7 days by
default) has passed and the same checks still hold.

In settled-task-only mode with a 48-hour or longer quiet period, singly
linked FIFOs in exact recorded task scratch may follow the same recoverable
path. Only current, cleanly published ordinary write runs with a closed
supervisor, scope and task services qualify. Legacy or conflicting records,
turns, holds, open release pauses, fallback launches, missing holder proof,
shared links, embedded Git and other special objects keep the tree. The
ordinary recorded-scratch rule for fixture Git and hard links is unchanged.

Privileged holder probe (TMPSWEEP-PRIVILEGE-1116): an unprivileged process
scan cannot read root's or non-dumpable processes, so it is never complete on
a normal host. When ``LU_TMP_SWEEP_HOLDER_PROBE`` names a command (the unit
sets ``sudo -n /usr/local/libexec/lu-tmp-holders``), every liveness check
also runs it. Exit 0 with well-formed records makes the check complete and
counts paths in its covered areas, with their ancestors, as in use. Any
other result leaves the check as it was. Deletion itself always runs
unprivileged.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError, main_checkout_root, product_root, state_root
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.scratch import (
    DEFAULT_SCRATCH_ROOT,
    fallback_scratch_root,
    resolve_scratch_root,
)
from lu_machinery.common.task_scratch import TaskScratchError, mount_points
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.hygiene import batch_state_retention
from lu_machinery.hygiene.batch_state_retention import (
    EXCLUDED,
    load_holds,
    scratch_expiry,
)
from lu_machinery.hygiene.retention_engine import plan_digest, reap_attributed_temp
from lu_machinery.hygiene.tmp_sweep_ledger import (
    DEFAULT_DIGEST_LIMIT,
    DEFAULT_QUARANTINE_S,
    HELD_STATES,
    TERMINAL_STATES,
    Entry,
    Ledger,
    LedgerError,
    build_manifest,
    default_state_dir,
    digest_unverified,
    manifest_mismatches,
    new_id,
    new_run_id,
    parse_iso,
    sync_directory,
    unproven_nodes,
    utc_iso,
    validate_state_dir,
)
from lu_machinery.orchestration.task_record_store import (
    _is_dispatcher_sidecar,
    classify_task_object,
    parse_task_record,
    task_record_path,
)
from lu_machinery.orchestration.tmp_leak_sweep import (
    _process_state,
    _process_vanished,
    listening_socket_paths,
    socket_node_listening,
)
from lu_machinery.orchestration.worktree_claims import _SUPERSEDED_RECORD_RE


def _machinery_top() -> str:
    # Name the package from the unresolved file location, never from __package__
    # (design-v1 amendment 1): a copy loaded without a package must name the same tree.
    return Path(os.path.abspath(__file__)).parents[1].name


def _mod(*parts: str) -> str:
    return ".".join((_machinery_top(), *parts))


# Unsettled deliverables (needs_finalize), blocked work and dry-run records are held.
REAPABLE_STATES = frozenset({"done", "failed", "timeout", "cancelled", "crashed", "rate_limited", "no_deliverable"})
HARNESS_NAMES = re.compile(r"^(?:claude|codex|gemini|agy|cursor|kimi|acpx)(?:[-_.]|$)")
# Never swept: dot-entries, harness/session sockets and systemd private trees.
EXCLUDED_NAMES = re.compile(r"^(?:\.|claude-|tmux-|ssh-|systemd-)")
SYSTEM_TEMP_AREAS = (Path("/tmp"), Path("/private/tmp"), Path("/var/tmp"))
# The sweep's own per-run holding directories. The leading dot already keeps
# them out of candidacy; recovery, not the main scan, reports their entries.
QUARANTINE_PREFIX = ".lu-tmp-sweep-quarantine-"
_FIFO_MIN_AGE_S = 48 * 3600
_RENAME_NOREPLACE = 1
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class ScratchPolicy:
    """Unattributed-scratch thresholds (#9737); both default to 24 hours.

    ``min_age_s`` gates the top-level entry itself; ``quiet_s`` gates the
    newest write anywhere below it. Change time counts as a write, so an
    archive extracted recently with old preserved mtimes stays young.
    """

    min_age_s: float = 24 * 3600
    quiet_s: float = 24 * 3600

    def __post_init__(self) -> None:
        for value in (self.min_age_s, self.quiet_s):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("scratch thresholds must be finite and positive")


class _PathNode:
    """One component of a lexical path index. ``end`` marks a reference that stops here."""

    __slots__ = ("end", "kids", "pids")

    def __init__(self) -> None:
        self.kids: dict[str, _PathNode] = {}
        self.pids: list[int] = []
        self.end = False


class _RefIndex:
    """Lexical answer to :func:`task_referenced`, built once per reference set.

    A reference matches when it is the path, lies under it, or is its immediate
    parent. Component tuples are the raw ``Path.parts`` (``..`` stays), and the
    anchor selects the tree, so ``/`` and ``//`` do not share a prefix.
    """

    def __init__(self, references: frozenset[Path] | set[Path]) -> None:
        self._roots: dict[str, _PathNode] = {}
        for ref in references:
            node = self._roots.setdefault(ref.anchor, _PathNode())
            for part in ref.parts:
                node = node.kids.setdefault(part, _PathNode())
            node.end = True

    def _node(self, path: Path) -> _PathNode | None:
        node = self._roots.get(path.anchor)
        if node is None:
            return None
        for part in path.parts:
            node = node.kids.get(part)
            if node is None:
                return None
        return node

    def covers(self, path: Path) -> bool:
        """True when some reference is ``path``, under it, or exactly its parent."""
        if path.anchor in self._roots and self._node(path) is not None:
            # An empty ``Path.parts`` (``.``) matches every reference of that anchor.
            return True
        parent = self._node(path.parent)
        return parent is not None and parent.end


class _PidIndex:
    """Process references keyed so each temp entry asks only its own subtree."""

    def __init__(self, references: list[tuple[int, Path]]) -> None:
        self._roots: dict[str, _PathNode] = {}
        for pid, ref in references:
            node = self._roots.setdefault(ref.anchor, _PathNode())
            for part in ref.parts:
                node = node.kids.setdefault(part, _PathNode())
            node.pids.append(pid)

    def pids_under(self, path: Path) -> list[int]:
        """Sorted pids whose reference is ``path`` or under it, using raw ``Path.parts``."""
        node = self._roots.get(path.anchor)
        if node is None:
            return []
        for part in path.parts:
            node = node.kids.get(part)
            if node is None:
                return []
        found: list[int] = []
        stack = [node]
        while stack:
            current = stack.pop()
            if current.pids:
                found.extend(current.pids)
            stack.extend(current.kids.values())
        if not found:
            return []
        return sorted(set(found))


# One index per reference list object. Apply rechecks reuse a cached snapshot's list.
_PID_INDEX_IDS: dict[int, tuple[list[tuple[int, Path]], _PidIndex]] = {}


def _pid_index_for(references: list[tuple[int, Path]]) -> _PidIndex:
    slot = _PID_INDEX_IDS.get(id(references))
    if slot is not None and slot[0] is references:
        return slot[1]
    index = _PidIndex(references)
    _PID_INDEX_IDS.clear()
    _PID_INDEX_IDS[id(references)] = (references, index)
    return index


@dataclass(frozen=True)
class TaskInventory:
    """Current task records, paths named by unsettled tasks, and whether every record was read.

    ``complete`` is False when the task directory or any current record is
    unreadable, malformed or symlinked: such an inventory cannot prove that
    no task owns or references an entry, so it never authorizes removal.
    """

    records: dict[str, dict[str, Any]]
    references: frozenset[Path]
    complete: bool
    ref_index: _RefIndex = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "ref_index", _RefIndex(self.references))


def _absolute_paths(value: Any) -> Iterator[str]:
    """Yield every absolute-path string anywhere in a JSON value (iteratively)."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str) and item.startswith("/"):
            yield item


def _reference_forms(value: str, cache: dict[str, set[Path]] | None = None) -> set[Path]:
    """The lexical and resolved forms of a recorded path, so ``/tmp`` aliases still match.

    The resolved form comes from the spelling itself: like the kernel, it
    follows a symlink before a later ``..`` (``alias/../x`` leaves the alias
    target), which folding ``..`` first would misread as a different path.
    ``cache`` reuses forms for a repeated spelling inside one inventory load.
    """
    if cache is not None:
        cached = cache.get(value)
        if cached is not None:
            return cached
    forms = {Path(os.path.normpath(value))}
    # A looping alias keeps only its lexical form.
    with contextlib.suppress(OSError, RuntimeError):
        forms.add(Path(value).resolve())
    if cache is not None:
        cache[value] = forms
    return forms


def _carries_task_identity(path: Path, raw: bytes) -> bool:
    """Whether JSON the shared reader calls foreign still identifies a task.

    The reader drops an object with a ``schema`` field as a receipt and reads
    no legacy markers beside a ``schema_version``. That suits its scans, but
    here a misnamed, forged or damaged record must not pass as evidence JSON.
    An object with a ``task_id``, or one the reader takes for a record once
    those two fields are dropped, is a task claim.
    """
    try:
        data = json_depth.loads(raw, max_depth=512)
    except ValueError:
        return False  # Not JSON: the reader already refused every record-shaped damage.
    if not isinstance(data, dict):
        return False
    if "task_id" in data:
        return True
    if "schema" not in data and "schema_version" not in data:
        return False
    bare = {key: value for key, value in data.items() if key not in {"schema", "schema_version"}}
    try:
        # Classify the decoded object: re-encoding turns a valid out-of-range number into Infinity (#1440).
        return classify_task_object(path, bare) is not None
    except ValueError:
        return True


# inotify(7) flags. A directory watch reports these for the files in it.
_IN_CLOEXEC = 0x80000
_IN_NONBLOCK = 0x800
# IN_ATTRIB catches a mode or owner change that makes a record unreadable.
# A content read on this host does not emit it.
_IN_WATCH = (
    0x00000002  # IN_MODIFY
    | 0x00000004  # IN_ATTRIB
    | 0x00000008  # IN_CLOSE_WRITE
    | 0x00000040  # IN_MOVED_FROM
    | 0x00000080  # IN_MOVED_TO
    | 0x00000100  # IN_CREATE
    | 0x00000200  # IN_DELETE
    | 0x00000400  # IN_DELETE_SELF
    | 0x00000800  # IN_MOVE_SELF
    | 0x00004000  # IN_Q_OVERFLOW
)


_IN_LOST = 0x00004000 | 0x00000400 | 0x00000800 | 0x00002000 | 0x00008000  # overflow, delete/move self, unmount, ignored
_EVENT = struct.Struct("iIII")


def _directory_identity(root: Path) -> tuple[int, int]:
    """The directory ``root`` names now, following a symlink as a read through it does."""
    info = os.stat(root)
    return info.st_dev, info.st_ino


class _StoreWatch:
    """Non-blocking inotify watch on one task directory.

    ``identity`` is the directory the watch is on. A retargeted symlink or a mount
    over the root raises no event, so a reuse first checks that the root still
    names this directory.
    """

    def __init__(self, root: Path) -> None:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = (ctypes.c_int,)
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        libc.inotify_add_watch.restype = ctypes.c_int
        directory = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            info = os.fstat(directory)
            fd = libc.inotify_init1(_IN_CLOEXEC | _IN_NONBLOCK)
            if fd < 0:
                raise OSError(ctypes.get_errno(), "inotify_init1")
            # The descriptor's own link names the opened directory, so the watch and
            # ``identity`` cannot name two different directories.
            watched = libc.inotify_add_watch(fd, os.fsencode(f"/proc/self/fd/{directory}"), _IN_WATCH)
            if watched < 0:
                error = ctypes.get_errno()
                os.close(fd)
                raise OSError(error, "inotify_add_watch")
        finally:
            os.close(directory)
        self._fd = fd
        self.identity = (info.st_dev, info.st_ino)

    def poll(self) -> set[str] | None:
        """Names with a pending event, empty when quiet, ``None`` when events were lost."""
        names: set[str] = set()
        lost = False
        while True:
            try:
                chunk = os.read(self._fd, 65536)
            except BlockingIOError:
                return None if lost else names
            if not chunk:
                return None
            offset = 0
            while offset + _EVENT.size <= len(chunk):
                _wd, mask, _cookie, length = _EVENT.unpack_from(chunk, offset)
                offset += _EVENT.size
                raw = chunk[offset : offset + length]
                offset += length
                name = raw.split(b"\0", 1)[0] if length else b""
                # A nameless event is on the directory itself. Its mode can make the
                # store unreadable without naming a file, so the next read rescans.
                if mask & _IN_LOST or not name:
                    lost = True
                    continue
                names.add(os.fsdecode(name))

    def close(self) -> None:
        os.close(self._fd)


class _TaskBuild:
    """One store scan. Receipt documents are not kept; only their path spellings are."""

    __slots__ = ("complete_scan", "contrib", "failed", "receipt_owner", "receipt_refs", "records")

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        # Path spellings, not resolved paths. A symlink target is not a property of the record.
        self.contrib: dict[str, set[str]] = {}
        # Receipt file -> owner. Spellings are kept only while that owner is unsettled.
        self.receipt_owner: dict[str, str] = {}
        self.receipt_refs: dict[str, set[str]] = {}
        self.failed: set[str] = set()
        self.complete_scan = True


class _TaskCache:
    __slots__ = ("build", "inventory", "root", "watch")

    def __init__(self, root: Path, build: _TaskBuild, inventory: TaskInventory, watch: _StoreWatch) -> None:
        self.root = root
        self.build = build
        self.inventory = inventory
        self.watch = watch


# A few stores at a time. Older watches are closed so a test run cannot leak fds.
_TASK_CACHE: dict[str, _TaskCache] = {}
_TASK_CACHE_LIMIT = 4


def _remember_tasks(key: str, cached: _TaskCache) -> None:
    _TASK_CACHE[key] = cached
    while len(_TASK_CACHE) > _TASK_CACHE_LIMIT:
        old_key, old = next(iter(_TASK_CACHE.items()))
        if old_key == key:
            return
        old.watch.close()
        del _TASK_CACHE[old_key]


def _forget_tasks(key: str) -> None:
    old = _TASK_CACHE.pop(key, None)
    if old is not None:
        old.watch.close()


def _release_heap() -> None:
    """Return malloc arenas after a large parse. Live objects stay; RSS does not."""
    try:
        libc = ctypes.CDLL(None)
        trim = getattr(libc, "malloc_trim", None)
        if trim is None:
            return
        trim.argtypes = (ctypes.c_size_t,)
        trim.restype = ctypes.c_int
        trim(0)
    except (OSError, AttributeError):
        return


def _drop_stem(build: _TaskBuild, stem: str) -> None:
    build.records.pop(stem, None)
    build.contrib.pop(stem, None)
    build.receipt_owner.pop(stem, None)
    build.receipt_refs.pop(stem, None)
    build.failed.discard(stem)


def _parse_task_scratch(value: Any) -> dict[str, Any] | None:
    """Return validated dispatcher task-scratch identity (path, dev, ino), else None."""
    if not isinstance(value, dict):
        return None
    raw_path, dev, ino = value.get("path"), value.get("dev"), value.get("ino")
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or "\x00" in raw_path
        or not os.path.isabs(raw_path)
        or os.path.normpath(raw_path) != raw_path
        or type(dev) is not int
        or type(ino) is not int
    ):
        return None
    return {"path": raw_path, "dev": dev, "ino": ino}


def _matches_recorded_task_scratch(resolved: Path, info: os.stat_result, record: dict[str, Any]) -> bool:
    """True when ``resolved`` matches the task record's dispatcher-created scratch identity."""
    recorded = _parse_task_scratch(record.get("task_scratch"))
    if recorded is None or (recorded["dev"], recorded["ino"]) != (info.st_dev, info.st_ino):
        return False
    raw = Path(recorded["path"])
    try:
        if raw.is_symlink():
            return False
        recorded_path = Path(os.path.realpath(raw.parent)) / raw.name
    except OSError:
        return False
    return recorded_path == resolved


def _absorb_task_file(root: Path, name: str, build: _TaskBuild, *, listed: bool) -> None:
    """Fold one directory entry into ``build``, matching a full scan of that file.

    ``listed`` is True for a name a listing or the build itself supplied. A listed
    name that is gone by the read is unknown, as in a full scan: only a watch event
    on the watched directory proves that a record was removed.
    """
    if not name.endswith(".json"):
        return
    stem = name.removesuffix(".json")
    if _SUPERSEDED_RECORD_RE.search(name):
        _drop_stem(build, stem)
        return
    path = root / name
    _drop_stem(build, stem)
    # Path.exists() treats EACCES as absence. Only a confirmed disappearance drops the name.
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not listed:
            return
        build.records[stem] = {"status": None, "finished_at": None, "record_sha256": None}
        build.failed.add(stem)
        return
    except OSError:
        build.records[stem] = {"status": None, "finished_at": None, "record_sha256": None}
        build.failed.add(stem)
        return
    # Even an unreadable/malformed newer run shadows an older parent ID.
    build.records[stem] = {"status": None, "finished_at": None, "record_sha256": None}
    try:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular task record")
        raw = path.read_bytes()
        # The shared reader validates every file first, so record-shaped damage under
        # a receipt name (unknown schema, misnamed v2 record) still fails closed, and a
        # record-shaped file under a receipt name meets the identity check below.
        data = parse_task_record(path, raw)
        if data is None:
            if _is_dispatcher_sidecar(path):
                payload = json_depth.loads(raw, max_depth=512)
                owner = payload.get("task_id") if isinstance(payload, dict) else None
                if isinstance(owner, str) and owner and owner != stem:
                    build.receipt_owner[stem] = owner
                    # A settled owner's receipt names nothing this sweep can protect.
                    # Keeping those strings was the multi-hundred-megabyte peak.
                    record = build.records.get(task_record_path(root, owner).stem)
                    if record is None or record["status"] not in REAPABLE_STATES:
                        receipt_paths = set(_absolute_paths(payload))
                        if receipt_paths:
                            build.receipt_refs[stem] = receipt_paths
                    return
            if _carries_task_identity(path, raw):
                raise ValueError("task claim without a record shape")
            return  # Evidence JSON: claims nothing and hides no record.
        if "task_id" in data and data["task_id"] != stem:
            raise ValueError("not a current task record")
    except (OSError, ValueError, RecursionError):
        build.failed.add(stem)
        return
    entry_record: dict[str, Any] = {
        "status": data.get("status") if isinstance(data.get("status"), str) else None,
        "finished_at": data.get("finished_at"),
        "record_sha256": hashlib.sha256(raw).hexdigest(),
    }
    claim = data.get("task_scratch")
    recorded_scratch = _parse_task_scratch(claim)
    if recorded_scratch is not None:
        entry_record["task_scratch"] = recorded_scratch
    elif isinstance(claim, dict):
        # A partial claim can contradict another run's ownership, never prove
        # its own. Keep it separate from the ordinary recorded-scratch rule.
        if isinstance(claimed := claim.get("path"), str) and os.path.isabs(claimed):
            entry_record["claimed_path_digest"] = plan_digest({"path": os.path.normpath(claimed)})
        if type(claim.get("dev")) is int and type(claim.get("ino")) is int:
            entry_record["claimed_inode"] = [claim["dev"], claim["ino"]]
    build.records[stem] = entry_record
    if entry_record["status"] not in REAPABLE_STATES:
        record_refs = set(_absolute_paths(data))
        if record_refs:
            build.contrib[stem] = record_refs


def _load_build(root: Path) -> _TaskBuild:
    build = _TaskBuild()
    try:
        with os.scandir(root) as entries:
            names = sorted(entry.name for entry in entries if entry.name.endswith(".json"))
    except OSError:
        build.complete_scan = False
        return build
    for name in names:
        _absorb_task_file(root, name, build, listed=True)
    for stem, owner in list(build.receipt_owner.items()):
        record = build.records.get(task_record_path(root, owner).stem)
        if record is not None and record["status"] in REAPABLE_STATES:
            build.receipt_refs.pop(stem, None)
    return build


def _replace_build(build: _TaskBuild, fresh: _TaskBuild) -> None:
    build.complete_scan = fresh.complete_scan
    build.contrib = fresh.contrib
    build.failed = fresh.failed
    build.receipt_owner = fresh.receipt_owner
    build.receipt_refs = fresh.receipt_refs
    build.records = fresh.records


def _apply_names(root: Path, build: _TaskBuild, names: set[str]) -> None:
    for name in names:
        _absorb_task_file(root, name, build, listed=False)


def _catch_up(root: Path, build: _TaskBuild, watch: _StoreWatch) -> bool:
    """Apply queued file names until the watch is quiet. False when events were lost."""
    reloads = 0
    for _ in range(8):
        events = watch.poll()
        if events is None:
            reloads += 1
            if reloads > 2:
                return False
            _replace_build(build, _load_build(root))
            continue
        if not events:
            return True
        _apply_names(root, build, events)
    return False


def _inventory_from_build(root: Path, build: _TaskBuild) -> TaskInventory:
    if not build.complete_scan:
        return TaskInventory({}, frozenset(), False)
    # Resolve on every publish. A symlink outside the store can move with no watch event.
    references: set[Path] = set()
    forms: dict[str, set[Path]] = {}
    for spellings in build.contrib.values():
        for value in spellings:
            references.update(_reference_forms(value, forms))
    for stem, owner in list(build.receipt_owner.items()):
        record = build.records.get(task_record_path(root, owner).stem)
        if record is not None and record["status"] in REAPABLE_STATES:
            continue
        found = build.receipt_refs.get(stem)
        if found is None:
            _absorb_task_file(root, f"{stem}.json", build, listed=True)
            found = build.receipt_refs.get(stem, set())
        for value in found:
            references.update(_reference_forms(value, forms))
    # A later refresh mutates the build. Callers keep the records they were given.
    records = {key: dict(value) for key, value in build.records.items()}
    return TaskInventory(records, frozenset(references), not build.failed)


def _refresh_tasks(cached: _TaskCache) -> TaskInventory | None:
    """The cached inventory brought up to date, or ``None`` when only a full read can answer."""
    events = cached.watch.poll()
    if events is None:
        return None
    if events:
        _apply_names(cached.root, cached.build, events)
        if not _catch_up(cached.root, cached.build, cached.watch):
            return None
    inventory = _inventory_from_build(cached.root, cached.build)
    # Checked after the reads: a root that names another directory now was read through it.
    if _directory_identity(cached.root) != cached.watch.identity:
        return None
    cached.inventory = inventory
    return inventory


def load_tasks(root: Path) -> TaskInventory:
    """Read current task records and every absolute path an unsettled record names.

    Missing/invalid records never authorize removal: each shadows its task ID
    and marks the inventory incomplete. Superseded ``<task>.<stamp>.archived``
    runs are history and claim nothing. Every path value of a record whose
    status is not settled (``runtime_tmp_root``, ``worktree_path``, ``cwd``,
    environment and argument values) is a reference.

    Records are told from other JSON by the shared task-record reader. JSON
    that carries no task identity (no ``task_id`` and no record markers) is
    evidence, not a record: it shadows its name and leaves the inventory
    complete. A receipt dispatch writes beside its owner's record
    (``.write-boundary.json``, ``.sandbox.json``, ``.tool-results.json``) that
    the reader calls foreign is not a record either; its paths are references
    while the owner's record is missing or unsettled. A record-shaped file under
    a receipt name is read as a record. A damaged file (undecodable, truncated, blank under a
    record name, unknown schema, wrong identity), receipt names included, and
    any other task claim whose ``task_id`` is not its file name still make the
    inventory incomplete.

    A later call in this process re-reads only the files the directory watch
    names, then resolves every stored spelling again. A symlink target is not
    a property of the record. A lost event queue, a nameless directory event,
    a root that no longer names the watched directory, or a watch that cannot
    be opened, reads the whole store. The parsed receipt documents are not kept.
    """
    key = os.fspath(root)
    cached = _TASK_CACHE.get(key)
    if cached is not None:
        try:
            inventory = _refresh_tasks(cached)
        except OSError:
            inventory = None
        if inventory is not None:
            return inventory
        _forget_tasks(key)
    watch: _StoreWatch | None
    try:
        watch = _StoreWatch(root)
    except OSError:
        watch = None
    build = _load_build(root)
    if watch is None:
        _release_heap()
        return _inventory_from_build(root, build)
    try:
        caught = _catch_up(root, build, watch)
    except OSError:
        caught = False
    inventory = _inventory_from_build(root, build)
    # Checked after every read. A root that no longer names the watched directory
    # was read through two directories, so neither the reads nor the watch vouch for it.
    try:
        watched = _directory_identity(root) == watch.identity
    except OSError:
        watched = False
    if not watched:
        inventory = TaskInventory({}, frozenset(), False)
    if watched and caught and build.complete_scan:
        _remember_tasks(key, _TaskCache(root, build, inventory, watch))
    else:
        watch.close()
    _release_heap()
    return inventory


def task_referenced(path: Path, references: frozenset[Path]) -> bool:
    """Protect equality, lexical descendants and the immediate parent without resolving."""
    return _RefIndex(references).covers(path)


def task_attribution(name: str, records: dict[str, dict[str, Any]]) -> list[str]:
    """Use complete task IDs with a suffix boundary, never issue/prefix guesses.

    The longest matching id wins. Boundary prefixes of one name differ in length,
    so the old lexicographic tie-break never fires; an exact name match is that longest id.
    """
    if name in records:
        return [name]
    best: str | None = None
    best_len = -1
    for index, char in enumerate(name):
        if char not in "-._":
            continue
        prefix = name[:index]
        if prefix in records and index > best_len:
            best = prefix
            best_len = index
    return [best] if best is not None else []


def process_snapshot(proc_root: Path = Path("/proc")) -> tuple[list[tuple[int, Path]], bool]:
    """Collect cwd, open-FD and mapped-file references for ALL users; unreadable live processes are unknown.

    A file mapped into memory stays reachable after its descriptor closes, so
    ``/proc/<pid>/maps`` counts as a reference too.
    The caller is included. Zombies and processes that vanish during inspection
    hold no references. No command lines, environment values or private paths
    are emitted in reports. A live process the kernel will not let us inspect
    (another user's, or a same-user non-dumpable one) could hold anything, so
    any such process makes the snapshot incomplete.
    """
    references: list[tuple[int, Path]] = []
    complete = True
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return [], False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        state = _process_state(entry)
        if state in {"Z", "X"}:
            continue
        targets: list[str] = []
        try:
            if state is None:
                raise OSError("unknown process state")
            targets = [os.readlink(entry / "cwd")]
            for fd in (entry / "fd").iterdir():
                try:
                    targets.append(os.readlink(fd))
                except FileNotFoundError:
                    continue  # descriptor closed during the scan
            for line in (entry / "maps").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
                fields = line.split(maxsplit=5)
                if len(fields) == 6:
                    targets.append(fields[5])
        except OSError:
            if not _process_vanished(entry):
                complete = False
        for target in targets:
            if target.startswith("/"):
                references.append((int(entry.name), Path(target.removesuffix(" (deleted)"))))
    return references, complete


# The privileged holder probe (TMPSWEEP-PRIVILEGE-1116): a root-owned helper that reads every
# process and prints in-use paths. Deletion stays unprivileged.
HOLDER_PROBE_ENV = "LU_TMP_SWEEP_HOLDER_PROBE"
# The helper stops itself after 60 seconds; the margin lets it report that itself.
HOLDER_PROBE_TIMEOUT_S = 90.0
# Keep the sweep's coverage within the areas supported by both helper versions.
HOLDER_PROBE_AREAS = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"))
HOLDER_KINDS = frozenset({b"cwd", b"root", b"exe", b"fd", b"map"})


@dataclass(frozen=True)
class HolderProbe:
    """One holder-probe run: ``unset``, ``out_of_scope``, ``failed`` (with ``reason``) or ``complete``.

    Only ``complete`` carries references; every other outcome leaves the
    sweep's own, unprivileged process snapshot as the only evidence.
    """

    outcome: str
    reason: str | None = None
    references: tuple[tuple[int, Path], ...] = ()
    records: int = 0

    def report(self) -> dict[str, Any]:
        """The privacy-safe report fields: no paths, only the outcome, reason and record count."""
        return {"outcome": self.outcome, "reason": self.reason, "records": self.records}


def _probe_covers(location: Path) -> bool:
    """Whether the helper's areas contain ``location``, judged by its real directory.

    The helper matches the kernel's resolved paths against the literal area
    names, so an area reached through a symlink is not covered.
    """
    real = Path(os.path.realpath(location.parent)) / location.name if location.name else location
    return any(real == area or area in real.parents for area in HOLDER_PROBE_AREAS)


def _holder_records(stdout: bytes) -> tuple[tuple[int, Path], ...] | None:
    """Parse ``<pid>\\t<kind>\\t<path>\\0`` records strictly; ``None`` when any record is malformed.

    A record splits on its first two tabs only, since a path may hold tabs and
    newlines. The pid is a positive decimal, the kind a known one and the path
    absolute and normalized. The helper can also report paths outside the
    sweep's coverage. Validate those records before discarding them. A path
    the kernel shows as deleted is held both as printed and without the marker.
    """
    if not stdout:
        return ()
    if not stdout.endswith(b"\0"):
        return None
    references: list[tuple[int, Path]] = []
    for record in stdout[:-1].split(b"\0"):
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            return None
        pid_field, kind, raw = fields
        if not pid_field.isdigit() or kind not in HOLDER_KINDS:
            return None
        try:
            pid = int(pid_field)
        except ValueError:  # beyond the interpreter's integer-string digit limit
            return None
        text = os.fsdecode(raw)
        if pid <= 0 or not text.startswith("/") or text.startswith("//") or os.path.normpath(text) != text:
            return None
        path = Path(text)
        if not any(path == area or area in path.parents for area in HOLDER_PROBE_AREAS):
            continue
        references.append((pid, path))
        if text.endswith(" (deleted)"):
            references.append((pid, Path(text.removesuffix(" (deleted)"))))
    return tuple(references)


def holder_probe(location: Path) -> HolderProbe:
    """Run the configured holder probe for ``location``; anything short of a clean run fails closed.

    The command comes from ``LU_TMP_SWEEP_HOLDER_PROBE``, split like a shell
    word list and run without a shell, with no input, under a timeout. Only
    exit status 0 with well-formed output is ``complete``.
    """
    command = os.environ.get(HOLDER_PROBE_ENV)
    if command is None:
        return HolderProbe("unset")
    if not _probe_covers(location):
        return HolderProbe("out_of_scope", "location_outside_probe_areas")
    try:
        argv = shlex.split(command)
    except ValueError:
        argv = []
    if not argv:
        return HolderProbe("failed", "invalid_command")
    try:
        # The unit's own configured command as a fixed argv, never a shell; its output is only parsed.
        # Whoever sets this environment already controls the sweep's interpreter, so it adds no trust.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            argv,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=HOLDER_PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return HolderProbe("failed", "timeout")
    except (OSError, subprocess.SubprocessError):
        return HolderProbe("failed", "spawn_error")
    if result.returncode != 0:
        return HolderProbe("failed", f"exit_status_{result.returncode}")
    references = _holder_records(result.stdout)
    if references is None:
        return HolderProbe("failed", "malformed_output")
    return HolderProbe("complete", references=references, records=result.stdout.count(b"\0"))


def liveness_snapshot(location: Path) -> tuple[list[tuple[int, Path]], bool, HolderProbe]:
    """The sweep's own process snapshot, merged with a complete holder probe for ``location``.

    A complete probe adds every path it printed as held (so each printed path
    and its ancestors count as in use) and makes the snapshot complete. Any
    other probe outcome leaves the own snapshot exactly as it was.
    """
    references, complete = process_snapshot()
    probe = holder_probe(location)
    if probe.outcome == "complete":
        return [*references, *probe.references], True, probe
    return references, complete, probe


def registered_worktrees(repo_root: Path) -> set[Path] | None:
    """Query the current repository; a failed Git probe is never clear."""
    try:
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"],
            cwd=repo_root,
            capture_output=True,
            check=False,
            timeout=15,
        )
        if result.returncode or not result.stdout.endswith(b"\0\0"):
            return None
        worktrees = set()
        for block in result.stdout[:-2].split(b"\0\0"):
            field = block.partition(b"\0")[0]
            if not field.startswith(b"worktree /"):
                return None
            worktrees.add(Path(os.fsdecode(field[9:])).resolve())
        return worktrees
    except (OSError, subprocess.SubprocessError):
        return None


def tree_facts(
    path: Path, *, run_contents: bool = False, task_scratch: bool = False,
    fifos: dict[str, tuple[int, int, int]] | None = None,
) -> tuple[int, float, float, str | None]:
    """Allocated bytes, latest write and latest change; refuse Git metadata, foreign owners and mounts.

    Never follow symlinks or cross devices. In-tree Git metadata also protects
    worktrees registered with a repository other than this checkout. A file
    can be a bind-mount target, so every node is checked against the mounts.
    ``run_contents`` marks a managed pytest run whose owner is proven dead: its
    contents are pytest's own scratch, so Git metadata, hard links and special
    files inside it keep nothing; foreign owners and mounts still do. For such a
    run the latest change is the latest ctime alone: every write and every
    ``utime`` sets ctime to now, and nothing can set it later, whereas a test
    fixture that dates a file into the future would keep its run young forever.
    Only the settled scratch proof supplies ``fifos``. Record FIFO identities
    without opening them. The caller must prove absence of holders separately.
    Ordinary recorded task scratch permits fixture Git and hard links. Defer
    those two checks until we know whether the tree contains a FIFO, so scan
    order cannot grant that exception to a mixed tree.
    """
    allocated = 0
    newest = 0.0
    changed = 0.0
    reason = None
    artifact = None
    listeners: frozenset[str] | None = None
    try:
        mounts = mount_points()
        if mounts is None:
            return 0, 0, 0, "mount_probe_unknown"
        root_stat = path.lstat()
        device = root_stat.st_dev
        seen = set()
        pending = [path]
        while pending:
            node = pending.pop()
            info = node.lstat()
            newest = max(newest, info.st_mtime)
            changed = max(changed, info.st_ctime) if run_contents else max(changed, info.st_mtime, info.st_ctime)
            identity = info.st_dev, info.st_ino
            if identity not in seen:
                allocated += info.st_blocks * 512
                seen.add(identity)
            if not run_contents and not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1:
                artifact = artifact or "hardlinked_content"
            if not run_contents and not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            ):
                if stat.S_ISFIFO(info.st_mode) and fifos is not None and node != path:
                    fifos[str(node.relative_to(path))] = (*identity, info.st_ctime_ns)
                elif stat.S_ISSOCK(info.st_mode):
                    # FD paths miss bound sockets, and the listener table cannot
                    # rule out datagrams, renamed endpoints or other namespaces.
                    listeners = listening_socket_paths() if listeners is None else listeners
                    if listeners and socket_node_listening(node, listeners):
                        reason = reason or "live_socket"
                    else:
                        reason = reason or "special_file"
                else:
                    reason = reason or "special_file"
            if info.st_uid != os.geteuid():
                reason = reason or "foreign_tree_owner"
            if not run_contents and node.name == ".git":
                artifact = artifact or "git_metadata"
            if info.st_dev != device or str(node) in mounts:
                reason = reason or "mount_point"
                continue
            if stat.S_ISDIR(info.st_mode):
                children = list(node.iterdir())
                # A bare repository or separate Git directory need not be named .git.
                if fifos is not None and {"HEAD", "objects", "refs"} <= {child.name for child in children}:
                    artifact = artifact or "git_metadata"
                pending.extend(children)
    except OSError:
        return allocated, newest, changed, "tree_unknown"
    if fifos and artifact == "git_metadata":
        artifact = "git_publication_unknown"
    if not task_scratch or fifos:
        reason = reason or artifact
    return allocated, newest, changed, reason


def _fifo_services_closed(data: dict[str, Any], location: Path) -> bool:
    """Match both dispatcher service lists to verified stops, including after the directory moves."""
    from lu_machinery.orchestration import dispatch_isolation

    listed = data.get("task_services", [])
    stops = data.get("task_service_stops", [])
    if ("task_service_alert" in data or not isinstance(stops, list)
            or not isinstance(listed, list) or not all(isinstance(item, str) for item in listed)):
        return False
    names = set(listed)
    # listed_task_services reads only the original scratch name. In quarantine
    # that path must be absent. Read the same list at the proven inode instead,
    # refusing non-regular entries and a list the dispatcher could have truncated.
    path = location / "task-services.txt"
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            return False
        directory = os.open(location, _DIR_FLAGS)
        try:
            with os.fdopen(safe_open_below(directory, path.name, os.O_RDONLY), "rb") as stream:
                raw = stream.read(1_000_001)
        finally:
            os.close(directory)
        if len(raw) > 1_000_000:
            return False
        names.update(line.strip() for line in raw.decode().splitlines() if line.strip())
    stopped = set()
    for stop in stops:
        if (not isinstance(stop, dict) or stop.get("postcondition") != "true" or stop.get("result") != "stopped"
                or "error" in stop or not isinstance(stop.get("state"), str) or stop["state"] not in dispatch_isolation._SERVICE_GONE
                or not isinstance(stop.get("unit"), str)
                or not dispatch_isolation._service_stem(stop["unit"], task_id=data["task_id"])):
            return False
        stopped.add(stop["unit"])
    return names == stopped


def _fifo_published(data: dict[str, Any]) -> bool:
    """Require the dispatcher's clean write settlement and matching published tip."""
    head = data.get("head_sha")
    ahead = data.get("commits_ahead")
    branches = (data.get("worktree_branch"), data.get("publish_branch"))
    return (
        data.get("status") == "done" and data.get("mode") == "workspace-write"
        and data.get("error") is None and data.get("no_deliverable_reason") is None
        and data.get("worktree_disposition") == "removed" and data.get("worktree_disposition_reason") == "clean"
        and data.get("worktree_dirty_on_exit") is False and data.get("worktree_untracked_only_on_exit", False) is False
        and type(ahead) is int and ahead > 0
        and data.get("push_state") == "pushed" and data.get("push_state_reason") == "remote_head_matches"
        and isinstance(head, str) and re.fullmatch("[0-9a-f]{40}", head) is not None
        and data.get("remote_head_sha") == head
        and any(isinstance(b, str) and b and data.get("remote_ref") == f"refs/heads/{b}" for b in branches)
    )


def _fifo_processes_closed(data: dict[str, Any]) -> bool:
    """Only a run-bound scope can cover descendants that left the provider group."""
    from lu_machinery.dispatcher import worker
    from lu_machinery.orchestration import dead_worker_state, dispatch_isolation

    unit = data.get("launch_unit")
    return (
        data.get("launch_mode") == "scope" and isinstance(unit, str)
        and dispatch_isolation.scope_unit_matches(unit, task_id=data["task_id"], run_nonce=data["run_nonce"])
        and data.get("launch_cgroup") == dispatch_isolation.scope_cgroup(unit, uid=os.getuid())
        and type(data.get("pid")) is int and 0 < data["pid"] < 2**31
        and isinstance(data.get("process_start"), str)
        and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}:[0-9]+", data["process_start"]) is not None
        and data.get("fallback_survivors", {}) == {}
        and all(data.get(k, []) == [] for k in ("orphaned_child_tasks", "unknown_child_tasks", "unreadable_child_records"))
        and dead_worker_state.worker_liveness(data) is False and worker._provider_alive(data) is False
    )


def _fifo_lifecycle_problem(
    task_root: Path | None, origin: Path, location: Path, record: dict[str, Any], fifo_count: int,
) -> str | None:
    """Read the exact current run again. Neither external pauses nor process state is cached by load_tasks."""
    from lu_machinery.dispatcher import environment
    from lu_machinery.orchestration import release_pause

    task_id = origin.name
    try:
        if task_root is None or not task_root.samefile(tasks_dir()) or environment.task_scratch_path(task_id) != origin:
            return "task_identity_unknown"
        path = task_record_path(task_root, task_id)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            return "task_identity_unknown"
        directory = os.open(task_root, _DIR_FLAGS)
        try:
            with os.fdopen(safe_open_below(directory, path.name, os.O_RDONLY), "rb") as stream:
                raw = stream.read()
        finally:
            os.close(directory)
        if hashlib.sha256(raw).hexdigest() != record["record_sha256"]:
            return "task_owner_changed"
        data = parse_task_record(path, raw)
        if not data or data.get("schema_version") != 2 or data.get("task_id") != task_id:
            return "task_identity_unknown"
        nonce, options = data.get("run_nonce"), data.get("options")
        placement = data.get("placement", {})
        if (not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce)
                or not isinstance(options, dict) or options.get("task_id") != task_id
                or options.get("mode") != "workspace-write" or data.get("server") != "main"
                or not isinstance(placement, dict) or ("placement" in data and placement.get("server") != "main")
                or "admission_hold" in data or data.get("never_started_reason") is not None):
            return "task_identity_unknown"
        if data.get("worktree_retention_hold", False) is not False:
            return "retention_hold"
        if (any(key.startswith(("orchestrator", "turn_lease")) for key in data)
                or any(key in data for key in ("handoff", "open_handoff", "release_pause"))
                or "orchestrator_stream" in options or "orchestrator_run_nonce" in options
                or any(task_id in pause["targets"] for pause in release_pause.inspect_active_pauses(task_root))):
            return "handoff_unresolved"
        if not _fifo_published(data):
            return "task_publication_unknown"
        started = datetime.fromisoformat(data["started_at"])
        finished = datetime.fromisoformat(data["finished_at"])
        if started.tzinfo is None or finished.tzinfo is None or not 0 < started.timestamp() <= finished.timestamp():
            return "task_completion_unknown"
        # Sockets are refused by tree_facts, so every rendezvous entry
        # counted at settlement must be accounted for by a FIFO.
        if (type(fifo_count) is not int or fifo_count <= 0 or data.get("task_scratch_disposition") != "in_use"
                or type(data.get("task_scratch_bytes")) is not int or data["task_scratch_bytes"] < 0
                or data.get("task_scratch_disposition_reason") != f"provider gone; kept whole for {fifo_count} socket or FIFO"):
            return "scratch_disposition_unresolved"
        if not _fifo_processes_closed(data):
            return "task_liveness_unproven"
        if not _fifo_services_closed(data, location):
            return "task_services_unresolved"
    except (OSError, ValueError, TypeError, KeyError, OverflowError, release_pause.ReleasePauseError):
        return "task_lifecycle_unknown"
    return None


def _conflicting_scratch(records: dict[str, dict[str, Any]], origin: Path, info: os.stat_result) -> bool:
    """Another settled record claiming the same name or inode contradicts sole ownership."""
    digest = plan_digest({"path": str(origin)})
    for task, record in records.items():
        if task == origin.name:
            continue
        if record.get("claimed_path_digest") == digest or record.get("claimed_inode") == [info.st_dev, info.st_ino]:
            return True
        other = record.get("task_scratch")
        if other and (
            other["path"] == str(origin) or (other["dev"], other["ino"]) == (info.st_dev, info.st_ino)
        ):
            return True
    return False


def protected_roots() -> set[Path]:
    """Exclude managed roots and their ancestors, independently of worker TMPDIR."""
    roots = {resolve_scratch_root(), DEFAULT_SCRATCH_ROOT, fallback_scratch_root()}
    for key in ("LU_RUNTIME_TMP_BASE_ROOT", "TMPDIR"):
        value = os.environ.get(key)
        if value:
            roots.add(Path(value))
    return {path.resolve() for path in roots}


def classify_path(
    path: Path,
    *,
    tasks: TaskInventory,
    references: list[tuple[int, Path]],
    process_complete: bool,
    worktrees: set[Path] | None,
    managed: set[Path],
    now: float,
    min_age_s: float,
    scratch: ScratchPolicy | None = None,
    batch_state: bool = False,
    settled_task_only: bool = False,
    holder_complete: bool = False,
    task_root: Path | None = None,
) -> dict[str, Any]:
    """Return a privacy-safe inventory row and the proof used by the apply recheck.

    Without ``scratch`` only directories attributed to a settled task can be
    reaped. With it, regular files are inventoried too, and an entry with no
    task attribution is reaped as ``unattributed_scratch`` when it is old,
    quiet throughout, and unreferenced by every process and unsettled task.
    Both classes require a complete process snapshot and task inventory.
    Lexical component prefixes avoid constructing ancestor paths for containment.
    """
    records = tasks.records
    row: dict[str, Any] = {"name": path.name, "decision": "preserve", "bytes": None, "task": None, "live_pids": []}
    info = path.lstat()
    row["identity"] = [info.st_dev, info.st_ino, info.st_uid]
    row["kind"] = "file" if stat.S_ISREG(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else "other"
    resolved = path.resolve()
    parts = resolved.parts
    if path.is_symlink() or not (row["kind"] == "directory" or (scratch and row["kind"] == "file")):
        row["reason"] = "symlink_or_not_directory"
        return row
    if any(
        root.anchor == resolved.anchor and (root.parts[:len(parts)] == parts or parts[:len(root.parts)] == root.parts)
        for root in managed
    ):
        row["reason"] = "managed_scratch"
        return row
    if HARNESS_NAMES.match(path.name):
        row["reason"] = "harness_runtime"
        return row
    if EXCLUDED_NAMES.match(path.name):
        row["reason"] = "excluded_name"
        return row
    if batch_state and path.name in EXCLUDED:
        row["reason"] = "expiry_excluded"
        return row
    if not batch_state:
        matches = task_attribution(path.name, records)
        recorded_scratch = (
            row["kind"] == "directory"
            and len(matches) == 1
            and matches[0] == path.name
            and _matches_recorded_task_scratch(resolved, info, records[matches[0]])
        )
    else:
        matches = []
        recorded_scratch = False
    fifos: dict[str, tuple[int, int, int]] = {}
    row["bytes"], newest, changed, tree_reason = (
        tree_facts(path, task_scratch=True, fifos=fifos if settled_task_only else None)
        if recorded_scratch else tree_facts(path)
    )
    if fifos:
        row["fifo_count"] = len(fifos)
        row["fifo_sha256"] = plan_digest({"fifos": fifos})
    row["newest_mtime"] = newest
    row["newest_change"] = changed
    row["age_hours"] = round(max(0, now - newest) / 3600, 2)
    if batch_state:
        metadata, problem = scratch_expiry(path, origin=path, now=now)
        if problem:
            row["reason"] = problem
            return row
        row["expiry"] = metadata
        matches = [metadata["owner"]] if metadata["owner"] in records else []
        if not matches:
            row["reason"] = "expiry_owner_unknown"
            return row
        expiry = datetime.fromisoformat(metadata["delete_after"].replace("Z", "+00:00")).timestamp()
        if changed > expiry:
            row["reason"] = "expiry_reused"
            return row
    if matches:
        row["task"] = matches[0]
        row["task_record"] = records[matches[0]]
    if recorded_scratch:
        row["recorded_task_scratch"] = True
    row["live_pids"] = _pid_index_for(references).pids_under(resolved)
    # Conservatively protect ancestors and descendants of registrations.
    if worktrees is None:
        reason = "git_registration_unknown"
    elif any(
        w.anchor == resolved.anchor and (w.parts[:len(parts)] == parts or parts[:len(w.parts)] == w.parts)
        for w in worktrees
    ):
        reason = "registered_worktree"
    elif info.st_uid != os.geteuid():
        reason = "foreign_owner"
    elif tree_reason:
        reason = tree_reason
    elif row["live_pids"]:
        reason = "live_process"
    elif tasks.ref_index.covers(resolved):
        reason = "task_reference"
    elif not process_complete:
        reason = "liveness_unknown"
    elif fifos and info.st_dev != path.parent.stat().st_dev:
        reason = "mount_point"
    elif fifos and not holder_complete:
        reason = "holder_probe_required"
    elif fifos and not tasks.complete:
        reason = "task_inventory_unknown"
    elif fifos and _conflicting_scratch(records, resolved, info):
        reason = "task_scratch_conflict"
    elif not matches and scratch is None:
        reason = "unattributed"
    elif not matches:
        if now - max(info.st_mtime, info.st_ctime) < scratch.min_age_s:
            reason = "too_young"
        elif now - changed < scratch.quiet_s:
            reason = "recent_deep_write"
        elif not tasks.complete:
            reason = "task_inventory_unknown"
        else:
            reason = "unattributed_scratch"
            row["decision"] = "would_reap"
    elif records[matches[0]]["status"] not in REAPABLE_STATES:
        reason = "task_not_settled"
    elif fifos and min_age_s < _FIFO_MIN_AGE_S:
        reason = "fifo_requires_48h_policy"
    elif fifos and now - changed < min_age_s:
        reason = "recent_deep_write"
    elif now - newest < min_age_s:
        reason = "too_young"
    else:
        try:
            finished = datetime.fromisoformat(str(records[matches[0]]["finished_at"]).replace("Z", "+00:00"))
            if finished.tzinfo is None or not 0 < finished.timestamp() <= now:
                raise ValueError("invalid completion time")
        except (OSError, OverflowError, ValueError):
            reason = "task_completion_unknown"
        else:
            if fifos and now - finished.timestamp() < min_age_s:
                reason = "task_too_recent"
            elif fifos and (problem := _fifo_lifecycle_problem(task_root, resolved, resolved, records[path.name], len(fifos))):
                reason = problem
            elif tasks.complete:
                reason = "expired_scratch" if batch_state else "dead_attributed_task"
                row["decision"] = "would_reap"
            else:
                reason = "task_inventory_unknown"
    row["reason"] = reason
    return row


def proof_digest(row: dict[str, Any]) -> str:
    """Bind identity, newest write, allocation and exact task bytes, excluding age."""
    return plan_digest({key: value for key, value in row.items() if key != "age_hours"})


def attribution_changed(row: dict[str, Any], records: dict[str, dict[str, Any]]) -> bool:
    """True when the task owning ``row`` (or its absence) no longer holds byte-for-byte."""
    expected = [row["task"]] if row["task"] else []
    if row.get("expiry"):
        actual = [row["expiry"]["owner"]] if row["expiry"]["owner"] in records else []
    else:
        actual = task_attribution(row["name"], records)
    if actual != expected:
        return True
    return bool(row["task"]) and records.get(row["task"]) != row.get("task_record")


def top_level_contents(path: Path, info: os.stat_result) -> tuple[str | None, tuple[tuple[str, bytes], ...]]:
    """The top-level entry's content digest (regular files only) and extended attributes.

    The quarantine rename sets the entry's own ctime, so ctime cannot show a
    later change to it; these stand in for it. A write through a descriptor
    opened earlier, with size and mtime put back, still changes the bytes;
    the remaining ctime-only data change is an extended attribute. Directory
    contents are covered by their descendants' entries. Raises ``OSError``
    when the entry cannot be read or was replaced. Reading leaves atime alone.
    """
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)) or not hasattr(os, "listxattr"):
        raise OSError(errno.ENOTSUP, "top-level contents cannot be fingerprinted", str(path))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NOATIME", 0)
    fd = os.open(path, flags | (os.O_DIRECTORY if stat.S_ISDIR(info.st_mode) else os.O_NONBLOCK))
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino, opened.st_mode) != (info.st_dev, info.st_ino, info.st_mode):
            raise OSError(errno.ESTALE, "entry replaced while fingerprinting", str(path))
        try:
            names = sorted(os.listxattr(fd))
        except OSError as error:
            if error.errno != errno.ENOTSUP:
                raise
            names = []  # the filesystem holds no extended attributes at all
        xattrs = tuple((name, os.getxattr(fd, name)) for name in names)
        if not stat.S_ISREG(opened.st_mode):
            return None, xattrs
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
        return digest.hexdigest(), xattrs
    finally:
        os.close(fd)


def tree_fingerprint(path: Path) -> dict[str, tuple[Any, ...]] | None:
    """Every node's identity, type, links, owner, size, mtime and ctime, keyed by relative path.

    This is the pre-rename snapshot of the write check. Any write, truncate,
    create, delete, rename or metadata change inside sets a node's ctime (and
    usually mtime and size) or changes the key set, so an unequal fingerprint
    means the tree changed after the snapshot. The top-level ctime is left out
    because the quarantine rename itself sets it; its mtime is kept and its
    contents (``top_level_contents``) replace the ctime. ``None`` when any
    node cannot be read. Never follows symlinks or crosses a device.
    """
    nodes: dict[str, tuple[Any, ...]] = {}
    try:
        device = path.lstat().st_dev
        pending = [(path, "")]
        while pending:
            node, relative = pending.pop()
            info = node.lstat()
            nodes[relative] = (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_nlink,
                info.st_uid,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns if relative else top_level_contents(node, info),
            )
            if stat.S_ISDIR(info.st_mode) and info.st_dev == device:
                pending.extend((child, f"{relative}/{child.name}") for child in node.iterdir())
    except OSError:
        return None
    return nodes


def rename_noreplace(src_dir_fd: int, src: str, dst_dir_fd: int, dst: str) -> None:
    """Atomically rename ``src`` to ``dst`` with ``renameat2(RENAME_NOREPLACE)``.

    An existing ``dst`` fails with ``EEXIST`` instead of being replaced, so a
    restore never overwrites an entry that took the original name meanwhile.
    """
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable", src)
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if renameat2(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), _RENAME_NOREPLACE) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), src)


def _errno_name(error: OSError) -> str:
    return errno.errorcode.get(error.errno or 0, "unknown")


@dataclass(frozen=True)
class Quarantine:
    """This run's holding directory: owner-only, inside the temp root, locked while the run lives."""

    path: Path
    fd: int


def open_quarantine(root: Path, root_fd: int) -> Quarantine:
    """Create and lock a fresh per-run quarantine directory on the temp root's filesystem."""
    name = QUARANTINE_PREFIX + secrets.token_hex(8)
    os.mkdir(name, 0o700, dir_fd=root_fd)
    sync_directory(root_fd)
    fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return Quarantine(root / name, fd)


def close_quarantine(quarantine: Quarantine, root_fd: int) -> None:
    """Remove the quarantine if empty; retained entries keep it until their purge or restore."""
    try:
        with contextlib.suppress(OSError):
            os.rmdir(quarantine.path.name, dir_fd=root_fd)
    finally:
        os.close(quarantine.fd)


def _bare_row(name: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "decision": "preserve", "reason": reason, "bytes": 0, "task": None, "live_pids": []} | extra


def _event(entry_id: str, run_id: str, event: str, **extra: Any) -> dict[str, Any]:
    """A follow-up ledger record for one entry, stamped now."""
    return {"event": event, "ledger_id": entry_id, "run_id": run_id, "at": utc_iso(time.time()), **extra}


def _identity_at(path: Path, identity: list[int]) -> bool:
    """True when ``path`` is the recorded inode; a missing path is False, other errors raise."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return [info.st_dev, info.st_ino] == list(identity[:2])


def _sync_rename(src_dir_fd: int, dst_dir_fd: int) -> None:
    """Persist a completed rename: sync its source directory, then its destination (``DurabilityError`` on failure)."""
    sync_directory(src_dir_fd)
    if os.path.samestat(os.fstat(src_dir_fd), os.fstat(dst_dir_fd)):
        return
    sync_directory(dst_dir_fd)


def _resync_entry(entry: Entry) -> None:
    """Re-run the directory syncs of every step an entry can take, in rename order (``DurabilityError`` on failure).

    Quarantine, return and restore rename between the quarantine directory
    and the original's directory, and a purge removes from the quarantine
    directory, so syncing both covers each of them. A step that stopped at
    its sync is indistinguishable from one that finished it, so
    reconciliation calls this before every record that confirms a step;
    repeating a completed sync is harmless. A quarantine directory that is
    gone holds nothing left to persist.
    """
    if os.path.lexists(entry.location.parent):
        sync_directory(entry.location.parent)
    sync_directory(entry.original.parent)


def _rename_path(src: Path, dst: Path) -> None:
    """``rename_noreplace`` between two absolute paths, through descriptors of their parent directories.

    A refused rename raises ``OSError``; a rename that happened but could not
    be synced raises ``DurabilityError``, so callers never record it as failed.
    """
    src_fd = os.open(src.parent, _DIR_FLAGS)
    try:
        dst_fd = os.open(dst.parent, _DIR_FLAGS)
        try:
            rename_noreplace(src_fd, src.name, dst_fd, dst.name)
            _sync_rename(src_fd, dst_fd)
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)


def _drop_empty_quarantine(location: Path) -> None:
    if location.parent.name.startswith(QUARANTINE_PREFIX):
        with contextlib.suppress(OSError):
            os.rmdir(location.parent)


def _entry_row(entry: Entry, decision: str, reason: str, **extra: Any) -> dict[str, Any]:
    return _bare_row(
        entry.original.name,
        reason,
        decision=decision,
        bytes=entry.intent.get("allocated_bytes") or 0,
        task=entry.intent.get("task"),
        kind=entry.intent.get("kind"),
        ledger_id=entry.ledger_id,
        quarantine=entry.location.parent.name,
        **extra,
    )


def _is_recorded_task_scratch_entry(entry: Entry) -> bool:
    return (
        entry.intent.get("recorded_task_scratch") is True
        and entry.intent.get("reason") == "dead_attributed_task"
        and entry.intent.get("kind") == "directory"
    )


def _fifo_entry(entry: Entry) -> bool:
    return _is_recorded_task_scratch_entry(entry) and "fifo_sha256" in entry.intent


def verify_restored(entry: Entry, path: Path) -> dict[str, Any]:
    """Compare ``path`` with the entry's recorded manifest, at the digest limit it was recorded with.

    ``verification`` is ``verified`` only when every node matches and every
    file was hashed. Files above the digest limit match by size and mtime
    alone, which cannot prove their bytes: a matching tree that has any is
    ``unverified_digest_skipped``, listed in ``digest_unverified``, and
    ``verified`` stays False. Otherwise ``mismatch`` or ``unreadable``.
    """
    try:
        current = build_manifest(
            path,
            digest_limit=entry.intent["digest_limit_bytes"],
            allow_unreadable_owner_files=_is_recorded_task_scratch_entry(entry),
            allow_fifos=_fifo_entry(entry),
        )
    except OSError as error:
        return {"verified": False, "verification": "unreadable", "verify_error": _errno_name(error)}
    recorded = entry.intent["manifest"]
    mismatches = manifest_mismatches(recorded, current["manifest"])
    unhashed = digest_unverified(recorded, mismatches)
    verification = "mismatch" if mismatches else "unverified_digest_skipped" if unhashed else "verified"
    return {
        "verified": verification == "verified",
        "verification": verification,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:20],
        "digest_unverified_count": len(unhashed),
        "digest_unverified": unhashed[:20],
    }


def reconcile_ledger(
    entries: dict[str, Entry], ledger: Ledger, run_id: str, *, apply: bool
) -> tuple[list[dict[str, Any]], int]:
    """Resolve every entry a crashed step left unconfirmed; delete nothing. Returns ``(rows, errors)``.

    Where the entry is decides: still in quarantine, back at its original
    path (the same inode), or gone. A ``quarantine`` record with no follow-up
    whose rename did happen was never re-verified after it, so the entry is
    renamed back (``returned``), as is a ``return_blocked`` one once its name
    is free. An interrupted restore either completed (``restored``, verified
    now) or did not (``restore_failed``). An interrupted purge whose entry is
    gone is ``purged``; one still present is left to the purge pass. A
    retained entry that vanished is ``missing``, or ``at_origin`` when its
    rename was lost. Both directories are re-synced (``_resync_entry``)
    before any record that confirms a step. Dry runs only report.
    """
    rows: list[dict[str, Any]] = []
    errors = 0
    for entry in entries.values():
        if entry.state in TERMINAL_STATES:
            continue
        identity = entry.intent["identity"]
        try:
            held = _identity_at(entry.location, identity)
            at_origin = not held and _identity_at(entry.original, identity)
        except OSError:
            rows.append(_entry_row(entry, "preserve", "ledger_location_unknown"))
            errors += 1
            continue
        if held and entry.state in {"quarantined", "purging", "purge_kept_ambiguous"}:
            continue  # the purge pass owns retained entries
        if not apply:
            rows.append(_entry_row(entry, "preserve", "ledger_unreconciled", state=entry.state))
            continue
        # The step may have stopped at one of these syncs; nothing is confirmed before they all succeed.
        _resync_entry(entry)
        if not held:
            if entry.state == "restoring" and at_origin:
                ledger.append(
                    _event(
                        entry.ledger_id, run_id, "restored", reconciled=True, **verify_restored(entry, entry.original)
                    )
                )
                continue
            outcome = "purged" if entry.state == "purging" else "at_origin" if at_origin else "missing"
            ledger.append(_event(entry.ledger_id, run_id, "reconciled", outcome=outcome, prior_state=entry.state))
            rows.append(_entry_row(entry, "preserve", f"ledger_{outcome}"))
            continue
        if entry.state == "restoring":
            ledger.append(_event(entry.ledger_id, run_id, "restore_failed", reconciled=True))
            continue
        try:
            _rename_path(entry.location, entry.original)
        except OSError as error:
            if entry.state == "pending":
                ledger.append(
                    _event(entry.ledger_id, run_id, "reconciled", outcome="return_blocked", error=_errno_name(error))
                )
            rows.append(_entry_row(entry, "preserve", "restore_blocked", error=_errno_name(error)))
            errors += 1
            continue
        ledger.append(_event(entry.ledger_id, run_id, "reconciled", outcome="returned", prior_state=entry.state))
        _drop_empty_quarantine(entry.location)
    return rows, errors


def recover_quarantines(
    root: Path, root_fd: int, *, apply: bool, known: frozenset[Path] = frozenset()
) -> tuple[list[dict[str, Any]], int, int]:
    """Return every unledgered quarantined entry to its original name; delete nothing.

    ``known`` are the locations of entries the ledger retains; they stay. A
    quarantine still locked belongs to a live run and is skipped. Any other
    leftover (a run from before the ledger, or a lost ledger) has no record
    to re-verify against, so the boundary rule restores it; it then re-enters
    the normal pipeline as an ordinary candidate. When the original name is
    taken, the entry stays quarantined as ``restore_blocked``. Dry runs only
    report. Returns ``(rows, restored, errors)``.
    """
    rows: list[dict[str, Any]] = []
    restored = errors = 0
    for name in sorted(os.listdir(root_fd)):
        if not name.startswith(QUARANTINE_PREFIX):
            continue
        try:
            fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
        except OSError:
            rows.append(_bare_row(name, "quarantine_unknown"))
            errors += 1
            continue
        try:
            if os.fstat(fd).st_uid != os.geteuid():
                rows.append(_bare_row(name, "quarantine_unknown"))
                errors += 1
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # a live run owns it
            for entry in sorted(os.listdir(fd)):
                if root / name / entry in known:
                    continue
                if not apply:
                    rows.append(_bare_row(entry, "quarantine_leftover", quarantine=name))
                    continue
                try:
                    rename_noreplace(fd, entry, root_fd, entry)
                except OSError as error:
                    rows.append(_bare_row(entry, "restore_blocked", quarantine=name, error=_errno_name(error)))
                    errors += 1
                    continue
                _sync_rename(fd, root_fd)
                restored += 1
            if apply:
                with contextlib.suppress(OSError):
                    os.rmdir(name, dir_fd=root_fd)
        finally:
            os.close(fd)
    return rows, restored, errors


def _fifo_problem(
    location: Path, origin: Path, proof: dict[str, Any], inventory: TaskInventory,
    probe: HolderProbe, worktree_root: Path | None, task_root: Path,
) -> str | None:
    """Re-establish the FIFO exception at the new location and again before purge."""
    if probe.outcome != "complete":
        return "holder_probe_required"
    if worktree_root is None:
        return "fifo_policy_required"
    record = inventory.records.get(origin.name)
    try:
        info = location.lstat()
        if (
            not record or proof.get("task") != origin.name or record != proof.get("task_record")
            or record["status"] not in REAPABLE_STATES or info.st_dev != origin.parent.stat().st_dev
            or not _matches_recorded_task_scratch(origin, info, record)
            or _conflicting_scratch(inventory.records, origin, info)
        ):
            return "task_owner_changed"
        try:
            origin.lstat()
        except FileNotFoundError:
            pass
        else:
            return "origin_reused"
        if problem := _fifo_lifecycle_problem(task_root, origin, location, record, proof.get("fifo_count", 0)):
            return problem
        worktrees = registered_worktrees(worktree_root)
        if worktrees is None:
            return "git_registration_unknown"
        if any(w.is_relative_to(p) or p.is_relative_to(w) for p in (origin, location) for w in worktrees):
            return "registered_worktree"
    except (OSError, ValueError):
        return "identity_unknown"
    return None


def quarantined_problem(
    quarantined: Path, origin: Path, row: dict[str, Any], before: dict[str, tuple[Any, ...]], task_root: Path,
    worktree_root: Path | None = None,
) -> str | None:
    """Re-prove the renamed entry; return a preserve reason, or ``None`` when retaining it is safe.

    After the rename nothing can newly open the entry by its old path, so the
    order is fixed: tasks, then every process (cwd, FDs, maps), then the tree.
    A process holding the entry during the scan is found; one that no longer
    holds it can no longer write to it, so any write it made happened before
    the scan and shows in the fingerprint compared last.
    """
    inventory = load_tasks(task_root)
    if not inventory.complete:
        return "quarantine_task_inventory_unknown"
    if row.get("expiry"):
        _, problem = scratch_expiry(quarantined, origin=origin, now=time.time(), expected=row["expiry"])
        if problem:
            return problem
    if attribution_changed(row, inventory.records) or any(
        inventory.ref_index.covers(path) for path in (origin, quarantined)
    ):
        return "quarantine_task_reference"
    references, complete, _probe = liveness_snapshot(quarantined)
    if any(ref == quarantined or quarantined in ref.parents for _, ref in references):
        return "quarantine_live_process"
    if not complete:
        return "quarantine_liveness_unknown"
    if "fifo_sha256" in row:
        if _pid_index_for(references).pids_under(origin):
            return "quarantine_live_process"
        if problem := _fifo_problem(quarantined, origin, row, inventory, _probe, worktree_root, task_root):
            return f"quarantine_{problem}"
        _, _, _, problem = tree_facts(quarantined, fifos={})
        if problem:
            return f"quarantine_{problem}"
    if tree_fingerprint(quarantined) != before:
        return "quarantine_write"
    return None


def quarantine_entry(
    path: Path,
    row: dict[str, Any],
    before: dict[str, tuple[Any, ...]],
    quarantine: Quarantine,
    *,
    root_fd: int,
    task_root: Path,
    ledger: Ledger,
    run_id: str,
    digest_limit: int,
    worktree_root: Path | None = None,
    recheck: Callable[[Path], str | None] | None = None,
) -> dict[str, Any]:
    """Ledger, rename, re-verify, then retain or return one proven candidate; return its final row.

    The ``quarantine`` record, with the manifest, is durable before the
    rename. Every outcome after it is appended too, so a crash at any point
    leaves a record the next run reconciles. A ledger failure raises
    ``LedgerError`` and stops the run.
    """
    name = path.name
    quarantined = quarantine.path / name
    recorded_scratch = (
        row.get("recorded_task_scratch") is True
        and row.get("reason") == "dead_attributed_task"
        and row.get("kind") == "directory"
    )
    fifo_proof = recorded_scratch and "fifo_sha256" in row
    try:
        facts = build_manifest(
            path, digest_limit=digest_limit, allow_unreadable_owner_files=recorded_scratch, allow_fifos=fifo_proof,
        )
    except OSError:
        return row | {"decision": "preserve", "reason": "manifest_unknown"}
    if fifo_proof:
        nodes = {
            item["path"]: (item["dev"], item["ino"], item["fifo_ctime_ns"])
            for item in facts["manifest"] if item["type"] == "fifo"
        }
        if not nodes or plan_digest({"fifos": nodes}) != row["fifo_sha256"]:
            return row | {"decision": "preserve", "reason": "proof_changed"}
        facts.update(fifo_sha256=row["fifo_sha256"], fifo_count=len(nodes), task_record=row["task_record"])
    entry_id = new_id()
    ledger.append(
        {
            "event": "quarantine",
            "ledger_id": entry_id,
            "run_id": run_id,
            "at": utc_iso(time.time()),
            "original_path": str(path),
            "quarantine_path": str(quarantined),
            "owner_uid": row["identity"][2],
            "identity": row["identity"][:2],
            "kind": row["kind"],
            "reason": row["reason"],
            "task": row["task"],
            **({"expiry": row["expiry"], "task_record": row["task_record"]} if row.get("expiry") else {}),
            **({"recorded_task_scratch": True} if row.get("recorded_task_scratch") else {}),
            "allocated_bytes": row["bytes"],
            **facts,
        }
    )
    marks = {"ledger_id": entry_id, "quarantine": quarantine.path.name}
    try:
        rename_noreplace(root_fd, name, quarantine.fd, name)
    except OSError as error:
        ledger.append(_event(entry_id, run_id, "quarantine_failed", error=_errno_name(error)))
        return row | marks | {"decision": "preserve", "reason": "quarantine_failed", "error": _errno_name(error)}
    # Durable before anything is recorded about it; a failed sync stops the run with the entry pending.
    _sync_rename(root_fd, quarantine.fd)
    reason = quarantined_problem(quarantined, path, row, before, task_root, worktree_root)
    if reason is None and recheck is not None:
        reason = recheck(quarantined)
    if reason is None:
        ledger.append(_event(entry_id, run_id, "quarantined"))
        return row | marks | {"decision": "quarantined"}
    try:
        rename_noreplace(quarantine.fd, name, root_fd, name)
    except OSError as error:
        ledger.append(_event(entry_id, run_id, "return_blocked", found=reason, error=_errno_name(error)))
        return (
            row
            | marks
            | {"decision": "preserve", "reason": "restore_blocked", "found": reason, "error": _errno_name(error)}
        )
    _sync_rename(quarantine.fd, root_fd)
    ledger.append(_event(entry_id, run_id, "returned", found=reason))
    return row | marks | {"decision": "preserve", "reason": reason}


def purge_problem(entry: Entry, task_root: Path, worktree_root: Path | None = None) -> str | None:
    """Re-check a retained entry past its window; return a keep reason, or ``None`` when deletion is safe.

    The same predicates as the quarantine boundary, against the quarantined
    location: a complete task inventory naming neither path, a complete
    process scan with no holder, the tree's safety facts, then the write
    check: no change after the entry was confirmed and a manifest equal to
    the recorded one. An interrupted purge (``purging``) is retried only
    when ``purge_retry_problem`` proves its tree untouched.
    """
    location = entry.location
    inventory = load_tasks(task_root)
    if not inventory.complete:
        return "purge_task_inventory_unknown"
    if any(inventory.ref_index.covers(path) for path in (entry.original, location)):
        return "purge_task_reference"
    if entry.intent.get("expiry"):
        _, problem = scratch_expiry(location, origin=entry.original, now=time.time(), expected=entry.intent["expiry"])
        if problem:
            return problem
        record = inventory.records.get(entry.intent["expiry"]["owner"])
        if (record != entry.intent.get("task_record") or record is None
                or record["status"] not in REAPABLE_STATES):
            return "purge_task_owner_changed"
    references, complete, _probe = liveness_snapshot(location)
    if any(ref == location or location in ref.parents for _, ref in references):
        return "purge_live_process"
    if not complete:
        return "purge_liveness_unknown"
    recorded_scratch = _is_recorded_task_scratch_entry(entry)
    if _fifo_entry(entry):
        if _pid_index_for(references).pids_under(entry.original):
            return "purge_live_process"
        if problem := _fifo_problem(location, entry.original, entry.intent, inventory, _probe, worktree_root, task_root):
            return f"purge_{problem}"
    _allocated, _newest, changed, tree_reason = (
        tree_facts(location, fifos={}) if _fifo_entry(entry) else tree_facts(location, task_scratch=recorded_scratch)
    )
    if entry.state == "purging" and tree_reason == "tree_unknown":
        # An interrupted purge's tree that cannot be read cannot be proven untouched.
        return "purge_kept_ambiguous"
    if tree_reason:
        return f"purge_{tree_reason}"
    confirmed = entry.confirmed_at
    if confirmed is None:
        return "purge_recent_write"
    if entry.state == "purging":
        return purge_retry_problem(entry, confirmed)
    if changed > confirmed:
        return "purge_recent_write"
    # Verify manifest and ctime in one pass so unhashed files cannot change between tree_facts and manifest build.
    try:
        current = build_manifest(
            location,
            digest_limit=entry.intent["digest_limit_bytes"],
            ctime=True,
            allow_unreadable_owner_files=recorded_scratch,
            allow_fifos=_fifo_entry(entry),
        )
    except OSError:
        return "purge_manifest_changed"
    stripped = [{key: value for key, value in item.items() if key != "ctime_ns"} for item in current["manifest"]]
    if manifest_mismatches(entry.intent["manifest"], stripped):
        return "purge_manifest_changed"
    if any(item["ctime_ns"] / 1e9 > confirmed for item in current["manifest"]):
        return "purge_recent_write"
    return None


def purge_retry_problem(entry: Entry, confirmed: float) -> str | None:
    """Re-prove an interrupted purge's tree; ``purge_kept_ambiguous`` unless every node is provably as recorded.

    Every recorded node must still exist, equal to its record and unchanged
    since the ``quarantined`` record, with nothing new (``unproven_nodes``):
    the purge stopped before deleting anything. Once it deleted part of the
    tree, the survivors' directories changed, and that cannot be told apart
    from someone else's change, so the survivors are kept rather than
    deleted on a guess, as is a tree that cannot be read.
    """
    try:
        current = build_manifest(
            entry.location,
            digest_limit=entry.intent["digest_limit_bytes"],
            ctime=True,
            allow_unreadable_owner_files=_is_recorded_task_scratch_entry(entry),
            allow_fifos=_fifo_entry(entry),
        )
    except OSError:
        return "purge_kept_ambiguous"
    if unproven_nodes(entry.intent["manifest"], current["manifest"], changed_by=confirmed):
        return "purge_kept_ambiguous"
    return None


def purge_quarantine(
    entries: dict[str, Entry],
    ledger: Ledger,
    run_id: str,
    *,
    now: float,
    quarantine_s: float,
    task_root: Path,
    repo_root: Path,
    worktree_root: Path | None = None,
    apply: bool,
) -> tuple[list[dict[str, Any]], int]:
    """Delete retained entries past the window that pass ``purge_problem``; returns ``(rows, errors)``.

    Each deletion is bracketed by a ``purge`` record before it and a
    ``purged`` record after it, written once the quarantine directory is
    synced. An interrupted purge whose tree cannot be proven untouched gets
    a ``purge_kept_ambiguous`` record and is never purged automatically; it
    stays in quarantine and counts as an error every run until a person
    restores or removes it. Entries inside the window get no row.
    """
    rows: list[dict[str, Any]] = []
    errors = 0
    for entry in sorted(entries.values(), key=lambda item: item.quarantined_at):
        if entry.state not in {"quarantined", "purging", "purge_kept_ambiguous"}:
            continue
        if now < entry.quarantined_at + quarantine_s:
            continue
        identity = entry.intent["identity"]
        try:
            if not _identity_at(entry.location, identity):
                continue  # reconciliation reports it
        except OSError:
            continue
        if entry.state == "purge_kept_ambiguous":
            rows.append(_entry_row(entry, "preserve", "purge_kept_ambiguous"))
            errors += 1
            continue
        reason = purge_problem(entry, task_root, worktree_root)
        if reason == "purge_kept_ambiguous":
            if apply:
                ledger.append(_event(entry.ledger_id, run_id, "purge_kept_ambiguous"))
            rows.append(_entry_row(entry, "preserve", reason))
            errors += 1
            continue
        if reason:
            rows.append(_entry_row(entry, "preserve", reason))
            continue
        if not apply:
            rows.append(_entry_row(entry, "would_purge", "quarantine_expired"))
            continue
        ledger.append(_event(entry.ledger_id, run_id, "purge"))
        try:
            reap_attributed_temp(
                entry.location,
                repo_root=repo_root,
                temp_root=entry.location.parent,
                expected_dev=identity[0],
                expected_ino=identity[1],
            )
            if os.path.lexists(entry.location):
                raise OSError("common reaper left residue")
        except (OSError, ValueError, TaskScratchError) as error:
            detail = _errno_name(error) if isinstance(error, OSError) else type(error).__name__
            ledger.append(_event(entry.ledger_id, run_id, "purge_failed", error=detail))
            rows.append(_entry_row(entry, "preserve", "purge_refused", error=detail))
            errors += 1
            continue
        sync_directory(entry.location.parent)
        ledger.append(_event(entry.ledger_id, run_id, "purged"))
        _drop_empty_quarantine(entry.location)
        rows.append(_entry_row(entry, "purged", "quarantine_expired"))
    return rows, errors


def _quarantine_totals(entries: dict[str, Entry], root: Path) -> dict[str, int]:
    held = [entry for entry in entries.values() if entry.state in HELD_STATES and entry.original.parent == root]
    return {
        "quarantine_held_entries": len(held),
        "quarantine_held_bytes": sum(entry.intent.get("allocated_bytes") or 0 for entry in held),
        "quarantine_kept_ambiguous_entries": sum(entry.state == "purge_kept_ambiguous" for entry in held),
    }


def sweep(
    *,
    temp_root: Path = Path("/tmp"),
    task_root: Path | None = None,
    repo_root: Path | None = None,
    min_age_s: float = 12 * 3600,
    scratch: ScratchPolicy | None = None,
    apply: bool = False,
    state_dir: Path | None = None,
    quarantine_s: float = DEFAULT_QUARANTINE_S,
    digest_limit: int = DEFAULT_DIGEST_LIMIT,
    batch_state: bool = False,
    settled_task_only: bool = False,
) -> dict[str, Any]:
    """Inventory top-level unmanaged entries; on ``apply``, purge expired quarantine, then quarantine proven ones.

    Apply runs hold the ledger lock throughout and, in order, reconcile
    crashed steps, restore unledgered quarantine leftovers, purge expired
    entries, and quarantine newly proven candidates. Dry runs report the
    same passes without changing anything. Inactive pytest scratch follows
    its own rule (:mod:`scripts.hygiene.pytest_retention`, #11297). A
    settled-task-only pass skips that rule and purges only task-attributed
    quarantine entries.
    """
    worktree_root = main_checkout_root(product_root() if repo_root is None else repo_root)
    repo_root = repo_root if repo_root is not None else state_root()
    if not math.isfinite(min_age_s) or min_age_s <= 0:
        raise ValueError("minimum age must be finite and positive")
    if not math.isfinite(quarantine_s) or quarantine_s <= 0 or digest_limit < 0:
        raise ValueError("quarantine window must be finite and positive, digest limit non-negative")
    if (
        temp_root.is_symlink()
        or not temp_root.is_dir()
        or temp_root.resolve() in {Path("/"), Path.home().resolve(), repo_root.resolve()}
    ):
        raise ValueError("temp root must be a real temporary directory")
    root = temp_root.resolve()
    if batch_state and (root != state_paths.batch_state_dir(repo_root.resolve()) or scratch is not None):
        raise ValueError("batch expiry requires the repository batch_state root and explicit metadata")
    if settled_task_only and (batch_state or scratch is not None):
        raise ValueError("settled-task-only cannot be combined with other expiry modes")
    if batch_state:
        load_holds(batch_state_retention.RETENTION_LIST)  # No batch mutation with unreadable holds.
    allowed_areas = {*SYSTEM_TEMP_AREAS, *protected_roots()}
    if batch_state:
        allowed_areas.add(root)
    if not any(root == area.resolve() or area.resolve() in root.parents for area in allowed_areas):
        raise ValueError("temp root is outside system temp and configured scratch areas")
    if scratch is not None and not any(
        root == area.resolve() or area.resolve() in root.parents for area in SYSTEM_TEMP_AREAS
    ):
        raise ValueError("unattributed scratch runs only within the system temp area")
    ledger = Ledger(validate_state_dir(state_dir or default_state_dir(), forbidden=(root, repo_root)))
    tasks = task_root if task_root is not None else tasks_dir()
    run_id = new_run_id(time.time())
    with ledger.exclusive(wait=True) if apply else contextlib.nullcontext():
        report = _sweep_locked(
            root,
            tasks=tasks,
            repo_root=repo_root,
            worktree_root=worktree_root,
            min_age_s=min_age_s,
            scratch=scratch,
            apply=apply,
            ledger=ledger,
            run_id=run_id,
            quarantine_s=quarantine_s,
            digest_limit=digest_limit,
            batch_state=batch_state,
            settled_task_only=settled_task_only,
        )
        if not batch_state and not settled_task_only:
            from lu_machinery.hygiene.pytest_retention import sweep_pytest_runs

            report["pytest_retention"] = sweep_pytest_runs(
                apply=apply,
                ledger=ledger,
                run_id=run_id,
                task_root=tasks,
                quarantine_s=quarantine_s,
                repo_root=worktree_root,
            )
            report["errors"] += report["pytest_retention"]["errors"]
        report["digest"] = plan_digest(report)
        return report


def _sweep_locked(
    root: Path,
    *,
    tasks: Path,
    repo_root: Path,
    worktree_root: Path,
    min_age_s: float,
    scratch: ScratchPolicy | None,
    apply: bool,
    ledger: Ledger,
    run_id: str,
    quarantine_s: float,
    digest_limit: int,
    batch_state: bool = False,
    settled_task_only: bool = False,
) -> dict[str, Any]:
    root_fd = os.open(root, _DIR_FLAGS)
    quarantine: Quarantine | None = None
    try:
        entries, malformed = ledger.entries()
        local = {key: entry for key, entry in entries.items() if entry.original.parent == root}
        # Reconcile, restore unledgered leftovers and purge first, so every probe below sees the result.
        rows, errors = reconcile_ledger(local, ledger, run_id, apply=apply)
        if apply:
            entries, malformed = ledger.entries()
            local = {key: entry for key, entry in entries.items() if entry.original.parent == root}
        known = frozenset(entry.location for entry in local.values() if entry.state in HELD_STATES)
        recovered, restored, recover_errors = recover_quarantines(root, root_fd, apply=apply, known=known)
        rows += recovered
        errors += recover_errors
        purge_entries = (
            {key: entry for key, entry in local.items() if entry.intent.get("reason") == "dead_attributed_task"}
            if settled_task_only else local
        )
        purged, purge_errors = purge_quarantine(
            purge_entries,
            ledger,
            run_id,
            now=time.time(),
            quarantine_s=quarantine_s,
            task_root=tasks,
            repo_root=repo_root,
            worktree_root=worktree_root if settled_task_only and min_age_s >= _FIFO_MIN_AGE_S else None,
            apply=apply,
        )
        rows += purged
        errors += purge_errors
        inventory = load_tasks(tasks)
        references, complete, probe = liveness_snapshot(root)
        worktrees = registered_worktrees(worktree_root)
        managed = protected_roots()
        for path in sorted(root.iterdir()):
            if path.name.startswith(QUARANTINE_PREFIX):
                continue
            try:
                if not (path.is_symlink() or path.is_dir() or (scratch is not None and path.is_file())):
                    continue
                row = classify_path(
                    path,
                    tasks=inventory,
                    references=references,
                    process_complete=complete,
                    worktrees=worktrees,
                    managed=managed,
                    now=time.time(),
                    min_age_s=min_age_s,
                    scratch=scratch,
                    batch_state=batch_state,
                    settled_task_only=settled_task_only,
                    holder_complete=probe.outcome == "complete",
                    task_root=tasks,
                )
                if apply and row["decision"] == "would_reap":
                    # The pre-rename snapshot is taken before the fresh proof, so
                    # any write after it differs at the post-rename comparison.
                    before = tree_fingerprint(path)
                    fresh_refs, fresh_complete, _probe = liveness_snapshot(root)
                    fresh = classify_path(
                        path,
                        tasks=load_tasks(tasks),
                        references=fresh_refs,
                        process_complete=fresh_complete,
                        worktrees=registered_worktrees(worktree_root),
                        managed=protected_roots(),
                        now=time.time(),
                        min_age_s=min_age_s,
                        scratch=scratch,
                        batch_state=batch_state,
                        settled_task_only=settled_task_only,
                        holder_complete=_probe.outcome == "complete",
                        task_root=tasks,
                    )
                    if before is None or fresh["decision"] != "would_reap" or proof_digest(fresh) != proof_digest(row):
                        row = fresh | {"decision": "preserve", "reason": "proof_changed"}
                    else:
                        quarantine = quarantine or open_quarantine(root, root_fd)
                        row = quarantine_entry(
                            path,
                            row,
                            before,
                            quarantine,
                            root_fd=root_fd,
                            task_root=tasks,
                            ledger=ledger,
                            run_id=run_id,
                            digest_limit=digest_limit,
                            worktree_root=worktree_root,
                        )
                        if row["reason"] == "restore_blocked":
                            errors += 1
                rows.append(row)
            except (OSError, ValueError, TaskScratchError):
                errors += 1
                rows.append(_bare_row(path.name, "scan_or_reap_error"))
    finally:
        if quarantine is not None:
            close_quarantine(quarantine, root_fd)
        os.close(root_fd)
    if apply:
        entries, malformed = ledger.entries()
    free = shutil.disk_usage(root).free
    reclaimable = sum(row["bytes"] for row in rows if row["decision"] == "would_reap")
    purgeable = sum(row["bytes"] for row in rows if row["decision"] == "would_purge")
    quarantined = [row for row in rows if row["decision"] == "quarantined"]
    purged_rows = [row for row in rows if row["decision"] == "purged"]
    report = {
        "schema": "tmp-sweep.v2",
        "mode": "apply" if apply else "dry-run",
        "run_id": run_id,
        "min_age_hours": min_age_s / 3600,
        "scratch_policy": None
        if scratch is None
        else {"min_age_hours": scratch.min_age_s / 3600, "quiet_hours": scratch.quiet_s / 3600},
        "quarantine_days": quarantine_s / 86400,
        "ledger_path": str(ledger.path),
        "ledger_malformed_lines": malformed,
        "rows": rows,
        "directories": sum(1 for row in rows if row.get("kind") != "file"),
        "files": sum(1 for row in rows if row.get("kind") == "file"),
        "errors": errors,
        "quarantine_restored": restored,
        "process_probe_complete": complete,
        "holder_probe": probe.report(),
        "task_inventory_complete": inventory.complete,
        "quarantined_entries": len(quarantined),
        "bytes_quarantined": sum(row["bytes"] for row in quarantined),
        **_quarantine_totals(entries, root),
        "purgeable_entries": sum(1 for row in rows if row["decision"] == "would_purge"),
        "purged_entries": len(purged_rows),
        "bytes_reclaimable": reclaimable,
        "bytes_purgeable": purgeable,
        "bytes_reclaimed": sum(row["bytes"] for row in purged_rows),
        "free_bytes": free,
        "projected_free_bytes": free + purgeable,
    }
    report["digest"] = plan_digest(report)
    return report


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    """Counts and byte totals only: no entry names, safe for logs and public reports.

    The ledger path is shown relative to the home directory (``~/...``).
    """
    summary = {key: value for key, value in report.items() if key != "rows"}
    if "pytest_retention" in summary:
        summary["pytest_retention"] = {
            key: value for key, value in summary["pytest_retention"].items() if key != "rows"
        }
    home = str(Path.home())
    if summary["ledger_path"].startswith(home + "/"):
        summary["ledger_path"] = "~" + summary["ledger_path"][len(home) :]
    summary["by_decision"] = dict(sorted(Counter(row["decision"] for row in report["rows"]).items()))
    summary["by_reason"] = dict(sorted(Counter(row["reason"] for row in report["rows"]).items()))
    summary["bytes_by_reason"] = {
        reason: sum(row["bytes"] or 0 for row in report["rows"] if row["reason"] == reason)
        for reason in summary["by_reason"]
    }
    return summary


def restore(ledger: Ledger, entry_id: str) -> dict[str, Any]:
    """Rename one retained entry back to its original path, never replacing anything, and verify it.

    Raises ``KeyError`` for an unknown ledger id and ``LedgerError`` while a
    sweep holds the ledger. The ``restore`` record precedes the rename; the
    ``restored`` record, written once both directories are synced, carries
    the manifest verification. An unknown id is refused before the lock, so
    it never creates the ledger directory. A ``purging`` or
    ``purge_kept_ambiguous`` entry (a purge that stopped part-way) can be
    restored too: what survives comes back, and the verification lists what
    is missing or changed.
    """
    if entry_id not in ledger.entries()[0]:
        raise KeyError(entry_id)
    with ledger.exclusive(wait=False):
        entries, _ = ledger.entries()
        entry = entries[entry_id]
        result: dict[str, Any] = {"ledger_id": entry_id, "original_path": str(entry.original), "restored": False}
        if entry.state not in {"pending", "quarantined", "return_blocked", "purging", "purge_kept_ambiguous"}:
            return result | {"reason": f"state_{entry.state}"}
        if not _identity_at(entry.location, entry.intent["identity"]):
            return result | {"reason": "quarantine_location_missing"}
        if os.path.lexists(entry.original):
            return result | {"reason": "original_path_exists"}
        run_id = new_run_id(time.time())
        ledger.append(_event(entry_id, run_id, "restore"))
        try:
            _rename_path(entry.location, entry.original)
        except OSError as error:
            ledger.append(_event(entry_id, run_id, "restore_failed", error=_errno_name(error)))
            reason = "original_path_exists" if error.errno == errno.EEXIST else "rename_refused"
            return result | {"reason": reason, "error": _errno_name(error)}
        verification = verify_restored(entry, entry.original)
        ledger.append(_event(entry_id, run_id, "restored", **verification))
        _drop_empty_quarantine(entry.location)
        return result | {"restored": True} | verification


def _since(value: str, *, end: bool = False) -> float:
    """An ISO date or datetime as epoch seconds (UTC when no zone); a bare ``--until`` date covers that whole day."""
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    if end and "T" not in value and " " not in value:
        return moment.timestamp() + 86400
    return moment.timestamp()


def ledger_rows(
    ledger: Ledger,
    *,
    path: str | None = None,
    since: float | None = None,
    until: float | None = None,
    run_id: str | None = None,
    entry_id: str | None = None,
    manifest: bool = False,
) -> list[dict[str, Any]]:
    """Ledger records matching every given filter, in file order; each carries its entry's original path."""
    records, _ = ledger.read()
    origins = {r["ledger_id"]: r.get("original_path", "") for r in records if r["event"] == "quarantine"}
    selected = []
    for record in records:
        origin = origins.get(record["ledger_id"], "")
        try:
            at = parse_iso(record["at"])
        except (KeyError, TypeError, ValueError):
            at = None
        if (path and path not in origin) or (run_id and record.get("run_id") != run_id):
            continue
        if (entry_id and record["ledger_id"] != entry_id) or (since is not None and (at is None or at < since)):
            continue
        if until is not None and (at is None or at >= until):
            continue
        shown = {"original_path": origin} | record
        if not manifest:
            shown.pop("manifest", None)
        selected.append(shown)
    return selected


def quarantine_rows(ledger: Ledger, *, now: float, quarantine_s: float) -> list[dict[str, Any]]:
    """Every entry the ledger holds in quarantine: state, age, size, purge date and presence."""
    entries, _ = ledger.entries()
    rows = []
    for entry in sorted(entries.values(), key=lambda item: item.quarantined_at):
        if entry.state not in HELD_STATES:
            continue
        try:
            present = _identity_at(entry.location, entry.intent["identity"])
        except OSError:
            present = None
        rows.append(
            {
                "ledger_id": entry.ledger_id,
                "state": entry.state,
                "original_path": str(entry.original),
                "quarantine_path": str(entry.location),
                "quarantined_at": entry.intent["at"],
                "age_days": round((now - entry.quarantined_at) / 86400, 2),
                "purge_after": utc_iso(entry.quarantined_at + quarantine_s),
                "allocated_bytes": entry.intent.get("allocated_bytes"),
                "file_count": entry.intent.get("file_count"),
                "present": present,
            }
        )
    return rows


def _cell(value: Any) -> str:
    """Plain text as is; a string with a pipe or unprintable characters (a path, say) JSON-quoted."""
    if isinstance(value, str) and (not value.isprintable() or "|" in value):
        return json.dumps(value, ensure_ascii=True).replace("|", "\\|")
    return str(value)


def _state_dir_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-dir",
        type=Path,
        help=(
            "Ledger directory (default $XDG_STATE_HOME/learn-ukrainian/tmp-sweep, else "
            "~/.local/state/learn-ukrainian/tmp-sweep; never under the temp root or the repository)."
        ),
    )


def _quarantine_days_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--quarantine-days",
        type=float,
        default=DEFAULT_QUARANTINE_S / 86400,
        help="Retention window before a quarantined entry may be purged (positive days; default 7; example 14).",
    )


def build_ledger_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"python -m {_mod('hygiene', 'tmp_sweep')}",
        description=(
            "Inspect the temp sweep's deletion ledger and quarantine, or restore a quarantined entry.\n"
            "Use to find what the sweep removed and bring it back within the window; "
            "run the sweep itself without a subcommand."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} ledger --path my-scratch --since 2026-10-01\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} quarantine --json\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} restore 3f9c2a7b1d04\n"
            "Outputs: stdout table or JSON; restore renames one entry back and appends ledger records.\n"
            "Exit codes: 0 success; 1 restore refused, failed or different, or ledger unavailable; "
            "2 invalid arguments or unknown ledger id; 3 restored, but files above the digest limit "
            "matched by size and mtime only (unverified).\n"
            f"Related: #9887; docs/runbooks/tmp-retention.md; {_mod('hygiene', 'tmp_sweep_ledger')}."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    ledger = commands.add_parser(
        "ledger",
        help="List ledger records, filtered by path, date or run.",
        description=(
            "List ledger records in file order; every filter given must match.\n"
            "Use to find what the sweep moved, returned, purged or restored; read-only, it never changes "
            "the ledger or the quarantine (use `restore` for that)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Example: .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} ledger --run-id 20261006T053012Z-a1b2c3 --json\n"
            "Outputs: stdout table or JSON records (manifests only with --manifest). Exit codes: 0; 1 ledger unreadable.\n"
            "Related: #9887; docs/runbooks/tmp-retention.md (Deletion ledger and quarantine); "
            f"{_mod('hygiene', 'tmp_sweep_ledger')}."
        ),
    )
    ledger.add_argument("--path", help="Substring of the original path (example: hand-made-scratch).")
    ledger.add_argument("--since", help="Records at or after this UTC date or datetime (example 2026-10-01).")
    ledger.add_argument(
        "--until", help="Records before this UTC datetime; a bare date includes that whole day (example 2026-10-06)."
    )
    ledger.add_argument("--run-id", help="Records of one sweep or restore run (example 20261006T053012Z-a1b2c3).")
    ledger.add_argument("--ledger-id", help="Records of one entry (example 3f9c2a7b1d04).")
    ledger.add_argument("--manifest", action="store_true", help="Include file manifests in JSON (default off).")
    ledger.add_argument("--json", action="store_true", help="Print JSON instead of a table (default table).")
    _state_dir_argument(ledger)
    quarantine = commands.add_parser(
        "quarantine",
        help="List entries held in quarantine, with age and size.",
        description=(
            "List every entry the ledger holds in quarantine, oldest first, with its purge date.\n"
            "Use to see what is still recoverable and when it may be purged; read-only, it neither purges "
            "nor restores (the sweep's --apply purges, `restore` restores)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Example: .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} quarantine --quarantine-days 7\n"
            "Outputs: stdout table or JSON. Exit codes: 0; 1 ledger unreadable.\n"
            f"Related: #9887; docs/runbooks/tmp-retention.md (Purge); {_mod('hygiene', 'tmp_sweep_ledger')}."
        ),
    )
    quarantine.add_argument("--json", action="store_true", help="Print JSON instead of a table (default table).")
    _quarantine_days_argument(quarantine)
    _state_dir_argument(quarantine)
    restore_parser = commands.add_parser(
        "restore",
        help="Rename one quarantined entry back to its original path.",
        description=(
            "Rename a quarantined entry back atomically, never replacing an existing path, "
            "then verify it against its recorded manifest.\n"
            "Use for an entry still held in quarantine (see `quarantine`); not for purged entries, "
            "which are gone, or for anything the sweep never moved."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Example: .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} restore 3f9c2a7b1d04\n"
            "Outputs: stdout JSON result with `verification` (verified, unverified_digest_skipped, mismatch "
            "or unreadable); ledger records restore and restored (or restore_failed).\n"
            "Exit codes: 0 restored and byte-verified; 1 refused, failed, restored but different, or a sweep "
            "holds the ledger; 2 unknown ledger id; 3 restored, but files above the digest limit matched "
            "by size and mtime only (listed in digest_unverified).\n"
            f"Related: #9887; docs/runbooks/tmp-retention.md (Restore); {_mod('hygiene', 'tmp_sweep_ledger')}."
        ),
    )
    restore_parser.add_argument("ledger_id", help="Ledger id from `ledger` or `quarantine` (example 3f9c2a7b1d04).")
    _state_dir_argument(restore_parser)
    return parser


def ledger_main(argv: list[str]) -> int:
    parser = build_ledger_parser()
    args = parser.parse_args(argv)
    ledger = Ledger((args.state_dir or default_state_dir()).expanduser())
    try:
        if args.command == "restore":
            try:
                result = restore(ledger, args.ledger_id)
            except KeyError:
                parser.error(f"unknown ledger id {args.ledger_id!r}")
            print(json.dumps(result, sort_keys=True, indent=2))
            if not result["restored"]:
                return 1
            return {"verified": 0, "unverified_digest_skipped": 3}.get(result.get("verification", ""), 1)
        if args.command == "quarantine":
            if not math.isfinite(args.quarantine_days) or args.quarantine_days <= 0:
                parser.error("--quarantine-days must be finite and positive")
            rows = quarantine_rows(ledger, now=time.time(), quarantine_s=args.quarantine_days * 86400)
            columns = ("ledger_id", "state", "age_days", "allocated_bytes", "purge_after", "present", "original_path")
        else:
            try:
                since = _since(args.since) if args.since else None
                until = _since(args.until, end=True) if args.until else None
            except ValueError:
                parser.error("--since/--until take an ISO date or datetime")
            rows = ledger_rows(
                ledger,
                path=args.path,
                since=since,
                until=until,
                run_id=args.run_id,
                entry_id=args.ledger_id,
                manifest=args.manifest,
            )
            columns = ("at", "event", "ledger_id", "run_id", "original_path", "reason", "outcome", "found", "error")
    except LedgerError as error:
        print(f"ledger unavailable or not durable: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, sort_keys=True, indent=2))
        return 0
    print("| " + " | ".join(columns) + " |")
    print("|" + "---|" * len(columns))
    for row in rows:
        print("| " + " | ".join(_cell(row.get(column, "")) for column in columns) + " |")
    return 0


SUBCOMMANDS = frozenset({"ledger", "quarantine", "restore"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Attribute unmanaged top-level temp entries; quarantine proven ones recoverably and purge expired ones.\n"
            "Use for legacy task residue and, with --unattributed-scratch, quiet hand-made scratch; "
            "also deletes pytest run folders idle for over two hours that no live process holds, "
            "preserving held and unknown ones. Other managed scratch and harness state are excluded. Subcommands ledger, quarantine and restore "
            "inspect and undo removals (see `tmp_sweep ledger --help`)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} --json\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} --unattributed-scratch --summary\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} --unattributed-scratch --apply --summary\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} --temp-root /var/tmp --settled-task-only --summary\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} --batch-state --summary\n"
            f"  .venv/bin/python -m {_mod('hygiene', 'tmp_sweep')} restore <ledger-id>\n"
            "Outputs: stdout inventory (or --summary counts) with ledger location, quarantine and purge totals; "
            "with --apply, appends to the ledger, moves proven entries into quarantine and deletes only "
            "expired, re-verified quarantined entries and inactive, unheld pytest run folders.\n"
            "Exit codes: 0 inventory complete; 1 scan/quarantine/purge errors (including entries kept as "
            "purge_kept_ambiguous until restored or removed by hand) or ledger unavailable; 2 invalid arguments.\n"
            f"Related: #8755, #9737, #9887, #11297; docs/runbooks/tmp-retention.md; {_mod('hygiene', 'retention_engine')}; "
            f"{_mod('hygiene', 'tmp_sweep_ledger')}; the bundled tmp-sweep systemd units."
        ),
    )
    parser.add_argument(
        "--batch-state", action="store_true",
        help="Sweep explicitly marked batch_state scratch with current holds and exact task ownership; unknown state is retained. Uses the existing quarantine window (default off).",
    )
    parser.add_argument(
        "--temp-root",
        type=Path,
        default=None,
        help="System temp area to inventory (default /tmp; example /private/tmp).",
    )
    parser.add_argument(
        "--settled-task-only", action="store_true",
        help="Limit quarantine and purge to settled-task entries and skip the separate pytest pass (default off). "
        "FIFOs require current published write scratch, closed processes and services, a complete holder helper "
        "and --min-age-hours of at least 48. Turns, pauses, embedded Git, shared links and sockets keep FIFO trees.",
    )
    parser.add_argument(
        "--task-root",
        type=Path,
        help="Task-record directory (default shared batch_state/tasks; example fixture/tasks).",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=12,
        help="Task-attributed class: minimum latest-write age (positive hours; default 12; example 24).",
    )
    parser.add_argument(
        "--unattributed-scratch",
        action="store_true",
        help=(
            "Also reap agent-owned top-level files and directories with no task owner once they pass "
            "the scratch age, quiet and liveness gates (default off; #9737)."
        ),
    )
    parser.add_argument(
        "--scratch-age-hours",
        type=float,
        default=24,
        help="Scratch class: minimum age of the top-level entry itself (positive hours; default 24; example 48).",
    )
    parser.add_argument(
        "--scratch-quiet-hours",
        type=float,
        default=24,
        help="Scratch class: no write or change anywhere inside for this long (positive hours; default 24).",
    )
    _quarantine_days_argument(parser)
    parser.add_argument(
        "--digest-limit-mib",
        type=float,
        default=DEFAULT_DIGEST_LIMIT / (1 << 20),
        help=(
            "Manifest SHA-256 only for regular files up to this size (MiB; default 64; larger files are "
            "recorded by size and mtime and reported unverified on restore)."
        ),
    )
    _state_dir_argument(parser)
    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Purge expired quarantine, recheck proofs and quarantine proven entries, and delete inactive "
            "unheld pytest run folders (default dry-run)."
        ),
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json", action="store_true", help="Print machine-readable inventory (default Markdown table)."
    )
    output.add_argument(
        "--summary",
        action="store_true",
        help="Print JSON counts and byte totals only, without entry names (default off).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in SUBCOMMANDS:
        return ledger_main(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.batch_state and (args.temp_root is not None or args.unattributed_scratch):
        parser.error("--batch-state cannot be combined with --temp-root or --unattributed-scratch")
    if args.settled_task_only and (args.batch_state or args.unattributed_scratch):
        parser.error("--settled-task-only cannot be combined with --batch-state or --unattributed-scratch")
    try:
        scratch = (
            ScratchPolicy(min_age_s=args.scratch_age_hours * 3600, quiet_s=args.scratch_quiet_hours * 3600)
            if args.unattributed_scratch
            else None
        )
        if not math.isfinite(args.digest_limit_mib) or args.digest_limit_mib < 0:
            raise ValueError("digest limit must be finite and non-negative")
        report = sweep(
            temp_root=state_paths.batch_state_dir(state_root()) if args.batch_state else args.temp_root or SYSTEM_TEMP_AREAS[0],
            task_root=args.task_root,
            min_age_s=args.min_age_hours * 3600,
            scratch=scratch,
            apply=args.apply,
            state_dir=args.state_dir,
            quarantine_s=args.quarantine_days * 86400,
            digest_limit=int(args.digest_limit_mib * (1 << 20)),
            batch_state=args.batch_state,
            settled_task_only=args.settled_task_only,
        )
    except LedgerError as error:
        # The step in progress stays unconfirmed in the ledger, and the next run reconciles it.
        print(f"ledger unavailable or not durable, run stopped: {error}", file=sys.stderr)
        return 1
    except MachineryConfigError as error:
        parser.error(str(error))
    except (ValueError, OSError):
        parser.error("invalid or unreadable temporary/task area; no deletion authorized")
    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2))
    elif args.summary:
        print(json.dumps(summarize(report), sort_keys=True, indent=2))
    else:
        print("| Entry | Allocated bytes | Task / live PID attribution | Decision | Reason |")
        print("|---|---:|---|---|---|")
        for row in report["rows"] + report.get("pytest_retention", {}).get("rows", []):
            name = json.dumps(row["name"], ensure_ascii=True).replace("|", "\\|")
            owner = row["task"] or ("live process" if row["live_pids"] else "unknown")
            print(f"| {name} | {row['bytes']} | {owner} | {row['decision']} | {row['reason']} |")
        print(
            f"mode={report['mode']} directories={report['directories']} files={report['files']} errors={report['errors']}"
        )
        print(
            f"quarantined={report['quarantined_entries']} quarantine_held={report['quarantine_held_entries']} "
            f"purgeable={report['purgeable_entries']} purged={report['purged_entries']} ledger={report['ledger_path']}"
        )
        print(
            f"bytes_reclaimable={report['bytes_reclaimable']} bytes_reclaimed={report['bytes_reclaimed']} free_bytes={report['free_bytes']} projected_free_bytes={report['projected_free_bytes']}"
        )
        if "pytest_retention" in report:
            print("pytest_retention=" + json.dumps({
                key: value for key, value in report["pytest_retention"].items() if key != "rows"
            }, sort_keys=True))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
