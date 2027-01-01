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
at the start of a later run deletes it only once the window has passed and
the same checks still hold. The default is 24 hours on tmpfs and 7 days
elsewhere. A confirmed tmpfs hold is copied to disk under the same ledger
ID without restarting that window. The recorded scratch of a settled task that was quiet for 12
hours has no such window (#3169, operator decision 2026-12-25). The next run
purges it. One that holds collected files (``collected_files``) stays where it
is, named with its task.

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
import functools
import hashlib
import io
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import (
    MachineryConfigError,
    configured_primary_root,
    configured_product_root,
    configured_repos_root,
    main_checkout_root,
    product_root,
    repos_root,
    state_root,
)
from lu_machinery.common.scratch import (
    DEFAULT_SCRATCH_ROOT,
    fallback_scratch_root,
    resolve_scratch_root,
)
from lu_machinery.common.task_scratch import TaskScratchError, fd_mount_id, mount_points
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
    LedgerPrefix,
    _read_digest,
    audit_time,
    build_manifest,
    default_state_dir,
    digest_unverified,
    manifest_mismatches,
    new_id,
    new_run_id,
    sync_directory,
    unproven_nodes,
    utc_iso,
    validate_state_dir,
)
from lu_machinery.hygiene.tmp_sweep_ledger import (
    parse_iso as parse_iso,
)
from lu_machinery.orchestration.execution_safe_git import run_git
from lu_machinery.orchestration.task_record_store import (
    _JSON_MAX_DEPTH,
    _is_dispatcher_sidecar,
    classify_task_object,
    parse_task_record,
    task_record_path,
)
from lu_machinery.orchestration.worktree_claims import _SUPERSEDED_RECORD_RE
from lu_machinery.storage import topology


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
# Files somebody collects: audio, PDFs and e-books. Matched by name only, so a match may keep a folder, never remove one.
COLLECTED_SUFFIXES = frozenset(
    {".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac", ".pdf", ".epub", ".djvu", ".fb2", ".mobi"}
)
# A smaller one is a test's stand-in: the smallest real one of 447 on the host had 3,566 bytes, the largest stand-in 919.
COLLECTED_MIN_BYTES = 1024  # not-a-parameter: tells a real file from a test stand-in
_PACKAGE_DIRS = frozenset({"site-packages", "node_modules"})
_CACHEDIR_TAG_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
_UV_SDIST_DIR_RE = re.compile(r"^sdists-v\d+$")
# Build, package and VCS cache directories skipped when scanning/hashing collected files (#3198 AC-04).
_COLLECTED_SKIP_DIRS = _PACKAGE_DIRS | frozenset(
    {".git", ".astro", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".npm", "npm-cache", "pip-cache"}
)
_COLLECTED_GIT_TIMEOUT_S = 30  # not-a-parameter: bounded offline cat-file --batch-check per local clone
QUIET_S = 12 * 3600  # not-a-parameter: the sweep's default age floor, and what the next run's purge needs
SYSTEM_TEMP_AREAS = (Path("/tmp"), Path("/private/tmp"), Path("/var/tmp"))
_VAR_TMP, RECOVERY_DIR_NAME, RECOVERY_SCHEMA, RECOVERY_RETENTION_S = SYSTEM_TEMP_AREAS[-1], "cto-scratch-saved", "tmp-sweep-git-recovery.v1", 2 * DEFAULT_QUARANTINE_S
_RECOVERY_SUFFIXES, _DATE_DIR_RE, _GIT_TIMEOUT_S = (".patch", ".untracked.tgz", ".bundle", ".commits.patch"), re.compile(r"^\d{8}$"), 120  # not-a-parameter: bounded per-repo Git timeout
# The sweep's own per-run holding directories. The leading dot already keeps
# them out of candidacy; recovery, not the main scan, reports their entries.
QUARANTINE_PREFIX = ".lu-tmp-sweep-quarantine-"
# Entries that share one process scan, and the content they may hold together: both bound how long
# an entry waits between the scan and its rename. A larger entry gets a batch of its own.
BATCH_ENTRIES = 64  # not-a-parameter: 1,258 files due at once need 20 batches
PURGE_BATCH_S = 10 * 60  # not-a-parameter: maximum lifetime of a purge batch within one locked pass
BATCH_BYTES = 64 << 20  # not-a-parameter: hashed in well under a second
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

    @functools.cached_property
    def resumed_sessions(self) -> set[str]:
        # A resumed CLI may not have opened the transcript yet. Retain only conversation IDs.
        ids: set[str] = set()
        for proc in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                if proc.stat().st_uid == os.geteuid():
                    ids.update(os.fsdecode(m) for m in re.findall(rb"--conversation[=\0]([0-9a-fA-F-]+)\0", (proc / "cmdline").read_bytes()))
        return ids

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
        path.lstat()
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
        if path.is_symlink():
            raise ValueError("symlinked task record")
        raw = path.read_bytes()
        # Large dispatcher receipts need their paths as well as classification.
        # Decode strict UTF-8 once at the store's depth limit. The shared parser
        # still decides nonstandard constants, arrays and all possible task records.
        if _is_dispatcher_sidecar(path):
            constants: list[str] = []
            payload = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH, parse_constant=constants.append)
            if isinstance(payload, dict) and not constants and classify_task_object(path, payload) is None:
                owner = payload.get("task_id")
                if isinstance(owner, str) and owner and owner != stem:
                    build.receipt_owner[stem] = owner
                    record = build.records.get(task_record_path(root, owner).stem)
                    if record is None or record["status"] not in REAPABLE_STATES:
                        build.receipt_refs[stem] = set(_absolute_paths(payload))
                    return
        data = parse_task_record(path, raw)
        if data is None:
            if _carries_task_identity(path, raw):
                raise ValueError("task claim without a record shape")
            return  # Evidence JSON: claims nothing and hides no record.
        if "task_id" in data and data["task_id"] != stem:
            raise ValueError("not a current task record")
    except (OSError, ValueError, RecursionError):
        build.failed.add(stem)
        return
    entry_record: dict[str, Any] = {
        "status": data.get("status"),
        "finished_at": data.get("finished_at"),
        "record_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if data.get("agent") == "agy":
        from lu_machinery.dispatcher.providers.agy import conversation_id
        entry_record["agy_session"] = data.get("conversation_id") or data.get("session_id") or conversation_id(root / f"{stem}.log")
    recorded_scratch = _parse_task_scratch(data.get("task_scratch"))
    if recorded_scratch is not None:
        entry_record["task_scratch"] = recorded_scratch
    build.records[stem] = entry_record
    if data.get("status") not in REAPABLE_STATES:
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
        if name.endswith(".log") and "agy_session" in build.records.get(name[:-4], {}):
            record = name[:-4] + ".json"
            if record not in names:  # Its own event already refreshes both the record and the session.
                _absorb_task_file(root, record, build, listed=False)
            continue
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


_NET_UNIX = Path("/proc/net/unix")
# ``Flags`` column of /proc/net/unix: __SO_ACCEPTCON, set while the socket listens.
_SO_ACCEPTCON = 0x00010000
_NET_UNIX_HEADER = ["Num", "RefCount", "Protocol", "Flags", "Type", "St", "Inode", "Path"]
# One row as the kernel prints it: "%pK: %08X %08X %08X %04X %02X %5lu", then a single
# space and the bound path when there is one. The path is kept byte for byte,
# leading whitespace included.
_NET_UNIX_ROW = re.compile(
    r"(\S+): ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{4}) ([0-9A-Fa-f]{2}) +(\d+)(?: (.*))?",
    re.DOTALL,
)


def _process_vanished(entry: Path) -> bool:
    """Return True only when ``/proc/<pid>`` itself is gone (the process exited)."""
    try:
        entry.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _process_state(entry: Path) -> str | None:
    """Return the scheduler state letter from ``/proc/<pid>/stat``, or ``None`` if unreadable."""
    try:
        blob = (entry / "stat").read_bytes()
    except OSError:
        return None
    _, _, tail = blob.rpartition(b")")
    fields = tail.split()
    return fields[0].decode("ascii", errors="replace") if fields else None


def _unix_socket_tables(net_unix: Path | None = None) -> tuple[frozenset[str], frozenset[str]] | None:
    """Return ``(listening, active)`` bound paths from ``/proc/net/unix``, or ``None`` when unknown."""
    source = _NET_UNIX if net_unix is None else net_unix
    try:
        raw = source.read_bytes()
    except OSError:
        return None
    if not raw.endswith(b"\n"):
        return None
    lines = raw.decode("utf-8", errors="surrogateescape").split("\n")[:-1]
    if len(lines) < 2 or lines[0].split() != _NET_UNIX_HEADER:
        return None
    paths: set[str] = set()
    active: set[str] = set()
    for line in lines[1:]:
        row = _NET_UNIX_ROW.fullmatch(line)
        if row is None:
            return None
        bound = row.group(8)
        if not bound:
            continue
        active.add(bound)
        if bound.startswith("/"):
            active.add(os.path.realpath(bound))
        if not int(row.group(4), 16) & _SO_ACCEPTCON:
            continue
        paths.add(bound)
        if bound.startswith("/"):
            paths.add(os.path.realpath(bound))
    return frozenset(paths), frozenset(active)


def listening_socket_paths(net_unix: Path | None = None) -> frozenset[str] | None:
    """Return the bound paths of every listening Unix socket, or ``None`` when unknown."""
    return tables[0] if (tables := _unix_socket_tables(net_unix)) is not None else None


def socket_node_listening(node: Path, listeners: frozenset[str]) -> bool:
    """Return True when the socket file ``node`` may be a bound listener."""
    if str(node) in listeners or os.path.realpath(node) in listeners:
        return True
    return any(not bound.startswith("/") and bound.rpartition("/")[2] == node.name for bound in listeners)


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
        # Multiple mappings and descriptors for the same path are one holder.
        for target in dict.fromkeys(targets):
            if target.startswith("/"):
                references.append((int(entry.name), Path(target.removesuffix(" (deleted)"))))
    return references, complete


# The privileged holder probe (TMPSWEEP-PRIVILEGE-1116): a root-owned helper that reads every
# process and prints in-use paths. Deletion stays unprivileged.
HOLDER_PROBE_ENV = "LU_TMP_SWEEP_HOLDER_PROBE"
# The helper stops itself after 60 seconds; the margin lets it report that itself.
HOLDER_PROBE_TIMEOUT_S = 90.0
# The first helper version printed paths in these areas only; the current one prints every held path.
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
    absolute and normalized. A path the kernel shows as deleted is held both as
    printed and without the marker.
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
        references.append((pid, Path(text)))
        if text.endswith(" (deleted)"):
            references.append((pid, Path(text.removesuffix(" (deleted)"))))
    return tuple(references)


def holder_probe(location: Path) -> HolderProbe:
    """Run the configured holder probe for ``location``; anything short of a clean run fails closed.

    The command comes from ``LU_TMP_SWEEP_HOLDER_PROBE``, split like a shell
    word list and run without a shell, with no input, under a timeout. Only
    exit status 0 with well-formed output is ``complete``. Outside the helper's
    first areas the output must also hold a path outside them, as every
    whole-host scan does; without one the helper may not have looked there.
    """
    command = os.environ.get(HOLDER_PROBE_ENV)
    if command is None:
        return HolderProbe("unset")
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
    if not _probe_covers(location) and all(
        any(path == area or area in path.parents for area in HOLDER_PROBE_AREAS) for _, path in references
    ):
        return HolderProbe("out_of_scope", "location_outside_probe_areas")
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
        if result.returncode:
            return None
        return {
            Path(os.fsdecode(field[9:])).resolve()
            for field in result.stdout.split(b"\0")
            if field.startswith(b"worktree ")
        }
    except (OSError, subprocess.SubprocessError):
        return None


def _path_under(child: Path, parent: Path) -> bool:
    return child.anchor == parent.anchor and child.parts[: len(parent.parts)] == parent.parts
def _host_worktrees(worktree_root: Path, *, include_host_repos: bool) -> tuple[set[Path] | None, tuple[Path, ...]]:
    repos = [worktree_root.resolve()]
    if include_host_repos:
        from lu_machinery.host_context import HostContext, HostContextError, load_host_context
        with contextlib.suppress(HostContextError, OSError):
            ctx = load_host_context(role="state")
            repos.extend(p for c in (ctx.repos.values() if isinstance(ctx, HostContext) else ()) if (p := c.resolve()) not in repos and (p / ".git").exists())
    parts = [registered_worktrees(r) for r in repos]
    return (None, ()) if any(p is None for p in parts) else (set().union(*(p for p in parts if p)), tuple(r / ".git" for r in repos if (r / ".git").is_dir()))


_DirSig = tuple[int, int, int, int, str]


@dataclass
class _BorrowerState:
    """Metadata from the last full borrower walk used by incremental per-folder rechecks."""

    unreadable: list[str] = field(default_factory=list)
    alt_files: set[Path] = field(default_factory=set)
    dir_sigs: dict[str, _DirSig] = field(default_factory=dict)

    def clear(self) -> None:
        self.unreadable.clear()
        self.alt_files.clear()
        self.dir_sigs.clear()

    def clone(self) -> _BorrowerState:
        return _BorrowerState(list(self.unreadable), set(self.alt_files), dict(self.dir_sigs))


_Alternates = tuple[list[tuple[Path, Path]], bool]
_BorrowerCheck = _Alternates | Callable[[], _Alternates] | None
_BorrowerCache = dict[frozenset[Path], tuple[_Alternates, float, _BorrowerState]]
_EMPTY_DIR_LINK_FS = frozenset({"ext4", "xfs", "tmpfs"})
_BORROWER_STATE = _BorrowerState()
_BORROWER_UNREADABLE = _BORROWER_STATE.unreadable


def _dir_sig(st: os.stat_result, scan_root: str) -> _DirSig:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, scan_root)


def _read_alternates(alt: Path) -> list[tuple[Path, Path]]:
    if not stat.S_ISREG(alt.lstat().st_mode):
        raise OSError("non-regular alternates")
    base = alt.parent.parent
    return [
        (alt.resolve(), f)
        for s in (ln.strip().strip('"') for ln in alt.read_text(errors="surrogateescape").splitlines() if ln.strip() and not ln.strip().startswith("#"))
        for f in _reference_forms(str(Path(s) if os.path.isabs(s) else base / s))
    ]


def _provably_empty_unreadable_dir(path: str, owner: int, fs_types: dict[int, str | None]) -> bool:
    if owner == 0:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if (
        not stat.S_ISDIR(st.st_mode)
        or st.st_uid != owner
        or stat.S_IMODE(st.st_mode) != 0
        or st.st_nlink != 2
        or Path(path).name in {"objects", "info"}
    ):
        return False
    if st.st_dev not in fs_types:
        fs_types[st.st_dev] = topology._fs_type_for_path(Path(path))
    return fs_types[st.st_dev] in _EMPTY_DIR_LINK_FS


def _read_objects_alternates(
    objects_dir: str, pairs: list[tuple[Path, Path]], state: _BorrowerState, scan_root: str,
) -> bool:
    info_dir = Path(objects_dir) / "info"
    with contextlib.suppress(OSError):
        info_st = info_dir.lstat()
        if stat.S_ISDIR(info_st.st_mode):
            state.dir_sigs[os.fspath(info_dir)] = _dir_sig(info_st, scan_root)
    alt = info_dir / "alternates"
    try:
        items = _read_alternates(alt)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        state.unreadable.append(os.fspath(alt))
        return False
    state.alt_files.add(alt)
    pairs.extend(items)
    return True


def _walk_borrower_dir(
    scan_root: str,
    start: str,
    dev: int,
    owner: int,
    fs_types: dict[int, str | None],
    pairs: list[tuple[Path, Path]],
    state: _BorrowerState,
    *,
    skip_unchanged: dict[str, _DirSig] | None = None,
    skip_quarantine: bool = False,
) -> bool:
    complete = True
    pending = [start]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for e in entries:
                    if skip_quarantine and current == scan_root and e.name.startswith((QUARANTINE_PREFIX, _TRANSFER_PREFIX)):
                        continue
                    try:
                        # Use the directory entry type to skip ordinary files. Only
                        # directories can lead to an objects/info/alternates file.
                        if not e.is_dir(follow_symlinks=False):
                            continue
                        st = e.stat(follow_symlinks=False)
                        if stat.S_ISDIR(st.st_mode) and st.st_dev == dev and st.st_uid == owner:
                            sig = _dir_sig(st, scan_root)
                            if skip_unchanged is not None and skip_unchanged.get(e.path) == sig:
                                continue
                            state.dir_sigs[e.path] = sig
                            if e.name != "objects":
                                pending.append(e.path)
                            elif not _read_objects_alternates(e.path, pairs, state, scan_root):
                                complete = False
                    except OSError as exc:
                        if not isinstance(exc, FileNotFoundError):
                            complete = False
                            state.unreadable.append(e.path)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                continue
            if (
                isinstance(exc, PermissionError)
                and current != scan_root
                and _provably_empty_unreadable_dir(current, owner, fs_types)
            ):
                continue
            complete = False
            state.unreadable.append(current)
    return complete


def _recheck_borrowers(
    cached: _Alternates,
    *,
    host_alt: tuple[Path, ...] = (),
    state: _BorrowerState | None = None,
) -> tuple[_Alternates, list[str]]:
    """Re-read discovered/host alternates and incrementally rescan any changed directory in the scanned tree."""
    if not cached[1]:
        return cached, []
    pairs = list(cached[0])
    seen = set(pairs)
    complete, unreadable = True, []
    if state is not None and state.dir_sigs:
        owner = os.geteuid()
        fs_types: dict[int, str | None] = {}
        removed: list[str] = []
        changed: list[tuple[str, _DirSig]] = []
        for d_path, old_sig in state.dir_sigs.items():
            try:
                st = os.lstat(d_path)
            except (FileNotFoundError, NotADirectoryError):
                removed.append(d_path)
                continue
            except OSError:
                complete = False
                unreadable.append(d_path)
                continue
            if not stat.S_ISDIR(st.st_mode):
                removed.append(d_path)
                continue
            new_sig = _dir_sig(st, old_sig[4])
            if new_sig != old_sig:
                changed.append((d_path, new_sig))
        for d_path in removed:
            state.dir_sigs.pop(d_path, None)
        for d_path, new_sig in changed:
            dev, _, _, _, scan_root = new_sig
            sub_pairs: list[tuple[Path, Path]] = []
            sub_state = _BorrowerState()
            d_obj = Path(d_path)
            if d_obj.name == "objects":
                sub_ok = _read_objects_alternates(d_path, sub_pairs, sub_state, scan_root)
            elif d_obj.name == "info" and d_obj.parent.name == "objects":
                sub_ok = _read_objects_alternates(os.fspath(d_obj.parent), sub_pairs, sub_state, scan_root)
            else:
                sub_ok = _walk_borrower_dir(
                    scan_root, d_path, dev, owner, fs_types, sub_pairs, sub_state,
                    skip_unchanged=state.dir_sigs, skip_quarantine=True,
                )
            state.alt_files.update(sub_state.alt_files)
            for item in sub_pairs:
                if item not in seen:
                    seen.add(item)
                    pairs.append(item)
            if sub_ok:
                state.dir_sigs.update(sub_state.dir_sigs)
                state.dir_sigs[d_path] = new_sig
            else:
                complete = False
                unreadable.extend(sub_state.unreadable)
    alts = {a for a, _ in cached[0]} | {g / "objects" / "info" / "alternates" for g in host_alt}
    if state is not None:
        alts |= state.alt_files
    for alt in sorted(alts):
        try:
            items = _read_alternates(alt)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            complete = False
            unreadable.append(os.fspath(alt))
            continue
        if state is not None:
            state.alt_files.add(alt)
        for item in items:
            if item not in seen:
                seen.add(item)
                pairs.append(item)
    return (pairs, complete), unreadable


def borrowed_object_targets(root: Path, extra_roots: tuple[Path, ...] = ()) -> tuple[list[tuple[Path, Path]], bool]:
    """Read ``objects/info/alternates`` below ``root`` and ``extra_roots``; unreadable own-user entries fail closed."""
    _BORROWER_STATE.clear()
    pairs: list[tuple[Path, Path]] = []
    complete, owner = True, os.geteuid()
    fs_types: dict[int, str | None] = {}
    for scan_root in (root, *extra_roots):
        root_str = os.fspath(scan_root)
        try:
            st_root = scan_root.lstat()
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                complete = False
                _BORROWER_STATE.unreadable.append(root_str)
            continue
        _BORROWER_STATE.dir_sigs[root_str] = _dir_sig(st_root, root_str)
        if not _walk_borrower_dir(
            root_str, root_str, st_root.st_dev, owner, fs_types, pairs, _BORROWER_STATE,
        ):
            complete = False
    return pairs, complete
def _is_borrowed(resolved: Path, alternates: tuple[list[tuple[Path, Path]], bool] | None) -> bool:
    return alternates is not None and any(not _path_under(a, resolved) and (_path_under(t, resolved) or _path_under(resolved, t)) for a, t in alternates[0])
def _git_run(cwd: Path, *args: str, binary: bool = False) -> subprocess.CompletedProcess[Any]:
    return run_git(list(args), cwd=cwd, capture_output=True, text=not binary, errors=None if binary else "surrogateescape", check=False, timeout=_GIT_TIMEOUT_S, integrity=True)


def _plain_git(directory: Path, *, bare: bool) -> bool:
    """Recognize ordinary local Git layouts for a provisional hold only. Defer anything else to Git."""
    def read(name: str) -> bytes:
        fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return b""
            data = os.read(fd, 4096)
            return data if len(data) == info.st_size else b""
        finally:
            os.close(fd)

    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return False
        for name in ("commondir", "worktrees", "config.worktree"):
            try:
                (directory / name).lstat()
            except FileNotFoundError:
                continue
            return False
        if not all(stat.S_ISDIR((directory / name).lstat().st_mode) for name in ("objects", "refs")):
            return False
        # Accept the simple config that init writes and plain identity,
        # remote and branch settings. Even a malformed trailing line must
        # defer to Git, which can veto the tree before a collected-file hold.
        config = re.fullmatch(
            rb"\[core\]\n\trepositoryformatversion = 0\n\tfilemode = (?:true|false)\n"
            rb"\tbare = (true|false)\n(?:\tlogallrefupdates = true\n)?"
            rb'(?:\[(?:user|(?:remote|branch) "[\w./-]+")\]\n'
            rb'(?:\t(?:name|email|url|fetch|remote|merge) = [\w .+/@:*=\-]+\n)*)*',
            read("config"),
        )
        return (config is not None and (config[1] == b"true") == bare
                and re.fullmatch(rb"(?:ref: refs/heads/[a-zA-Z0-9_/-]+|[0-9a-f]{40})\n", read("HEAD")) is not None)
    except OSError:
        return False


def _is_uv_cache_git_marker(dot_git: Path, root: Path, device: int) -> bool:
    """True only for uv's empty regular ``.git`` marker inside ``<cache>/sdists-v<N>/`` with a valid ``CACHEDIR.TAG``."""
    if dot_git.name != ".git":
        return False
    bucket = dot_git.parent
    cache_dir = bucket.parent
    if bucket == root or not _UV_SDIST_DIR_RE.fullmatch(bucket.name) or not _path_under(cache_dir, root):
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        for directory in (bucket, cache_dir):
            dir_st = directory.lstat()
            if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_dev != device:
                return False
        git_fd = os.open(dot_git, flags)
        try:
            git_st = os.fstat(git_fd)
            if not stat.S_ISREG(git_st.st_mode) or git_st.st_dev != device or git_st.st_size != 0 or os.read(git_fd, 1):
                return False
        finally:
            os.close(git_fd)
        tag_fd = os.open(cache_dir / "CACHEDIR.TAG", flags)
        try:
            tag_st = os.fstat(tag_fd)
            if not stat.S_ISREG(tag_st.st_mode) or tag_st.st_dev != device:
                return False
            return os.read(tag_fd, len(_CACHEDIR_TAG_SIGNATURE)) == _CACHEDIR_TAG_SIGNATURE
        finally:
            os.close(tag_fd)
    except OSError:
        return False


def _looks_bare(names: list[str]) -> bool:
    # Losing any one of these must not turn a damaged repository into plain scratch.
    return ("objects" in names or "refs" in names) and len({"HEAD", "objects", "refs", "config"}.intersection(names)) >= 3


def _find_git_repos(path: Path, *, allow_stub: bool = False, screen: bool = False) -> tuple[list[Path], str | None]:
    """Locate Git repos below ``path``; refuse external worktrees (both directions) and invalid ``.git``."""
    resolved_root, repos = path.resolve(), []
    try:
        dev, pending = path.lstat().st_dev, [path]
        while pending:
            cand: Path | None = None
            if os.path.lexists(ge := (cur := pending.pop()) / ".git") and not _is_uv_cache_git_marker(ge, path, dev):
                if stat.S_ISREG((st := ge.lstat()).st_mode):
                    first = next(iter(ge.read_text(errors="surrogateescape").splitlines()), "")
                    target = (Path(raw) if os.path.isabs(raw := first.split(":", 1)[1].strip()) else cur / raw).resolve() if first.startswith("gitdir:") else None
                    if target is not None and target.exists() and not _path_under(target, resolved_root):
                        return [], "registered_worktree"
                    if not (target and target.exists()) and not allow_stub:
                        return [], "git_metadata"
                    cand = cur if (target and target.exists()) else None
                elif not stat.S_ISDIR(st.st_mode):
                    return [], "git_metadata"
                elif screen and _plain_git(ge, bare=False):
                    repos.append(cur)
                else:
                    cand = cur
            elif ((cur / "objects").is_dir() or (cur / "refs").is_dir()) and _looks_bare(os.listdir(cur)):
                if (not (cur / "HEAD").is_file() or (cur / "HEAD").is_symlink()
                        or not all(stat.S_ISDIR((cur / name).lstat().st_mode) for name in ("objects", "refs"))):
                    return [], "git_metadata"
                if screen and _plain_git(cur, bare=True):
                    repos.append(cur)
                    continue
                layout = _git_run(cur, "rev-parse", "--is-bare-repository")
                if layout.returncode or layout.stdout.strip() != "true":
                    return [], "git_metadata"
                cand = cur
            if cand is not None:
                # Fixture repositories often have an unborn branch. Check that first,
                # retaining the existing detached-HEAD fallback and worktree veto.
                ok = (
                    _git_run(cand, "symbolic-ref", "--quiet", "HEAD").returncode == 0
                    or _git_run(cand, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
                ) and (wt_res := _git_run(cand, "worktree", "list", "--porcelain")).returncode == 0
                if not ok and (not allow_stub or not os.path.lexists(ge)):
                    return [], "git_metadata"
                if ok and any(os.path.lexists(wt := Path(ln[9:])) and not _path_under(wt.resolve(), resolved_root) for ln in wt_res.stdout.splitlines() if ln.startswith("worktree ")):
                    return [], "registered_worktree"
                if ok:
                    repos.append(cand)
                if not os.path.lexists(cur / ".git"):
                    continue
            with os.scandir(cur) as entries:
                pending.extend(Path(e.path) for e in entries if e.name != ".git" and e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_dev == dev)
    except (OSError, subprocess.SubprocessError):
        return [], "git_metadata"
    return sorted(repos), None
def _reg_digest(path: Path, *, sync: bool = False) -> tuple[str, int]:
    if not stat.S_ISREG((st := path.lstat()).st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    if sync:
        with open(path, "rb") as fh:
            os.fsync(fh.fileno())
    return _read_digest(path, st), st.st_size
def _save_bytes(dest: Path, data: bytes) -> dict[str, Any]:
    with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "wb") as fh:
        fh.write(data)
        os.fsync(fh.fileno())
    return {"name": dest.name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
def _verify_recovery_bundle(saved_dir: Path, expected_sha256: str) -> bool:
    try:
        st, mp = saved_dir.lstat(), saved_dir / "manifest.json"
        data = json_depth.loads(mp.read_bytes(), max_depth=json_depth.MAX_DEPTH_CEILING) if stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and _reg_digest(mp)[0] == expected_sha256 else None
        return isinstance(data, dict) and data.get("schema") == RECOVERY_SCHEMA and data.get("complete") is True and isinstance(files := data.get("files"), list) and bool(files) and all(isinstance(i, dict) and isinstance(i.get("name"), str) and "/" not in i["name"] and i["name"] not in {"", ".", ".."} and _reg_digest(saved_dir / i["name"]) == (i.get("sha256"), i.get("bytes")) for i in files)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _bare_partial(repo: Path) -> bool:
    # Config and pack markers identify the layout only. Neither proves publication.
    settings = _git_run(repo, "config", "--name-only", "--get-regexp",
                        r"^(remote\..*\.(promisor|partialclonefilter)|extensions\.partialclone)$")
    if settings.returncode not in (0, 1):
        raise ValueError("unreadable config")
    return settings.returncode == 0 or any((repo / "objects/pack").glob("*.promisor"))


def _bundle_pack_intact(bundle: Path, obj_fmt: str) -> bool:
    """Git bundle verify checks prerequisites but accepts a truncated pack."""
    digest = hashlib.new(obj_fmt, usedforsecurity=False)
    with bundle.open("rb") as stream:
        while (line := stream.readline()) and line != b"\n":
            pass
        if not line or stream.read(4) != b"PACK":
            return False
        digest.update(b"PACK")
        trailer = b""
        while chunk := stream.read(io.DEFAULT_BUFFER_SIZE):
            data = trailer + chunk
            digest.update(data[:-digest.digest_size])
            trailer = data[-digest.digest_size:]
        return digest.digest() == trailer


def _partial_refs(repo: Path) -> bytes:
    refs = _git_run(repo, "show-ref", "--head", binary=True)
    if refs.returncode or refs.stderr or not isinstance(refs.stdout, bytes) or not refs.stdout:
        raise ValueError("unreadable refs")
    return refs.stdout


def _published_bases(path: Path, repo: Path, tips: tuple[str, ...]) -> tuple[str, ...]:
    """Exclude only commits independently reachable from registered clones' remote-tracking refs."""
    history = _git_run(repo, "rev-list", "--parents", *tips)
    if history.returncode or history.stderr or (repo / "shallow").exists() or (repo / "info/grafts").exists():
        raise ValueError("incomplete history")
    parents = {oid: rest for oid, *rest in map(str.split, history.stdout.splitlines())}
    published: set[str] = set()
    for clone in local_git_clones():
        if _path_under(clone.resolve(), path.resolve()) or (git_dir := _clone_git_dir(clone)) is None:
            continue
        if (git_dir / "info/grafts").exists():
            continue
        remote = _git_run(clone, "rev-list", "--remotes")
        if not remote.returncode and not remote.stderr:
            published.update(parents.keys() & remote.stdout.splitlines())
        if len(published) == len(parents):
            break
    # Keep the argument list proportional to branch tips, not history length.
    ancestors = {parent for oid in published for parent in parents[oid]}
    if not published or not ancestors <= published:
        raise ValueError("publication unproven")
    return tuple(sorted(published - ancestors))


def _has_partial_clone_config(repo: Path) -> bool:
    """True only when Git settings declare a promisor remote or ``extensions.partialclone``."""
    promisor = _git_run(repo, "config", "--type=bool", "--get-regexp", r"^remote\..+\.promisor$")
    ext = _git_run(repo, "config", "--get-all", "extensions.partialclone")
    if promisor.returncode not in (0, 1) or promisor.stderr or ext.returncode not in (0, 1) or ext.stderr:
        return False
    return (
        (promisor.returncode == 0 and any(ln.endswith(" true") for ln in promisor.stdout.splitlines()))
        or (ext.returncode == 0 and any(ln.strip() for ln in ext.stdout.splitlines()))
    )


def _missing_promised_objects(repo: Path, rev_args: tuple[str, ...]) -> bool:
    """True only when a configured partial clone fails cleanly because promised objects are absent."""
    if not _has_partial_clone_config(repo):
        return False
    missing = _git_run(repo, "rev-list", "--objects", "--missing=print", *rev_args)
    if missing.returncode or missing.stderr or not any(ln.startswith("?") for ln in missing.stdout.splitlines()):
        return False
    allowed = _git_run(repo, "rev-list", "--objects", "--missing=allow-promisor", *rev_args)
    return allowed.returncode == 0 and not allowed.stderr


def _check_partial_history(repo: Path, tips: tuple[str, ...], stashes: list[str]) -> None:
    """Hold commits left behind by a reset, even when bare reflogs are disabled."""
    covered = stashes if len(stashes) > 1 else []
    history = _git_run(repo, "rev-list", *tips, *covered)
    # Git warns about absent promised blobs even on success. Enumerate
    # present objects only and reject missing or unreadable records.
    objects = _git_run(repo, "cat-file", "--batch-all-objects", "--unordered",
                       "--batch-check=%(objecttype) %(objectname)")
    if history.returncode or history.stderr or objects.returncode or not objects.stdout:
        raise ValueError("unreadable history")
    commits = set(history.stdout.splitlines())
    for line in objects.stdout.splitlines():
        kind, _, oid = line.partition(" ")
        if kind in {"blob", "tree", "tag"} or (kind == "commit" and oid in commits):
            continue
        raise ValueError("uncovered history")


def _save_unpublished_git(path: Path, repos: list[Path], recovery_dir: Path, *, run_id: str, now: float, session: str | None = None) -> tuple[Path | None, str | None, str | None]:
    """Save and verify unpublished Git work under ``<recovery_dir>/<YYYYMMDD>/``; fail closed on any error."""
    staging, saved_files, repo_set, slug = None, [], {r.resolve() for r in repos}, re.sub(r"[^A-Za-z0-9._-]+", "_", path.name)[:80] or "scratch"

    def archive(staging: Path, repo: Path, tag: str, untracked: list[str]) -> None:
        tgz, expected = staging / f"{tag}.untracked.tgz", {}
        with tarfile.open(tgz, "w:gz", dereference=False) as tar:
            for rel in sorted(untracked):
                if os.path.isabs(rel) or ".." in Path(rel).parts or not (stat.S_ISREG((st := (full := repo / rel).lstat()).st_mode) or stat.S_ISLNK(st.st_mode)):
                    raise ValueError("unsafe untracked entry")
                expected[rel] = ("file", _read_digest(full, st)) if stat.S_ISREG(st.st_mode) else ("symlink", os.readlink(full))
                tar.add(full, arcname=rel, recursive=False)
        saved_files.append({"name": tgz.name, **dict(zip(("sha256", "bytes"), _reg_digest(tgz, sync=True), strict=True))})
        with tarfile.open(tgz, "r:gz") as tar:
            if {m.name: (("file", hashlib.file_digest(s, "sha256").hexdigest()) if m.isfile() and (s := tar.extractfile(m)) else ("symlink", m.linkname)) for m in tar.getmembers() if m.isfile() or m.issym()} != expected:  # type: ignore[arg-type]
                raise ValueError("untracked archive mismatch")
        if session:
            saved_files[-1]["members"] = sorted(expected)

    def start() -> Path:
        day_dir = recovery_dir / datetime.fromtimestamp(now, UTC).strftime("%Y%m%d")
        day_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = day_dir / f".staging-{slug}-{new_id()}"
        os.mkdir(dest, 0o700)
        return dest

    stage = "archive"
    partial_refs: dict[Path, bytes] = {}
    incomplete_partial = False
    try:
        if session and path not in repo_set:
            loose, pending = [], [path]
            while pending:
                for child in pending.pop().iterdir():
                    if stat.S_ISDIR(child.lstat().st_mode):
                        if child not in repo_set:
                            pending.append(child)
                    elif not (child.parent.name == "__pycache__" and child.suffix == ".pyc"):
                        loose.append(str(child.relative_to(path)))
            if loose:
                staging = start()
                archive(staging, path, "session", loose)
        for idx, repo in enumerate(repos):
            stage = "inspection"
            bare, has_head, gdir_res = _git_run(repo, "rev-parse", "--is-bare-repository").stdout.strip() == "true", _git_run(repo, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0, _git_run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if gdir_res.returncode != 0 or (not has_head and _git_run(repo, "symbolic-ref", "--quiet", "HEAD").returncode != 0):
                raise ValueError("corrupt repo")
            gdir = Path(gdir_res.stdout.strip())
            obj_fmt = _git_run(repo, "rev-parse", "--show-object-format").stdout.strip()
            tips = ("--all", "HEAD") if has_head else ("--all",)
            rev_args = (*tips, "--not", "--remotes")
            bases: tuple[str, ...] = ()
            if bare and _bare_partial(repo):
                stage = "refs"
                partial_refs[repo] = _partial_refs(repo)
                stage = "publication"
                bases = _published_bases(path, repo, tips)
                rev_args = (*tips, "--not", *bases)
                stage = "objects"
                # A blobless clone must still have its trees, and all objects
                # outside the published base must be available offline.
                trees = _git_run(repo, "rev-list", "--objects", "--filter=blob:none", "--quiet", *tips)
                if trees.returncode or trees.stderr:
                    if _missing_promised_objects(repo, tips):
                        incomplete_partial = True
                        continue
                    raise ValueError("incomplete trees")
            walk = ("--objects", "--no-object-names") if bases else ()
            lone_res = _git_run(repo, "rev-list", *walk, *rev_args)
            d_res = u_res = None
            if not bare:
                empty = ("6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"
                         if obj_fmt == "sha256" else "4b825dc642cb6eb9a060e54bf8d69288fbee4904")
                d_res = _git_run(repo, "diff-index", "-p", "--binary", "HEAD" if has_head else empty, binary=True)
                u_res = _git_run(repo, "ls-files", "-o", *(() if session else ("--exclude-standard",)), "-z", binary=True)
            if lone_res.returncode != 0 or (bases and lone_res.stderr) or (d_res and d_res.returncode != 0) or (u_res and u_res.returncode != 0):
                if bases and _missing_promised_objects(repo, rev_args):
                    incomplete_partial = True
                    continue
                raise ValueError("git inspection failed")
            lone, diff_bytes = [ln for ln in lone_res.stdout.splitlines() if ln.strip()], (d_res.stdout if d_res else b"")
            untracked = [x for x in ([os.fsdecode(p) for p in u_res.stdout.split(b"\0") if p] if u_res else []) if not (x.endswith("/") and (repo / x).resolve() in repo_set)]
            stashes = list(dict.fromkeys(p[1] for ln in slog.read_text(errors="surrogateescape").splitlines() if len(p := ln.split()) >= 2 and p[1].strip("0") and _git_run(repo, "cat-file", "-t", p[1]).stdout.strip() == "commit")) if (slog := gdir / "logs" / "refs" / "stash").is_file() and not slog.is_symlink() else []
            if bases:
                stage = "uncovered_history"
                _check_partial_history(repo, tips, stashes)
            if not (lone or diff_bytes or untracked or len(stashes) > 1):
                continue
            stage = "archive"
            if staging is None:
                staging = start()
            tag = f"{idx:02d}-{re.sub(r'[^A-Za-z0-9._-]+', '_', repo.relative_to(path).as_posix())[:60]}"
            if diff_bytes:
                saved_files.append(_save_bytes(staging / f"{tag}.patch", diff_bytes))
            if untracked:
                archive(staging, repo, tag, untracked)
            if lone:
                stage = "bundle_create"
                bundle = staging / f"{tag}.bundle"
                if _git_run(repo, "bundle", "create", str(bundle), *rev_args).returncode:
                    raise ValueError("bundle failed")
                stage = "bundle_verify"
                if _git_run(repo, "bundle", "verify", str(bundle)).returncode:
                    raise ValueError("invalid bundle")
                if bases:
                    heads = _git_run(repo, "bundle", "list-heads", str(bundle), binary=True)
                    local = set(lone_res.stdout.encode().splitlines())
                    expected = {line for line in partial_refs[repo].splitlines() if line.split()[0] in local}
                    if (heads.returncode or not expected or not expected <= set(heads.stdout.splitlines())
                            or not _bundle_pack_intact(bundle, obj_fmt)):
                        raise ValueError("incomplete bundle")
                saved_files.append({"name": bundle.name, **dict(zip(("sha256", "bytes"), _reg_digest(bundle, sync=True), strict=True))})
            if len(stashes) > 1:
                stage = "stash_bundle"
                tb = staging / f".stash-{idx:02d}"
                try:
                    for rel_f, txt in (("HEAD", "ref: refs/heads/main\n"), ("config", f"[core]\n\trepositoryformatversion = {int(obj_fmt == 'sha256')}\n\tbare = true\n" + ("[extensions]\n\tobjectFormat = sha256\n" if obj_fmt == "sha256" else "")), ("objects/info/alternates", f"{gdir / 'objects'}\n"), *((f"refs/stashes/{si}", f"{sha}\n") for si, sha in enumerate(stashes))):
                        (tb / rel_f).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        (tb / rel_f).write_text(txt)
                    sb = staging / f"{tag}.stashes.bundle"
                    exclude = ("--not", *bases) if bases else ()
                    if (_git_run(tb, "bundle", "create", str(sb), "--all", *exclude).returncode
                            or _git_run(repo, "bundle", "verify", str(sb)).returncode
                            or (bases and not _bundle_pack_intact(sb, obj_fmt))):
                        raise ValueError("stash bundle failed")
                    saved_files.append({"name": sb.name, **dict(zip(("sha256", "bytes"), _reg_digest(sb, sync=True), strict=True))})
                finally:
                    shutil.rmtree(tb, ignore_errors=True)
        stage = "refs_changed"
        if any(_partial_refs(repo) != refs for repo, refs in partial_refs.items()):
            raise ValueError("refs changed")
        if incomplete_partial:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            return None, None, "partial_clone_incomplete"
        if staging is None:
            return None, None, None
        stage = "manifest"
        m_info = _save_bytes(staging / "manifest.json", (json.dumps({"schema": RECOVERY_SCHEMA, "complete": True, "created_at": utc_iso(now), "run_id": run_id, "source_name": session or path.name, "files": saved_files}, sort_keys=True) + "\n").encode())
        sync_directory(staging)
        _rename_path(staging, dest := staging.parent / f"{slug}-{new_id()}")
        return (dest, m_info["sha256"], None) if _verify_recovery_bundle(dest, m_info["sha256"]) else (None, None, stage)
    except (OSError, subprocess.SubprocessError, tarfile.TarError, ValueError):
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        return None, None, stage
def expire_recovery_dir(recovery_dir: Path, *, now: float, retention_s: float, tasks: TaskInventory, references: list[tuple[int, Path]], process_complete: bool, repo_root: Path, apply: bool) -> dict[str, Any]:
    """Expire verified ``YYYYMMDD`` recovery children (sweep or legacy CTO saved scratch) past ``retention_s``."""
    out: dict[str, Any] = dict.fromkeys(("expired_entries", "expired_bytes", "would_expire_entries", "would_expire_bytes", "kept_entries", "errors"), 0)
    reasons: Counter[str] = Counter()
    if os.path.lexists(recovery_dir):
        try:
            st, owner, rec_res, batch_dir = recovery_dir.lstat(), os.geteuid(), recovery_dir.resolve(), state_paths.batch_state_dir(repo_root.resolve())
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner:
                raise ValueError("invalid recovery root")
            holds, pid_index = (load_holds(batch_state_retention.RETENTION_LIST) if _path_under(rec_res, batch_dir) else []), _pid_index_for(references)
            for child in (c for c in sorted(recovery_dir.iterdir()) if _DATE_DIR_RE.match(c.name)):
                try:
                    day_end = datetime.strptime(child.name, "%Y%m%d").replace(tzinfo=UTC).timestamp() + 86400
                except ValueError:
                    continue
                c_st, res, allocated, c_rel = child.lstat(), child.resolve(), 0, (child.resolve().relative_to(batch_dir).parts if holds and _path_under(child.resolve(), batch_dir) else ())
                keep: str | None = ("recovery_unverified_content" if not stat.S_ISDIR(c_st.st_mode) or c_st.st_uid != owner else "recovery_held" if c_rel and any(c_rel[: len(h["parts"])] == h["parts"] or h["parts"][: len(c_rel)] == c_rel for h in holds) else "recovery_within_window" if now - day_end < retention_s else "live_process" if pid_index.pids_under(res) else "task_reference" if tasks.ref_index.covers(res) else "liveness_unknown" if not process_complete else "task_inventory_unknown" if not tasks.complete else None)
                if keep is None:
                    allocated, _, changed, tree_err = tree_facts(child, dead_endpoints=False)
                    valid = not tree_err and all((stat.S_ISREG((nst := n.lstat()).st_mode) and n.name.endswith(_RECOVERY_SUFFIXES)) or (stat.S_ISDIR(nst.st_mode) and (n.name.startswith(".staging-") or ((mp := n / "manifest.json").is_file() and not mp.is_symlink() and isinstance(d := json_depth.loads(mp.read_bytes(), max_depth=json_depth.MAX_DEPTH_CEILING), dict) and d.get("schema") == RECOVERY_SCHEMA)) and all(stat.S_ISREG(s.lstat().st_mode) and (s.name.endswith(_RECOVERY_SUFFIXES) or s.name == "manifest.json") for s in n.iterdir())) for n in child.iterdir())
                    keep = None if valid and now - changed >= retention_s else ("recovery_unverified_content" if not valid else "recovery_within_window")
                if keep:
                    out["kept_entries"], reasons[keep] = out["kept_entries"] + 1, reasons[keep] + 1
                else:
                    try:
                        if apply:
                            reap_attributed_temp(child, repo_root=repo_root, temp_root=recovery_dir, expected_dev=c_st.st_dev, expected_ino=c_st.st_ino)
                            sync_directory(recovery_dir)
                        k = "expired" if apply else "would_expire"
                        out[f"{k}_entries"], out[f"{k}_bytes"], reasons[f"{k}_recovery"] = out[f"{k}_entries"] + 1, out[f"{k}_bytes"] + allocated, reasons[f"{k}_recovery"] + 1
                    except (OSError, ValueError, TaskScratchError):
                        out["errors"], reasons["recovery_expire_failed"] = out["errors"] + 1, reasons["recovery_expire_failed"] + 1
        except (OSError, ValueError, RecursionError):
            out["errors"], reasons["recovery_root_invalid"] = out["errors"] + 1, reasons["recovery_root_invalid"] + 1
    return out | {"by_reason": dict(sorted(reasons.items()))}


def socket_unbound(node: Path) -> bool:
    """Whether the kernel says no process has the socket file ``node`` bound; any other answer is ``False``.

    ``connect`` finds a path's socket by inode, in every network namespace, and
    refuses when there is none. A datagram probe only looks: a bound stream
    socket answers ``EPROTOTYPE`` and its listener never sees a connection.
    """
    try:
        parent = os.open(node.parent, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            if not stat.S_ISSOCK(os.stat(node.name, dir_fd=parent, follow_symlinks=False).st_mode):
                return False
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
                probe.connect(f"/proc/self/fd/{parent}/{node.name}")  # short: sun_path holds 107 bytes
        finally:
            os.close(parent)
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    return False


def tree_facts(
    path: Path, *, run_contents: bool = False, task_scratch: bool = False, transfer: bool = False, dead_endpoints: bool = True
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
    ``task_scratch`` marks a directory whose canonical path, device and inode
    match a task record's dispatcher-created ``task_scratch``: pytest/fixture
    Git metadata and hard links inside it keep nothing. With ``dead_endpoints``
    (default), a single-linked FIFO (open ones show in the process scan) or a
    socket absent from ``/proc/net/unix`` and refused by ``socket_unbound``
    does not keep ended scratch; foreign owners, mounts, live/unknown sockets
    and device nodes still preserve.
    """
    allocated = 0
    newest = 0.0
    changed = 0.0
    reason = None
    has_git = False
    unix_tables: tuple[frozenset[str], frozenset[str]] | None = None
    unix_checked = False
    allow_scratch_artifacts = run_contents or task_scratch
    try:
        mounts = mount_points()
        if mounts is None:
            return 0, 0, 0, "mount_probe_unknown"
        owner = os.geteuid()
        device = path.lstat().st_dev
        seen = set()
        remaining_links: dict[int, int] = {}
        root = str(path)
        pending = [root]  # names, not Path objects: a scratch tree can hold 100,000 files
        while pending:
            node = pending.pop()
            info = os.lstat(node)
            newest = max(newest, info.st_mtime)
            changed = max(changed, info.st_ctime) if run_contents else max(changed, info.st_mtime, info.st_ctime)
            identity = info.st_dev, info.st_ino
            if identity not in seen:
                allocated += info.st_blocks * 512
                seen.add(identity)
            if transfer and not stat.S_ISDIR(info.st_mode):
                # An external hard link cannot survive a filesystem change.
                # Detect it in the existing walk, before writing a manifest.
                if info.st_nlink > 1:
                    remaining_links[info.st_ino] = remaining_links.get(info.st_ino, info.st_nlink) - 1
                if stat.S_ISSOCK(info.st_mode) or (stat.S_ISREG(info.st_mode) and not info.st_mode & stat.S_IRUSR):
                    reason = reason or "copy_unsupported"
            if not allow_scratch_artifacts and node == root and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                reason = reason or "hardlinked_content"
            if not run_contents and not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            ):
                # Socket descriptors name kernel inodes, not filesystem paths;
                # a cwd/FD-path scan cannot prove such an endpoint unused. Every
                # special file keeps the tree, but a socket bound by a live
                # listener (read from /proc/net/unix) says so; an unreadable
                # listener table keeps the plain reason, never a clear answer.
                dead = dead_endpoints and stat.S_ISFIFO(info.st_mode) and info.st_nlink == 1
                if stat.S_ISSOCK(info.st_mode):
                    if not unix_checked:
                        unix_tables, unix_checked = _unix_socket_tables(), True
                    sock_path = Path(node)
                    unbound = unix_tables is not None and socket_unbound(sock_path)
                    if not unbound and unix_tables is not None and socket_node_listening(sock_path, unix_tables[0]):
                        reason = reason or "live_socket"
                    elif dead_endpoints and info.st_nlink == 1 and unbound and unix_tables is not None:
                        dead = not socket_node_listening(sock_path, unix_tables[1])
                if not dead:
                    reason = reason or "special_file"
            if info.st_uid != owner:
                reason = reason or "foreign_tree_owner"
            if not allow_scratch_artifacts and node.rpartition("/")[2] == ".git" and not (
                dead_endpoints and _is_uv_cache_git_marker(Path(node), path, device)
            ):
                has_git = True
            if info.st_dev != device or node in mounts:
                reason = reason or "mount_point"
                continue
            if stat.S_ISDIR(info.st_mode):
                names = os.listdir(node)
                if not allow_scratch_artifacts and _looks_bare(names):
                    has_git = True
                pending.extend([f"{node}/{name}" for name in names])
    except OSError:
        return allocated, newest, changed, "tree_unknown"
    if any(remaining_links.values()):
        reason = reason or "copy_unsupported"
    return allocated, newest, changed, reason or ("git_metadata" if has_git else None)


def local_git_clones() -> list[Path]:
    """Local clones of our registered repositories, ordered with the product checkout first, read without network."""
    candidates: list[Path] = []
    product: Path | None = None
    primary: Path | None = None
    with contextlib.suppress(MachineryConfigError, OSError):
        product = configured_product_root()
    if product is not None:
        candidates.append(product)
    with contextlib.suppress(MachineryConfigError, OSError):
        primary = configured_primary_root()
    if primary is not None:
        candidates.append(primary)
    base: Path | None = None
    with contextlib.suppress(MachineryConfigError, OSError):
        base = configured_repos_root()
    if base is None:
        if primary is not None:
            base = primary.parent
        elif product is not None:
            base = product.parent
        else:
            with contextlib.suppress(MachineryConfigError, OSError):
                base = repos_root()
    if base is not None:
        try:
            from lu_machinery.orchestration import fleet_repos

            for repo in fleet_repos.load_fleet_repos().values():
                candidates.append(base / repo.local_name)
        except (ImportError, OSError, ValueError):
            pass
    clones: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if not os.path.lexists(candidate):
            continue
        try:
            key = candidate.resolve()
        except (OSError, RuntimeError):
            key = candidate
        if key not in seen:
            seen.add(key)
            clones.append(candidate)
    return clones


def _clone_git_dir(clone: Path) -> Path | None:
    """Return the local clone's Git directory without walking up ancestors or following symlinks; None if unreadable."""
    try:
        info = os.lstat(clone)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    dot_git = clone / ".git"
    try:
        git_info = os.lstat(dot_git)
        if stat.S_ISDIR(git_info.st_mode):
            return dot_git
    except OSError:
        pass
    try:
        head_info = os.lstat(clone / "HEAD")
        obj_info = os.lstat(clone / "objects")
        if stat.S_ISREG(head_info.st_mode) and stat.S_ISDIR(obj_info.st_mode):
            return clone
    except OSError:
        pass
    return None


def _git_blob_in_clones(oids: set[str], clones: Sequence[Path]) -> set[str]:
    """Return the subset of SHA-1 ``oids`` proven to exist as blob objects in ``clones``, offline.

    A clone that cannot be read proves nothing (fail closed).
    """
    if not oids or not clones:
        return set()
    env = {
        **sanitized_git_env(strip_config_injection=True),
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LC_ALL": "C",
    }
    proven: set[str] = set()
    remaining = sorted(oids)
    for clone in clones:
        if not remaining:
            break
        git_dir = _clone_git_dir(clone)
        if git_dir is None:
            continue
        payload = ("\n".join(remaining) + "\n").encode("ascii")
        try:
            # Offline, read-only local object lookup with a fixed argv list; no shell.
            done = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                [
                    "git",
                    "--git-dir",
                    str(git_dir),
                    "--no-replace-objects",
                    "--no-lazy-fetch",
                    "cat-file",
                    "--batch-check=%(objecttype)",
                ],
                input=payload,
                capture_output=True,
                check=False,
                env=env,
                timeout=_COLLECTED_GIT_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode != 0:
            continue
        lines = done.stdout.splitlines()
        if len(lines) != len(remaining):
            continue
        for oid, line in zip(remaining, lines, strict=True):
            if line == b"blob":
                proven.add(oid)
        remaining = [oid for oid in remaining if oid not in proven]
    return proven


def _git_blob_sha1_fd(dir_fd: int, name: str, expected_dev: int) -> str | None:
    """Compute the Git SHA-1 blob OID of regular file ``name`` under ``dir_fd`` without following symlinks.

    Returns ``None`` on any read failure, non-regular file, device mismatch or size change (unknown stays).
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != expected_dev:
            return None
        expected_size = info.st_size
        # Git blob object ID format (``blob <size>\0<bytes>``) is SHA-1 in our repositories, not a security digest.
        hasher = hashlib.sha1(  # nosemgrep: python.lang.security.insecure-hash-algorithm-sha1
            f"blob {expected_size}\0".encode("ascii"), usedforsecurity=False
        )
        total = 0
        while chunk := os.read(fd, 1 << 20):
            hasher.update(chunk)
            total += len(chunk)
            if total > expected_size:
                return None
        return hasher.hexdigest() if total == expected_size else None
    except OSError:
        return None
    finally:
        os.close(fd)


def unbacked_collected_files(path: Path, *, clones: Iterable[Path] | None = None) -> list[tuple[str, ...]]:
    """Relative path tuples of collected files under ``path`` not proven to exist as blobs in local Git clones.

    Skips build and package cache directories (``_COLLECTED_SKIP_DIRS``), never follows symlinks and never
    crosses device or mount boundaries. An unreadable directory raises ``OSError``; an unreadable collected
    file or an unreadable Git clone leaves the file unproven so it stays (#3198).
    """
    return _scan_collected(path, clones=clones, pending=None)


def _scan_collected(path: Path, *, clones: Iterable[Path] | None, pending: dict[Path, str] | None) -> list[tuple[str, ...]]:
    root_fd = os.open(path, _DIR_FLAGS)
    candidates: list[tuple[tuple[str, ...], str]] = []
    unbacked: list[tuple[str, ...]] = []
    stack: list[tuple[int, tuple[str, ...], list[tuple[str, os.stat_result]]]] = []
    try:
        root_info = os.fstat(root_fd)
        root_dev = root_info.st_dev
        root_mount = fd_mount_id(root_fd)
        if root_mount is None:
            raise OSError("mount information unavailable for collected-file scan")

        def scan_dir(dir_fd: int, prefix: tuple[str, ...]) -> list[tuple[str, os.stat_result]]:
            subdirs: list[tuple[str, os.stat_result]] = []
            with os.scandir(dir_fd) as entries:
                items = [(entry.name, entry.stat(follow_symlinks=False)) for entry in entries]
            for name, info in items:
                if stat.S_ISDIR(info.st_mode):
                    if name in _COLLECTED_SKIP_DIRS:
                        continue
                    if info.st_dev != root_dev:
                        raise OSError(f"device boundary at {name!r}")
                    subdirs.append((name, info))
                elif (
                    stat.S_ISREG(info.st_mode)
                    and info.st_size >= COLLECTED_MIN_BYTES
                    and os.path.splitext(name)[1].lower() in COLLECTED_SUFFIXES
                ):
                    rel = (*prefix, name)
                    oid = _git_blob_sha1_fd(dir_fd, name, root_dev)
                    # Keep this tree provisionally. A backed first file earns
                    # another scan, never permission to discard other files.
                    if pending is not None:
                        if oid is not None:
                            pending[path] = oid
                        unbacked.append(rel)
                        return []
                    if oid is None:
                        unbacked.append(rel)
                    else:
                        candidates.append((rel, oid))
            return subdirs

        root_subdirs = scan_dir(root_fd, ())
        if root_subdirs:
            stack.append((root_fd, (), root_subdirs))
            root_fd = -1
        while stack and not (pending is not None and unbacked):
            parent_fd, prefix, subdirs = stack[-1]
            if not subdirs:
                os.close(stack.pop()[0])
                continue
            name, info = subdirs.pop()
            child_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
            child_owned = True
            try:
                held = os.fstat(child_fd)
                held_mount = fd_mount_id(child_fd)
                if (
                    (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino)
                    or held.st_dev != root_dev
                    or held_mount is None
                    or held_mount != root_mount
                ):
                    raise OSError(f"mount or identity boundary at {name!r}")
                child_prefix = (*prefix, name)
                child_subdirs = scan_dir(child_fd, child_prefix)
                if child_subdirs:
                    stack.append((child_fd, child_prefix, child_subdirs))
                    child_owned = False
            finally:
                if child_owned:
                    os.close(child_fd)
    finally:
        if root_fd >= 0:
            os.close(root_fd)
        while stack:
            os.close(stack.pop()[0])
    if candidates:
        clone_list = local_git_clones() if clones is None else [Path(c) for c in clones]
        proven = _git_blob_in_clones({oid for _, oid in candidates}, clone_list)
        unbacked.extend(rel for rel, oid in candidates if oid not in proven)
    return sorted(unbacked)


def collected_files(path: Path, *, clones: Iterable[Path] | None = None) -> int:
    """How many unbacked collected files (``COLLECTED_SUFFIXES`` not proven in local Git clones) ``path`` holds.

    A folder that cannot be read raises ``OSError``.
    """
    return len(unbacked_collected_files(path, clones=clones))


def protected_roots() -> set[Path]:
    """Exclude managed roots and their ancestors, independently of worker TMPDIR."""
    roots = {resolve_scratch_root(), DEFAULT_SCRATCH_ROOT, fallback_scratch_root()}
    for key in ("LU_RUNTIME_TMP_BASE_ROOT", "TMPDIR"):
        value = os.environ.get(key)
        if value:
            roots.add(Path(value))
    return {path.resolve() for path in roots}


def agy_brains() -> Iterator[Path]:
    from lu_machinery.agent_runtime.agy_accounts import agy_account_home, configured_agy_accounts
    for account in configured_agy_accounts():
        brain = agy_account_home(account) / ".gemini" / "antigravity-cli" / "brain"
        if os.path.lexists(brain):
            if brain.resolve(strict=True) != brain or brain.stat().st_uid != os.geteuid():
                raise ValueError("unsafe session root")
            yield brain


def agy_scratch_paths(brain: Path) -> Iterator[Path]:
    return (s / "scratch" for s in brain.iterdir() if not s.name.startswith(".") and not s.is_symlink() and s.is_dir() and os.path.lexists(s / "scratch"))


def _session_tasks(sid: str, records: dict[str, dict[str, Any]]) -> list[str]:
    return [key for key, record in records.items() if record.get("agy_session") == sid]


def _session_busy(session: Path, refs: list[tuple[int, Path]], quiet: float) -> bool:
    conversations = session.parent.parent / "conversations"
    if session.resolve(strict=True) != session or session.stat().st_uid != os.geteuid() or conversations.is_symlink():
        return True
    targets = [session, *(p for p in conversations.iterdir() if p.name.startswith(session.name))]
    index = _pid_index_for(refs)
    if session.name in index.resumed_sessions or any(index.pids_under(p) for p in targets):
        return True
    for path in [*targets[1:], *(p for p in session.iterdir() if p.name != "scratch")]:
        _, _, changed, problem = tree_facts(path, dead_endpoints=False)
        if problem or time.time() - changed < quiet:
            return True
    return False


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
    alternates: _BorrowerCheck = None,
    agy: bool = False,
    skip_held_trees: bool = False,
    transfer: bool = False,
    _pending: dict[Path, str] | None = None,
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
    if agy:
        row["name"] = row["agy_session"] = path.parent.name
        matches = _session_tasks(path.parent.name, records)
        recorded_scratch = False
        row["session_quiet"] = max(QUIET_S, min_age_s) if matches else max(ScratchPolicy().quiet_s, scratch.quiet_s if scratch else 0)
        if (row["kind"] != "directory" or len(matches) > 1 or tasks.ref_index.covers(path.parent)
                or _session_busy(path.parent, references, row["session_quiet"])):
            return row | {"reason": "session_busy"}
    elif not batch_state:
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
    if skip_held_trees and not batch_state:
        # Only veto here. Proofs for candidates still require all the facts below.
        if matches:
            row["task"] = matches[0]
        if worktrees is None:
            return row | {"reason": "git_registration_unknown"}
        if info.st_uid != os.geteuid():
            return row | {"reason": "foreign_owner"}
        row["live_pids"] = _pid_index_for(references).pids_under(resolved)
        if row["live_pids"]:
            return row | {"reason": "live_process"}
        if tasks.ref_index.covers(resolved):
            return row | {"reason": "task_reference"}
        if not process_complete:
            return row | {"reason": "liveness_unknown"}
        if matches:
            if records[matches[0]]["status"] not in REAPABLE_STATES:
                return row | {"reason": "task_not_settled"}
            if now - info.st_mtime < min_age_s:
                return row | {"reason": "too_young"}
        elif scratch is None:
            return row | {"reason": "unattributed"}
        elif now - max(info.st_mtime, info.st_ctime) < scratch.min_age_s:
            return row | {"reason": "too_young"}
    allow_dead_endpoints = not batch_state and not agy
    row["bytes"], newest, changed, tree_reason = (
        tree_facts(path, task_scratch=recorded_scratch, transfer=transfer, dead_endpoints=allow_dead_endpoints)
        if recorded_scratch or transfer or not allow_dead_endpoints else tree_facts(path)
    )
    if skip_held_trees and not batch_state and tree_reason in (None, "git_metadata"):
        if matches and now - newest < min_age_s:
            return row | {"reason": "too_young"}
        if not matches and scratch and now - changed < scratch.quiet_s:
            return row | {"reason": "recent_deep_write"}
    if not batch_state and row["kind"] == "directory" and (
        tree_reason == "git_metadata" or (recorded_scratch and tree_reason is None)
    ):
        git_repos, tree_reason = _find_git_repos(path, allow_stub=recorded_scratch, screen=_pending is not None)
        if git_repos:
            row["git_repos"] = [repo.relative_to(path).as_posix() for repo in git_repos]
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

    def has_collected_files() -> bool:
        if _pending is not None:
            return bool(_scan_collected(path, clones=None, pending=_pending))
        return bool(collected_files(path))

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
    elif agy and now - max(changed, path.parent.stat().st_mtime) < row["session_quiet"]:
        reason = "session_recent"
    elif not matches and scratch is None:
        reason = "unattributed"
    elif not matches:
        if now - max(info.st_mtime, info.st_ctime) < scratch.min_age_s:
            reason = "too_young"
        elif now - changed < scratch.quiet_s:
            reason = "recent_deep_write"
        elif not tasks.complete:
            reason = "task_inventory_unknown"
        elif row["kind"] == "directory" and not agy and has_collected_files():
            reason = "collected_files"
        else:
            reason = "unattributed_scratch"
            row["decision"] = "would_reap"
    elif records[matches[0]]["status"] not in REAPABLE_STATES:
        reason = "task_not_settled"
    elif not batch_state and row["kind"] == "directory" and not agy and has_collected_files():
        reason = "collected_files"
    elif now - newest < min_age_s:
        reason = "too_young"
    else:
        try:
            finished = datetime.fromisoformat(str(records[matches[0]]["finished_at"]).replace("Z", "+00:00"))
            if finished.tzinfo is None or not 0 < finished.timestamp() <= now:
                raise ValueError("invalid completion time")
        except ValueError:
            reason = "task_completion_unknown"
        else:
            if tasks.complete:
                reason = "expired_scratch" if batch_state else "dead_attributed_task"
                row["decision"] = "would_reap"
            else:
                reason = "task_inventory_unknown"
    # A borrower can veto a candidate, but cannot change a prior hold. An
    # alternate may point at a plain directory, not just one named "objects".
    if row["decision"] == "would_reap" and row["kind"] == "directory" and not batch_state:
        if callable(alternates):
            alternates = alternates()
        if alternates and not alternates[1]:
            return row | {"decision": "preserve", "reason": "borrowed_objects_unknown"}
        if _is_borrowed(resolved, alternates):
            return row | {"decision": "preserve", "reason": "borrowed_git_objects"}
    row["reason"] = reason
    return row


def proof_digest(row: dict[str, Any]) -> str:
    """Bind identity, newest write, allocation and exact task bytes, excluding age."""
    return plan_digest({key: value for key, value in row.items() if key != "age_hours"})


def attribution_changed(row: dict[str, Any], records: dict[str, dict[str, Any]]) -> bool:
    """True when the task owning ``row`` (or its absence) no longer holds byte-for-byte."""
    expected = [row["task"]] if row["task"] else []
    if row.get("agy_session"):
        actual = _session_tasks(row["agy_session"], records)
    elif row.get("expiry"):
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
    if location.parent.name.startswith((QUARANTINE_PREFIX, _TRANSFER_PREFIX)):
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


def _allows_endpoints_entry(entry: Entry) -> bool:
    return not entry.intent.get("expiry") and not entry.intent.get("agy_session") and entry.intent.get("kind") == "directory"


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
            allow_endpoints=_allows_endpoints_entry(entry),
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


# Separate from legacy quarantine names: even an older /var/tmp sweep
# recovering an unknown directory must never publish a partial copy.
_TRANSFER_PREFIX = ".lu-tmp-sweep-transfer-"


def _disk_problem(size: int) -> str | None:
    try:
        if (_VAR_TMP.is_symlink() or topology.store_locality(_VAR_TMP) != "local"
                or topology._fs_type_for_path(_VAR_TMP) in {"tmpfs", "ramfs"}):
            return "disk_unavailable"
        usage = shutil.disk_usage(_VAR_TMP)
    except OSError:
        return "disk_unavailable"
    if usage.total <= 0 or (usage.free - size) * 100 < usage.total * 15:
        return "disk_space_low"
    return None


def _identity(path: Path) -> list[int]:
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _copy_digest(path: Path, *, sync: bool = False) -> str:
    """Compare every byte, including files over the ledger limit, and the metadata cp must retain."""
    digest = hashlib.sha256()
    device = path.lstat().st_dev
    links: dict[int, str] = {}
    mounts = mount_points()
    pending = [path]
    while pending:
        node = pending.pop()
        info = node.lstat()
        if info.st_dev != device or info.st_uid != os.geteuid() or mounts is None or str(node) in mounts:
            raise OSError(errno.ESTALE, "copy crosses a mount or owner boundary")
        relative = str(node.relative_to(path))
        attrs = [(key, os.getxattr(node, key, follow_symlinks=False))
                 for key in sorted(os.listxattr(node, follow_symlinks=False))]
        digest.update(repr((relative, info.st_mode, info.st_gid, info.st_mtime_ns, attrs)).encode())
        if stat.S_ISDIR(info.st_mode):
            pending.extend(sorted(node.iterdir()))
            if sync:
                sync_directory(node)
            continue
        if info.st_nlink > 1:
            digest.update(repr((info.st_nlink, links.setdefault(info.st_ino, relative))).encode())
        if stat.S_ISREG(info.st_mode):
            digest.update(_reg_digest(node, sync=sync)[0].encode())
        elif stat.S_ISLNK(info.st_mode):
            digest.update(repr(os.readlink(node)).encode())
        elif not stat.S_ISFIFO(info.st_mode):
            raise OSError(errno.ENOTSUP, "unsupported copy node")
    return digest.hexdigest()


def _remove_copy(path: Path, identity: list[int], repo_root: Path) -> None:
    reap_attributed_temp(path, repo_root=repo_root, temp_root=path.parent,
                         expected_dev=identity[0], expected_ino=identity[1])
    if os.path.lexists(path):
        raise OSError(errno.ENOTEMPTY, "copy removal left residue")
    sync_directory(path.parent)
    _drop_empty_quarantine(path)


def _discard_stage(record: dict[str, Any], repo_root: Path) -> None:
    stage = Path(record["stage"])
    if not stage.parent.name.startswith(_TRANSFER_PREFIX) or not _identity_at(stage.parent, record["parent_identity"]):
        if os.path.lexists(stage.parent):
            raise OSError(errno.ESTALE, "copy directory changed")
        return
    if os.path.lexists(stage):
        _remove_copy(stage, record.get("identity") or _identity(stage), repo_root)
    else:
        _drop_empty_quarantine(stage)


class _TransferVeto(Exception):
    """Borrower veto discovered right before removing the offload source."""


def _transfer_entry(
    entry: Entry, ledger: Ledger, run_id: str, repo_root: Path, *,
    restoring: bool = False, before_remove: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Stage privately, sync and prove both trees, then commit before removing the source."""
    src = entry.location
    dest_root = entry.original.parent if restoring else _VAR_TMP
    parent = dest_root / (_TRANSFER_PREFIX + secrets.token_hex(12))
    stage = parent / src.name
    try:
        parent.mkdir(mode=0o700)
        sync_directory(dest_root)
        record = ledger.append(_event(entry.ledger_id, run_id, "restore" if restoring else "copy",
                                      stage=str(stage), parent_identity=_identity(parent)))
    except OSError as error:
        return {"reason": "disk_space_low" if error.errno == errno.ENOSPC else "copy_failed"}
    try:
        before = tree_fingerprint(src)
        if before is None or not _identity_at(src, entry.identity):
            raise OSError(errno.ESTALE, "source changed")
        if not restoring and _purge_manifest_problem(entry, entry.confirmed_at or 0):
            raise OSError(errno.ESTALE, "source changed since confirmation")
        subprocess.run(["cp", "-a", "--one-file-system", "-T", "--", str(src), str(stage)],
                       check=True, timeout=PURGE_BATCH_S, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proof = _copy_digest(stage, sync=True)
        sync_directory(parent)
        if proof != _copy_digest(src) or tree_fingerprint(src) != before:
            raise OSError(errno.ESTALE, "copy did not match source")
        if not restoring and (problem := _disk_problem(0)):
            raise OSError(errno.ENOSPC if problem == "disk_space_low" else errno.EIO, problem)
        if not restoring and before_remove is not None and (problem := before_remove()):
            raise _TransferVeto(problem)
        record = ledger.append(_event(entry.ledger_id, run_id, "restore_ready" if restoring else "copied",
                                      stage=str(stage), identity=_identity(stage), proof=proof,
                                      parent_identity=record["parent_identity"]))
        if restoring:
            _rename_path(stage, entry.original)
            _drop_empty_quarantine(stage)
    except (OSError, subprocess.SubprocessError, _TransferVeto) as error:
        if not _identity_at(src, entry.identity):
            raise LedgerError("copy source changed identity") from error
        _discard_stage(record, repo_root)
        reason = str(error) if isinstance(error, _TransferVeto) else "copy_failed"
        if not isinstance(error, _TransferVeto):
            if isinstance(error, OSError) and error.errno == errno.EEXIST:
                reason = "original_path_exists"
            elif (isinstance(error, OSError) and error.errno == errno.ENOSPC) or (not restoring and _disk_problem(0)):
                reason = "disk_space_low"
        ledger.append(_event(entry.ledger_id, run_id, "restore_failed" if restoring else "copy_failed", reason=reason))
        return {"reason": reason}
    # Once removal starts a failure can mean a partial tree. Never discard the proven copy.
    target = entry.original if restoring else stage
    if (not _identity_at(target, record["identity"]) or _copy_digest(target) != proof
            or tree_fingerprint(src) != before):
        raise LedgerError("copy changed before removal")
    if not restoring and before_remove is not None and (problem := before_remove()):
        _discard_stage(record, repo_root)
        ledger.append(_event(entry.ledger_id, run_id, "copy_failed", reason=problem))
        return {"reason": problem}
    _remove_copy(src, entry.identity, repo_root)
    return _confirm_transfer(entry, record, ledger, run_id)


def _confirm_transfer(
    entry: Entry, record: dict[str, Any], ledger: Ledger, run_id: str, *, residue: bool = False,
) -> dict[str, Any]:
    if record["event"] == "restore_ready":
        result = verify_restored(entry, entry.original)
        ledger.append(_event(entry.ledger_id, run_id, "restored", **result))
        return {"restored": True, **result}
    ledger.append(_event(entry.ledger_id, run_id, "relocated", quarantine_path=record["stage"],
                         identity=record["identity"], at=record["at"], residue=residue))
    return {"quarantine": Path(record["stage"]).parent.name}


def _recover_transfer(entry: Entry, ledger: Ledger, run_id: str, repo_root: Path) -> None:
    """Before commitment the original wins. After publication only remove a proven duplicate."""
    record = entry.transfer
    if record is None:
        raise LedgerError("missing transfer record")
    restoring = entry.state == "restoring"
    published = restoring and record["event"] == "restore_ready" and _identity_at(entry.original, record["identity"])
    source = _identity_at(entry.location, entry.identity)
    if not published and source:
        if record["event"] == "copied" and _copy_digest(entry.location) != record["proof"]:
            # The reaper may have stopped halfway. Keep the surviving source
            # out of legacy recovery and make the complete copy restorable.
            stage = Path(record["stage"])
            if not _identity_at(stage, record["identity"]) or _copy_digest(stage) != record["proof"]:
                raise OSError(errno.ESTALE, "partial removal, keep both copies")
            _confirm_transfer(entry, record, ledger, run_id, residue=True)
            return
        _discard_stage(record, repo_root)
        ledger.append(_event(entry.ledger_id, run_id, "restore_failed" if restoring else "copy_failed", reconciled=True))
        return
    dest = entry.original if published else Path(record["stage"])
    if (not published and record["event"] != "copied") or not _identity_at(dest, record["identity"]):
        raise OSError(errno.ESTALE, "missing copy")
    _resync_entry(entry)
    sync_directory(dest.parent)
    if source:
        if _copy_digest(dest) != record["proof"] or _copy_digest(entry.location) != record["proof"]:
            raise OSError(errno.ESTALE, "interrupted restore changed")
        _remove_copy(entry.location, entry.identity, repo_root)
    _drop_empty_quarantine(entry.location)
    _drop_empty_quarantine(Path(record["stage"]))
    _confirm_transfer(entry, record, ledger, run_id)


def reconcile_ledger(
    entries: dict[str, Entry], ledger: Ledger, run_id: str, *, apply: bool, repo_root: Path | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Resolve interrupted steps, removing only staging data or proven duplicates. Returns ``(rows, errors)``.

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
        if entry.transfer:
            if not apply:
                rows.append(_entry_row(entry, "preserve", "ledger_unreconciled", state=entry.state))
            else:
                try:
                    _recover_transfer(entry, ledger, run_id, repo_root or state_root())
                except (OSError, ValueError, TaskScratchError):
                    rows.append(_entry_row(entry, "preserve", "copy_unresolved"))
                    errors += 1
            continue
        identity = entry.identity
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


def quarantined_task_problem(quarantined: Path, origin: Path, row: dict[str, Any], task_root: Path) -> str | None:
    """The task half of the re-proof of a renamed entry: a preserve reason, or ``None``. Reads the records afresh."""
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
    return None


def quarantined_problem(
    quarantined: Path, before: dict[str, tuple[Any, ...]], references: list[tuple[int, Path]], complete: bool
) -> str | None:
    """Re-prove the renamed entry; return a preserve reason, or ``None`` when retaining it is safe.

    After the rename nothing can newly open the entry by its old path, so the
    order is fixed: tasks (``quarantined_task_problem``), then every process
    (cwd, FDs, maps), then the tree. ``references`` and ``complete`` are a scan
    that began after this rename; the entries of one batch share it.
    A process holding the entry during the scan is found; one that no longer
    holds it can no longer write to it, so any write it made happened before
    the scan and shows in the fingerprint compared last.
    """
    if _pid_index_for(references).pids_under(quarantined):
        return "quarantine_live_process"
    if not complete:
        return "quarantine_liveness_unknown"
    if tree_fingerprint(quarantined) != before:
        return "quarantine_write"
    return None


def move_entry(
    path: Path,
    row: dict[str, Any],
    quarantine: Quarantine,
    *,
    root_fd: int,
    ledger: Ledger,
    run_id: str,
    digest_limit: int,
    recovery_dir: Path | None = None,
    before_rename: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Ledger, then rename one proven candidate; its row is ``moved`` until ``settle_entry``, or says why it stayed.

    The ``quarantine`` record, with the manifest, is durable before the
    rename. Every outcome after it is appended too, so a crash at any point
    leaves a record the next run reconciles. A ledger failure raises
    ``LedgerError`` and stops the run.
    """
    name = row["name"]
    quarantined = quarantine.path / name
    recorded_scratch = (
        row.get("recorded_task_scratch") is True
        and row.get("reason") == "dead_attributed_task"
        and row.get("kind") == "directory"
    )
    git_checked = bool(row.get("git_repos") or row.get("agy_session"))
    now = time.time()
    saved_dir, saved_sha, save_err = _save_unpublished_git(
        path, [path / r for r in row.get("git_repos", [])], recovery_dir,
        run_id=run_id, now=now, session=row.get("agy_session"),
    ) if git_checked and recovery_dir is not None else (None, None, "git_save_failed" if git_checked else None)
    if save_err == "partial_clone_incomplete":
        overdue = now - row.get("newest_change", 0) > RECOVERY_RETENTION_S
        return row | {"decision": "preserve", "reason": "partial_clone_incomplete", **({"partial_clone_overdue": True} if overdue else {})}
    if save_err:
        return row | {"decision": "preserve", "reason": "git_save_failed", "git_save_stage": save_err}
    try:
        facts = build_manifest(
            path,
            digest_limit=digest_limit,
            allow_unreadable_owner_files=recorded_scratch,
            allow_endpoints=not row.get("expiry") and not row.get("agy_session") and row["kind"] == "directory",
        )
        # Only these nodes can qualify for a ctime exception at purge. Record
        # presence, never attribute names or values, outside the restore manifest.
        facts["xattr_paths"] = [
            item["path"] for item in facts["manifest"]
            if (item["type"] == "directory" or "sha256" in item)
            and os.listxattr(path / item["path"], follow_symlinks=False)
        ]
    except OSError:
        return row | {"decision": "preserve", "reason": "manifest_unknown"}
    if before_rename is not None and (veto := before_rename()):
        return row | {"decision": "preserve", "reason": veto}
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
            **({"agy_session": name, "session_quiet": row["session_quiet"], "task_record": row.get("task_record")} if row.get("agy_session") else {}),
            **({"expiry": row["expiry"], "task_record": row["task_record"]} if row.get("expiry") else {}),
            **({"recorded_task_scratch": True} if row.get("recorded_task_scratch") else {}),
            **({"git_checked": True, **({"recovery_path": str(saved_dir), "recovery_manifest_sha256": saved_sha} if saved_dir else {})} if git_checked else {}),
            # Purged by the next run. A scratch taken earlier, by a manual run with a shorter age, keeps the
            # window, and so does an entry recorded before that rule.
            **({"purge_next_run": True} if row.get("agy_session") or (row.get("recorded_task_scratch") and time.time() - row["newest_mtime"] >= QUIET_S) or (not row.get("expiry") and row["kind"] == "directory" and (path.parent == (base := _VAR_TMP.resolve()) or (_path_under(path.parent, base) and not _path_under(path.parent, DEFAULT_SCRATCH_ROOT.resolve()))) and time.time() - row["newest_change"] >= QUIET_S) else {}),
            "allocated_bytes": row["bytes"],
            **facts,
        }
    )
    marks = {"ledger_id": entry_id, "quarantine": quarantine.path.name}
    if before_rename is not None and (veto := before_rename()):
        ledger.append(_event(entry_id, run_id, "quarantine_failed", error=veto))
        return row | marks | {"decision": "preserve", "reason": veto}
    try:
        if row.get("agy_session"):
            _rename_path(path, quarantined)
        else:
            rename_noreplace(root_fd, name, quarantine.fd, name)
    except OSError as error:
        ledger.append(_event(entry_id, run_id, "quarantine_failed", error=_errno_name(error)))
        return row | marks | {"decision": "preserve", "reason": "quarantine_failed", "error": _errno_name(error)}
    # Durable before anything is recorded about it; a failed sync stops the run with the entry pending.
    _sync_rename(root_fd, quarantine.fd)
    return row | marks | {"decision": "moved"}


def settle_entry(
    row: dict[str, Any], reason: str | None, quarantine: Quarantine, *, root_fd: int, ledger: Ledger, run_id: str
) -> dict[str, Any]:
    """Retain a ``moved`` entry, or return it to its path when the re-proof found ``reason``; return its final row."""
    name, entry_id = row["name"], row["ledger_id"]
    if reason is None:
        ledger.append(_event(entry_id, run_id, "quarantined"))
        return row | {"decision": "quarantined"}
    try:
        if row.get("agy_session"):
            _rename_path(quarantine.path / name, quarantine.path.parent / name / "scratch")
        else:
            rename_noreplace(quarantine.fd, name, root_fd, name)
    except OSError as error:
        ledger.append(_event(entry_id, run_id, "return_blocked", found=reason, error=_errno_name(error)))
        return row | {
            "decision": "preserve", "reason": "restore_blocked", "found": reason, "error": _errno_name(error)
        }
    _sync_rename(quarantine.fd, root_fd)
    ledger.append(_event(entry_id, run_id, "returned", found=reason))
    return row | {"decision": "preserve", "reason": reason}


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
) -> dict[str, Any]:
    """Move and settle one proven candidate by itself, with its own process scan; return its final row."""
    row = move_entry(path, row, quarantine, root_fd=root_fd, ledger=ledger, run_id=run_id, digest_limit=digest_limit)
    if row["decision"] != "moved":
        return row
    held = quarantine.path / path.name
    problem = quarantined_task_problem(held, path, row, task_root)
    if problem is None:
        problem = quarantined_problem(held, before, *liveness_snapshot(held)[:2])
    return settle_entry(row, problem, quarantine, root_fd=root_fd, ledger=ledger, run_id=run_id)


def _batches(
    candidates: list[tuple[int, Path, dict[str, Any]]],
) -> Iterator[list[tuple[int, Path, dict[str, Any], dict[str, tuple[Any, ...]] | None]]]:
    """Candidates with their fingerprint, in groups small enough to share one process scan."""
    batch: list[tuple[int, Path, dict[str, Any], dict[str, tuple[Any, ...]] | None]] = []
    held = 0
    for index, path, row in candidates:
        before = tree_fingerprint(path)
        size = row["bytes"] + 4096 * len(before or ())  # empty files cost a visit too
        if batch and (len(batch) == BATCH_ENTRIES or held + size > BATCH_BYTES):
            yield batch
            batch, held = [], 0
        batch.append((index, path, row, before))
        held += size
    if batch:
        yield batch


@dataclass
class _PurgeBatch:
    """One pass only. Start the holder scan after the first candidate's manifest."""

    discover: _BorrowerCheck
    targets: _Alternates | None = None
    holders: tuple[list[tuple[int, Path]], bool, HolderProbe] | None = None
    started: float | None = None
    covered: bool = False
    host_alt: tuple[Path, ...] = ()
    unreadable: set[str] = field(default_factory=set)
    get_state: Callable[[], _BorrowerState | None] | None = None

    def expired(self) -> bool:
        return self.started is None or monotonic() - self.started >= PURGE_BATCH_S

    def recheck_borrower(self, entry: Entry) -> str | None:
        if self.targets is not None:
            state = self.get_state() if self.get_state is not None else None
            self.targets, extra_bad = _recheck_borrowers(self.targets, host_alt=self.host_alt, state=state)
            self.unreadable.update(extra_bad)
        if entry.intent.get("kind", "directory") == "directory" and self.targets and not self.targets[1]:
            return "purge_borrowed_objects_unknown"
        if _is_borrowed(entry.location.resolve(), self.targets) or _is_borrowed(entry.original.resolve(), self.targets):
            return "purge_borrowed_git_objects"
        return None

    def borrower_problem(self, entry: Entry) -> str | None:
        location = entry.location
        covered = _probe_covers(location)
        if self.expired() or self.covered != covered:
            self.targets = self.discover() if callable(self.discover) else self.discover
            self.started = monotonic()
            self.holders = None
            self.covered = covered
        return self.recheck_borrower(entry)


def _purge_screen(entry: Entry, task_root: Path, *, transfer_row: dict[str, Any] | None = None) -> str | None:
    """Find independent holds before starting the batch's costly live probes."""
    location = entry.location
    if problem := _purge_task_problem(entry, task_root):
        return problem
    confirmed = entry.confirmed_at
    if confirmed is None:
        return "purge_recent_write"
    if entry.state != "purging":
        try:
            info = location.lstat()
        except OSError:
            return "purge_tree_unknown"
        if info.st_ctime_ns / 1e9 > confirmed:
            root = next((node for node in entry.intent["manifest"] if node["path"] == "."), None)
            if root is None or root.get("mtime_ns") != info.st_mtime_ns:
                return "purge_recent_write"
    recorded_scratch = _is_recorded_task_scratch_entry(entry)
    allow_endpoints = _allows_endpoints_entry(entry)
    size, _, changed, tree_reason = (
        tree_facts(location, task_scratch=recorded_scratch, transfer=transfer_row is not None, dead_endpoints=allow_endpoints)
        if recorded_scratch or transfer_row is not None or not allow_endpoints else tree_facts(location)
    )
    git_checked = entry.intent.get("git_checked") is True
    if tree_reason == "git_metadata" and git_checked:
        # Check suspected deep writes before Git. A changed ctime alone can
        # be harmless, so use the same test and repeat it before deletion.
        if entry.state != "purging" and changed > confirmed and (problem := _purge_manifest_problem(entry, confirmed)):
            return problem
        tree_reason = _find_git_repos(location, allow_stub=recorded_scratch)[1]
    if entry.state == "purging" and tree_reason == "tree_unknown":
        # An interrupted purge's tree that cannot be read cannot be proven untouched.
        return "purge_kept_ambiguous"
    if tree_reason:
        return f"purge_{tree_reason}"
    if transfer_row is not None:
        # A system cleaner can thin an old hold. Reserve only the bytes
        # still present. A transfer keeps collected files under their hold.
        transfer_row["bytes"] = size
        return None
    if not entry.intent.get("expiry") and entry.intent.get("kind") == "directory":
        try:
            if not entry.intent.get("agy_session") and collected_files(location):
                return "purge_collected_files"
        except OSError:
            return "purge_tree_unknown"
    return None


def purge_problem(
    entry: Entry, task_root: Path, *, alternates: _BorrowerCheck = None, batch: _PurgeBatch | None = None,
) -> str | None:
    """Re-check a retained entry past its window; return a keep reason, or ``None`` when deletion is safe.

    The same predicates as the quarantine boundary, against the quarantined
    location: a complete task inventory naming neither path, a complete
    process scan with no holder, the tree's safety facts, then the write
    check: every node still there equals its record, and none changed after
    the entry was confirmed. The system's own temp cleaner also ages files
    out of the quarantine: it deletes them and puts their directory's mtime
    back, which moves only that directory's ctime. So a missing node is not a
    write, and neither is a later ctime on a directory that lost a child and
    still equals its record; reading them as one kept such entries forever
    (#3080). A file whose bytes still hash to its record was not written
    either: linking or unlinking another name of it, as uv does with its
    cache, moves its ctime (#3169). An interrupted purge (``purging``) is retried only
    when ``purge_retry_problem`` proves its tree untouched.
    """
    screened = batch is None
    if batch is None:
        if reason := _purge_screen(entry, task_root):
            return reason
        batch = _PurgeBatch(alternates)
    confirmed = entry.confirmed_at
    if confirmed is None:
        return "purge_recent_write"
    if reason := batch.borrower_problem(entry):
        return reason
    if entry.intent.get("recovery_path") and not _verify_recovery_bundle(
        Path(entry.intent["recovery_path"]), str(entry.intent.get("recovery_manifest_sha256", ""))
    ):
        return "purge_recovery_incomplete"
    check_manifest = purge_retry_problem if entry.state == "purging" else _purge_manifest_problem
    if reason := check_manifest(entry, confirmed):
        return reason
    has_endpoints = any(item.get("type") in ("socket", "fifo") for item in entry.intent["manifest"])
    if has_endpoints and not screened and (reason := _purge_screen(entry, task_root)):
        return reason
    # A slow manifest can outlast the batch. A write during the new walk must still veto deletion.
    refresh = batch.expired()
    if refresh and (reason := batch.borrower_problem(entry)):
        return reason
    # The separate pytest caller has no borrower pass and keeps its
    # per-entry holder checks.
    holders = liveness_snapshot(entry.location) if has_endpoints else batch.holders
    if holders is None or batch.discover is None:
        holders = batch.holders = liveness_snapshot(entry.location)
    if reason := _purge_task_problem(entry, task_root, holders):
        return reason
    if refresh and (reason := check_manifest(entry, confirmed)):
        return reason
    return batch.recheck_borrower(entry)


def _purge_task_problem(
    entry: Entry, task_root: Path, holders: tuple[list[tuple[int, Path]], bool, HolderProbe] | None = None,
) -> str | None:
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
    if holders is None:
        return None
    references, complete, _probe = holders
    if entry.intent.get("agy_session"):
        try:
            if attribution_changed(entry.intent, inventory.records) or _session_busy(entry.original.parent, references, entry.intent["session_quiet"]):
                return "purge_session_busy"
        except OSError:
            return "purge_session_unknown"
    if any(ref.is_relative_to(location) for _, ref in references):
        return "purge_live_process"
    if not complete:
        return "purge_liveness_unknown"
    return None


def _purge_manifest_problem(entry: Entry, confirmed: float) -> str | None:
    location = entry.location
    recorded_scratch = _is_recorded_task_scratch_entry(entry)
    # Verify manifest and ctime in one pass, so unhashed files cannot change between two reads.
    try:
        current = build_manifest(
            location,
            digest_limit=entry.intent["digest_limit_bytes"],
            ctime=True,
            allow_unreadable_owner_files=recorded_scratch,
            allow_endpoints=_allows_endpoints_entry(entry),
        )
    except OSError:
        return "purge_manifest_changed"
    recorded = {item["path"]: item for item in entry.intent["manifest"]}
    gone = recorded.keys() - {item["path"] for item in current["manifest"]}
    thinned = {path.rpartition("/")[0] or "." for path in gone}
    # Older intents cannot prove that the last attribute was not removed.
    prior = entry.intent.get("xattr_paths")
    attributed = set(prior) if isinstance(prior, list) and all(isinstance(p, str) for p in prior) else None
    altered = False
    for item in current["manifest"]:
        late = item["ctime_ns"] / 1e9 > confirmed
        as_recorded = recorded.get(item["path"]) == {key: value for key, value in item.items() if key != "ctime_ns"}
        explained = item["path"] in thinned or "sha256" in item
        if late and not (
            as_recorded and explained and attributed is not None
            and item["path"] not in attributed and not _has_xattrs(location / item["path"])
        ):
            return "purge_recent_write"
        altered = altered or not as_recorded
    return "purge_manifest_changed" if altered else None


def _has_xattrs(node: Path) -> bool:
    """Whether ``node`` currently holds extended attributes; unreadable counts as yes."""
    try:
        return bool(top_level_contents(node, node.lstat())[1])
    except OSError:
        return True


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
            allow_endpoints=_allows_endpoints_entry(entry),
        )
    except OSError:
        return "purge_kept_ambiguous"
    if unproven_nodes(entry.intent["manifest"], current["manifest"], changed_by=confirmed):
        return "purge_kept_ambiguous"
    return None


def _quarantine_window(root: Path, override: float | None) -> float:
    """Only a known tmpfs shortens the default. Explicit windows still win."""
    if override is not None:
        return override
    return 86400 if topology._fs_type_for_path(root) == "tmpfs" else DEFAULT_QUARANTINE_S


def _purge_after(entry: Entry, quarantine_s: float) -> float:
    """When the entry's waiting time ends; one recorded with ``purge_next_run`` has none."""
    return entry.quarantined_at + (0 if entry.intent.get("purge_next_run") is True else quarantine_s)


def purge_quarantine(
    entries: dict[str, Entry],
    ledger: Ledger,
    run_id: str,
    *,
    now: float,
    quarantine_s: float,
    task_root: Path,
    repo_root: Path,
    apply: bool,
    alternates: _BorrowerCheck = None,
    _host_alt: tuple[Path, ...] = (),
    _unreadable: set[str] | None = None,
    _get_state: Callable[[], _BorrowerState | None] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Delete retained entries past the window that pass ``purge_problem``; returns ``(rows, errors)``.

    Each deletion is bracketed by a ``purge`` record before it and a
    ``purged`` record after it, written once the quarantine directory is
    synced. A final borrower veto records ``purge_vetoed`` before the reaper
    starts so a confirmed borrower can leave without stranding a thinned tree.
    An interrupted purge whose tree cannot be proven untouched gets
    a ``purge_kept_ambiguous`` record and is never purged automatically; it
    stays in quarantine and counts as an error every run until a person
    restores or removes it. Entries inside the window get no row; an entry
    recorded with ``purge_next_run`` has no window. Screen all due entries
    before starting a batch. A batch spans at most ten minutes from the
    borrower walk and never leaves this call. Recheck manifests and task
    references individually before the reaper verifies each identity.
    """
    rows: list[dict[str, Any]] = []
    errors = 0
    due: list[tuple[Entry, str | None]] = []
    for entry in sorted(entries.values(), key=lambda item: item.quarantined_at):
        if entry.transfer or entry.state not in {"quarantined", "purging", "purge_kept_ambiguous"}:
            continue
        if now < _purge_after(entry, quarantine_s):
            continue
        identity = entry.identity
        try:
            if not _identity_at(entry.location, identity):
                continue  # reconciliation reports it
        except OSError:
            continue
        reason = "purge_kept_ambiguous" if entry.state == "purge_kept_ambiguous" else _purge_screen(entry, task_root)
        due.append((entry, reason))

    batch = _PurgeBatch(
        alternates, host_alt=_host_alt,
        unreadable=_unreadable if _unreadable is not None else set(),
        get_state=_get_state,
    )
    for entry, hold in due:
        identity = entry.identity
        reason = hold or purge_problem(entry, task_root, batch=batch)
        if reason == "purge_kept_ambiguous":
            if apply and entry.state != "purge_kept_ambiguous":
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
        if veto := batch.recheck_borrower(entry):
            # Only this boundary can attest that the reaper never started.
            ledger.append(_event(entry.ledger_id, run_id, "purge_vetoed", reason=veto))
            rows.append(_entry_row(entry, "preserve", veto))
            continue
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


def _offload_quarantine(
    entries: dict[str, Entry], rows: list[dict[str, Any]], ledger: Ledger, run_id: str, *,
    apply: bool, tasks: Path, repo_root: Path, alternates: _BorrowerCheck,
    _host_alt: tuple[Path, ...] = (), _unreadable: set[str] | None = None,
    _get_state: Callable[[], _BorrowerState | None] | None = None,
) -> int:
    """Move new and pre-existing holds. Expired entries already handled by purge stay under its decision."""
    indexed = {row["ledger_id"]: row for row in rows if "ledger_id" in row}
    batch = _PurgeBatch(
        alternates, host_alt=_host_alt,
        unreadable=_unreadable if _unreadable is not None else set(),
        get_state=_get_state,
    )
    planned = sum(row["bytes"] for row in rows if row.get("to_disk"))
    errors = 0
    for entry in entries.values():
        if entry.state != "quarantined" or entry.relocation or entry.transfer:
            continue
        row = indexed.get(entry.ledger_id)
        if row and row["decision"] != "quarantined" and row["reason"] != "purge_collected_files":
            continue
        if row is None:
            row = _entry_row(entry, "would_move" if not apply else "moved_to_disk", "memory_quarantine")
            rows.append(row)
        fresh = row["decision"] == "quarantined"
        problem = None if fresh else _purge_screen(entry, tasks, transfer_row=row)
        problem = problem or _disk_problem(row["bytes"] + planned)
        if not problem:
            problem = batch.borrower_problem(entry) if fresh else purge_problem(entry, tasks, batch=batch)
        try:
            if not problem and apply:
                result = _transfer_entry(
                    entry, ledger, run_id, repo_root,
                    before_remove=functools.partial(batch.recheck_borrower, entry),
                )
                problem = result.get("reason")
                row.update(result)
            if problem:
                keep_in_place = (
                    problem == "purge_borrowed_objects_unknown"
                    or _is_borrowed(entry.location.resolve(), batch.targets)
                )
                if fresh and not keep_in_place and _identity_at(entry.location, entry.identity):
                    try:
                        _rename_path(entry.location, entry.original)
                    except OSError:
                        ledger.append(_event(entry.ledger_id, run_id, "return_blocked", found=problem))
                        problem = "restore_blocked"
                        errors += 1
                    else:
                        ledger.append(_event(entry.ledger_id, run_id, "returned", found=problem))
                row.update(decision="preserve", reason=problem)
            else:
                row["to_disk"] = True
                if not apply:
                    planned += row["bytes"]
        except (OSError, ValueError, TaskScratchError):
            row.update(decision="preserve", reason="copy_unresolved")
            errors += 1
    return errors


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
    min_age_s: float = QUIET_S,
    scratch: ScratchPolicy | None = None,
    apply: bool = False,
    state_dir: Path | None = None,
    quarantine_s: float | None = None,
    digest_limit: int = DEFAULT_DIGEST_LIMIT,
    batch_state: bool = False,
    settled_task_only: bool = False,
    recovery_dir: Path | None = None,
    agy: bool = False,
    _skip_held_trees: bool = False,
    _prefix: LedgerPrefix | None = None,
    _preview: _BorrowerCache | None = None,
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
    include_host_repos = repo_root is None
    worktree_root = main_checkout_root(product_root() if repo_root is None else repo_root)
    repo_root = repo_root if repo_root is not None else state_root()
    if not math.isfinite(min_age_s) or min_age_s <= 0:
        raise ValueError("minimum age must be finite and positive")
    if (quarantine_s is not None and (not math.isfinite(quarantine_s) or quarantine_s <= 0)) or digest_limit < 0:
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
    resolved_recovery = None if batch_state else (recovery_dir or state_paths.batch_state_path(RECOVERY_DIR_NAME, root=repo_root)).expanduser().resolve()
    if resolved_recovery is not None and (resolved_recovery == root or root in resolved_recovery.parents):
        raise ValueError("recovery directory must not lie under the temp root")
    ledger = Ledger(validate_state_dir(state_dir or default_state_dir(), forbidden=(root, repo_root)),
                    prefix=_prefix or LedgerPrefix())
    tasks = task_root if task_root is not None else tasks_dir()
    run_id = new_run_id(time.time())
    with ledger.exclusive(wait=True) if apply else contextlib.nullcontext():
        run = functools.partial(_sweep_locked,
            tasks=tasks,
            repo_root=repo_root,
            worktree_root=worktree_root,
            include_host_repos=include_host_repos,
            min_age_s=min_age_s,
            scratch=scratch,
            apply=apply,
            ledger=ledger,
            run_id=run_id,
            quarantine_s=quarantine_s,
            digest_limit=digest_limit,
            batch_state=batch_state,
            settled_task_only=settled_task_only,
            recovery_dir=resolved_recovery,
            preview={} if _preview is None else _preview,
            skip_held_trees=_skip_held_trees,
        )
        report = run(root)
        if agy and scratch and not batch_state:
            count = size = purged = 0
            try:
                for brain in agy_brains():
                    if resolved_recovery and _path_under(resolved_recovery, brain):
                        raise ValueError("recovery under session root")
                    part = run(brain, agy=True)
                    report["errors"] += part["errors"]
                    if part.get("borrowed_objects_unreadable"):
                        report["borrowed_objects_unreadable"] = sorted(
                            set(report.get("borrowed_objects_unreadable", ())) | set(part["borrowed_objects_unreadable"])
                        )
                    purged += part["purged_entries"]
                    count += sum(item["decision"] in {"would_reap", "quarantined"} for item in part["rows"])
                    size += part["bytes_quarantined" if apply else "bytes_reclaimable"]
            except (OSError, ValueError):
                report["errors"] += 1
            report["agy_scratch"] = {"count": count, "gb": size / 1e9, "purged": purged}
        if not batch_state and not settled_task_only:
            from lu_machinery.dispatcher import session_retention
            from lu_machinery.hygiene.pytest_retention import sweep_pytest_runs

            report["pytest_retention"] = sweep_pytest_runs(
                apply=apply,
                ledger=ledger,
                run_id=run_id,
                task_root=tasks,
                quarantine_s=quarantine_s if quarantine_s is not None else DEFAULT_QUARANTINE_S,
                repo_root=worktree_root,
            )
            report["errors"] += report["pytest_retention"]["errors"]
            task_inv = load_tasks(tasks)
            active_places = frozenset(
                str(sess["place"])
                for rec in task_inv.records.values()
                if not (isinstance(status := rec.get("status"), str) and status in REAPABLE_STATES)
                and isinstance(sess := rec.get("session"), dict)
                and isinstance(sess.get("place"), str)
            )
            report["kept_sessions"] = session_retention.expire_kept_sessions_dir(
                active_places=active_places, apply=apply and task_inv.complete,
            )
            report["errors"] += report["kept_sessions"]["errors"]
    if ledger.auto_compaction_error:
        report["ledger_compaction_error"] = ledger.auto_compaction_error
        report["errors"] += 1
    report["digest"] = plan_digest(report)
    return report


def _sweep_locked(
    root: Path,
    *,
    tasks: Path,
    repo_root: Path,
    preview: _BorrowerCache,
    skip_held_trees: bool,
    worktree_root: Path,
    include_host_repos: bool = False,
    min_age_s: float,
    scratch: ScratchPolicy | None,
    apply: bool,
    ledger: Ledger,
    run_id: str,
    quarantine_s: float | None,
    digest_limit: int,
    batch_state: bool = False,
    settled_task_only: bool = False,
    recovery_dir: Path | None = None,
    agy: bool = False,
) -> dict[str, Any]:
    offload = not (batch_state or agy) and topology._fs_type_for_path(root) == "tmpfs"
    quarantine_s = _quarantine_window(root, quarantine_s)
    root_fd = os.open(root, _DIR_FLAGS)
    quarantine: Quarantine | None = None
    recovery_summary: dict[str, Any] | None = None
    try:
        entries, malformed = ledger.entries()
        local = {key: entry for key, entry in entries.items() if (entry.original.parent.parent if agy and entry.intent.get("agy_session") else entry.original.parent) == root}
        # Reconcile, restore unledgered leftovers and purge first, so every probe below sees the result.
        rows, errors = reconcile_ledger(local, ledger, run_id, apply=apply, repo_root=repo_root)
        if apply:
            entries, malformed = ledger.entries()
            local = {key: entry for key, entry in entries.items() if (entry.original.parent.parent if agy and entry.intent.get("agy_session") else entry.original.parent) == root}
        residue = {Path(entry.intent["quarantine_path"]) for entry in local.values()
                   if entry.relocation and entry.relocation.get("residue") and os.path.lexists(entry.intent["quarantine_path"])}
        for path in residue:
            rows.append(_bare_row(path.name, "copy_residue", quarantine=path.parent.name))
            errors += 1
        known = frozenset(entry.location for entry in local.values() if entry.state in HELD_STATES) | residue
        recovered, restored, recover_errors = ([], 0, 0) if agy else recover_quarantines(root, root_fd, apply=apply, known=known)
        rows += recovered
        errors += recover_errors
        worktrees, host_alt = _host_worktrees(worktree_root, include_host_repos=include_host_repos)
        sa = {x.resolve() for x in SYSTEM_TEMP_AREAS if x.is_dir()}
        extra_alt = (*host_alt, *(a for a in sorted(sa) if root in sa and a != root))
        borrower_unreadable: set[str] = set()
        borrower_state_box: list[_BorrowerState | None] = [None]

        def check_borrowers() -> _Alternates:
            if batch_state:
                return [], True
            roots = frozenset((root, *extra_alt))
            cached = preview.get(roots)
            if cached is None or monotonic() - cached[1] >= PURGE_BATCH_S:
                _BORROWER_STATE.clear()
                result = borrowed_object_targets(root, extra_alt)
                cached = (result, monotonic(), _BORROWER_STATE.clone())
                preview[roots] = cached
            borrower_state_box[0] = cached[2]
            if not cached[0][1] and cached[2].unreadable:
                borrower_unreadable.update(cached[2].unreadable)
            return cached[0]

        def get_borrower_state() -> _BorrowerState | None:
            return borrower_state_box[0]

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
            apply=apply,
            alternates=check_borrowers,
            _host_alt=host_alt,
            _unreadable=borrower_unreadable,
            _get_state=get_borrower_state,
        )
        rows += purged
        errors += purge_errors
        inventory = load_tasks(tasks)
        references, complete, probe = liveness_snapshot(root)
        managed = protected_roots()
        candidates: list[tuple[int, Path, dict[str, Any]]] = []
        pending: dict[Path, str] | None = {} if skip_held_trees and not (agy or batch_state) else None

        def classify(path: Path, queued: dict[Path, str] | None) -> dict[str, Any]:
            return classify_path(
                path, tasks=inventory, references=references, process_complete=complete,
                worktrees=worktrees, managed=managed, now=time.time(), min_age_s=min_age_s,
                scratch=scratch, agy=agy, batch_state=batch_state,
                alternates=None if apply else check_borrowers,
                skip_held_trees=skip_held_trees, transfer=offload, _pending=queued,
            )

        inspected = []
        for path in sorted(agy_scratch_paths(root) if agy else root.iterdir()):
            if path.name.startswith((QUARANTINE_PREFIX, _TRANSFER_PREFIX)):
                continue
            try:
                if not (path.is_symlink() or path.is_dir() or (scratch is not None and path.is_file())):
                    continue
                row = classify(path, pending)
                inspected.append((len(rows), path))
                rows.append(row)
            except (OSError, ValueError, TaskScratchError):
                errors += 1
                rows.append(_bare_row(path.name, "scan_or_reap_error"))
        proven = _git_blob_in_clones(set(pending.values()), local_git_clones()) if pending else set()
        planned = 0
        for index, path in inspected:
            row = rows[index]
            # Complete a backed tree's file inventory. Preview candidates
            # require actual Git discovery too. Apply always repeats it below.
            if pending is not None and (
                pending.get(path) in proven or (not apply and row.get("git_repos") and row["decision"] == "would_reap")
            ):
                try:
                    row = rows[index] = classify(path, None)
                except (OSError, ValueError, TaskScratchError):
                    errors += 1
                    rows[index] = _bare_row(path.name, "scan_or_reap_error")
                    continue
            if offload and row["decision"] == "would_reap":
                if problem := _disk_problem(row["bytes"] + planned):
                    rows[index] = row | {"decision": "preserve", "reason": problem}
                    continue
                if not apply:
                    planned += row["bytes"]
                    row["to_disk"] = True
            if apply and row["decision"] == "would_reap":
                candidates.append((index, path, row))
        for batch in _batches(candidates):
            # Every pre-rename fingerprint of the batch is taken before its fresh proof, so
            # any write after it differs at the post-rename comparison.
            fresh_alt = check_borrowers() if any(row["kind"] == "directory" for _, _, row, _ in batch) else None
            fresh_refs, fresh_complete, _probe = liveness_snapshot(root)
            fresh_worktrees, fresh_host_alt = _host_worktrees(worktree_root, include_host_repos=include_host_repos)
            moved: list[tuple[int, Path, dict[str, tuple[Any, ...]], str | None]] = []
            for index, path, row, before in batch:
                cand_alt = fresh_alt
                if cand_alt is not None and row["kind"] == "directory":
                    cand_alt, extra_bad = _recheck_borrowers(
                        cand_alt, host_alt=fresh_host_alt, state=get_borrower_state(),
                    )
                    borrower_unreadable.update(extra_bad)
                if cand_alt is not None and row["kind"] == "directory" and not cand_alt[1]:
                    rows[index] = row | {"decision": "preserve", "reason": "borrowed_objects_unknown"}
                    continue
                try:
                    fresh = classify_path(
                        path,
                        tasks=load_tasks(tasks),
                        references=fresh_refs,
                        process_complete=fresh_complete,
                        worktrees=fresh_worktrees,
                        managed=protected_roots(),
                        now=time.time(),
                        min_age_s=min_age_s,
                        scratch=scratch, agy=agy,
                        batch_state=batch_state,
                        alternates=cand_alt, transfer=offload,
                    )
                    if fresh["reason"] in {"borrowed_objects_unknown", "borrowed_git_objects"}:
                        rows[index] = fresh
                        continue
                    if before is None or fresh["decision"] != "would_reap" or proof_digest(fresh) != proof_digest(row):
                        rows[index] = fresh | {"decision": "preserve", "reason": "proof_changed"}
                        continue

                    def before_rename(
                        _p: Path = path, _alt: _Alternates | None = cand_alt, _ha: tuple[Path, ...] = fresh_host_alt,
                    ) -> str | None:
                        if _alt is None:
                            return None
                        latest, bad = _recheck_borrowers(_alt, host_alt=_ha, state=get_borrower_state())
                        borrower_unreadable.update(bad)
                        if not latest[1]:
                            return "borrowed_objects_unknown"
                        if _is_borrowed(_p.resolve(), latest):
                            return "borrowed_git_objects"
                        return None

                    quarantine = quarantine or open_quarantine(root, root_fd)
                    rows[index] = move_entry(
                        path, row, quarantine, root_fd=root_fd, ledger=ledger, run_id=run_id,
                        digest_limit=digest_limit, recovery_dir=recovery_dir,
                        before_rename=before_rename if row["kind"] == "directory" else None,
                    )
                    errors += rows[index]["reason"] == "git_save_failed" or bool(rows[index].get("partial_clone_overdue"))
                    if rows[index]["decision"] == "moved":
                        problem = quarantined_task_problem(quarantine.path / row["name"], path, row, tasks)
                        moved.append((index, quarantine.path / row["name"], before, problem))
                except (OSError, ValueError, TaskScratchError):
                    errors += 1
                    rows[index] = _bare_row(path.name, "scan_or_reap_error")
            if quarantine is None or not moved:
                continue
            # Begins after the last rename of the batch, so it answers for every entry in it.
            fresh_refs, fresh_complete, _probe = liveness_snapshot(quarantine.path)
            for index, held, before, problem in moved:
                try:
                    reason = problem or quarantined_problem(held, before, fresh_refs, fresh_complete)
                    if rows[index].get("agy_session") and (os.path.lexists(root / held.name / "scratch") or _session_busy(root / held.name, fresh_refs, rows[index]["session_quiet"])):
                        reason = "session_resumed"
                    rows[index] = settle_entry(
                        rows[index], reason, quarantine, root_fd=root_fd, ledger=ledger, run_id=run_id
                    )
                    errors += rows[index]["reason"] == "restore_blocked"
                except (OSError, ValueError, TaskScratchError):
                    errors += 1
                    rows[index] = _bare_row(held.name, "scan_or_reap_error")
        if offload:
            retained = purge_entries
            if apply:
                retained = {key: entry for key, entry in ledger.entries()[0].items()
                            if entry.original.parent == root and (key in purge_entries or entry.intent["run_id"] == run_id)}
            errors += _offload_quarantine(
                retained, rows, ledger, run_id, apply=apply, tasks=tasks,
                repo_root=repo_root, alternates=check_borrowers,
                _host_alt=host_alt, _unreadable=borrower_unreadable,
                _get_state=get_borrower_state,
            )
        if recovery_dir is not None and not batch_state and not agy:
            rec_refs, rec_complete = liveness_snapshot(recovery_dir)[:2] if os.path.lexists(recovery_dir) else (references, complete)
            errors += (recovery_summary := expire_recovery_dir(recovery_dir, now=time.time(), retention_s=RECOVERY_RETENTION_S, tasks=load_tasks(tasks), references=rec_refs, process_complete=rec_complete, repo_root=repo_root, apply=apply))["errors"]
    finally:
        if quarantine is not None:
            close_quarantine(quarantine, root_fd)
        os.close(root_fd)
    if apply:
        entries, malformed = ledger.entries()
    free = shutil.disk_usage(root).free
    to_disk = sum(row["bytes"] for row in rows if row.get("to_disk"))
    purgeable_here = sum(row["bytes"] for row in rows if row["decision"] == "would_purge"
                          and not entries[row["ledger_id"]].relocation)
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
        "bytes_to_disk": to_disk,
        "projected_free_bytes": free + purgeable_here + (0 if apply else to_disk),
        **({"borrowed_objects_unreadable": sorted(borrower_unreadable)} if borrower_unreadable else {}),
        **({"recovery_retention": recovery_summary} if recovery_summary is not None else {}),
    }
    report["digest"] = plan_digest(report)
    return report


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    """Counts and byte totals, no entry names; ``collected_files`` names the tasks whose folder waits for a decision.

    The ledger path and any ``borrowed_objects_unreadable`` paths are shown relative to the home directory (``~/...``).
    """
    summary = {key: value for key, value in report.items() if key != "rows"}
    if "pytest_retention" in summary:
        summary["pytest_retention"] = {
            key: value for key, value in summary["pytest_retention"].items() if key != "rows"
        }
    home = str(Path.home())
    if summary["ledger_path"].startswith(home + "/"):
        summary["ledger_path"] = "~" + summary["ledger_path"][len(home) :]
    if "borrowed_objects_unreadable" in summary:
        summary["borrowed_objects_unreadable"] = [
            "~" + p[len(home) :] if p.startswith(home + "/") else p
            for p in summary["borrowed_objects_unreadable"]
        ]
    summary["by_decision"] = dict(sorted(Counter(row["decision"] for row in report["rows"]).items()))
    summary["by_reason"] = dict(sorted(Counter(row["reason"] for row in report["rows"]).items()))
    summary["bytes_by_reason"] = {
        reason: sum(row["bytes"] or 0 for row in report["rows"] if row["reason"] == reason)
        for reason in summary["by_reason"]
    }
    summary["collected_files"] = [
        {"task": row["task"], "bytes": row["bytes"]}
        for row in report["rows"] if row["reason"] in {"collected_files", "purge_collected_files"}
    ]
    # Operators can locate the held folder by device and inode without
    # sending an entry name, remote URL or Git diagnostic to the journal.
    failures = [
        {"device": row["identity"][0], "inode": row["identity"][1], "stage": row["git_save_stage"]}
        for row in report["rows"] if row.get("git_save_stage")
    ]
    if failures:
        summary["git_save_failures"] = failures
    partial = [
        {"device": row["identity"][0], "inode": row["identity"][1], "bytes": row["bytes"],
         **({"task": row["task"]} if row.get("task") else {}),
         **({"overdue": True} if row.get("partial_clone_overdue") else {})}
        for row in report["rows"] if row["reason"] == "partial_clone_incomplete"
    ]
    if partial:
        summary["partial_clone_incomplete"] = partial
    return summary


def restore(ledger: Ledger, entry_id: str) -> dict[str, Any]:
    """Restore a retained entry to its original path, never replacing anything, and verify it.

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
        if entry.transfer:
            return result | {"reason": "copy_unresolved"}
        if not _identity_at(entry.location, entry.identity):
            return result | {"reason": "quarantine_location_missing"}
        if os.path.lexists(entry.original):
            return result | {"reason": "original_path_exists"}
        run_id = new_run_id(time.time())
        if entry.relocation:
            try:
                return result | _transfer_entry(entry, ledger, run_id, state_root(), restoring=True)
            except (OSError, ValueError, TaskScratchError) as error:
                raise LedgerError("interrupted restore needs reconciliation") from error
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
    records, malformed = ledger.read()
    if malformed:
        print(f"tmp-sweep ledger: skipped {malformed} damaged line(s)", file=sys.stderr)
    origins = {r["ledger_id"]: r.get("original_path", "") for r in records if r["event"] == "quarantine"}
    selected = []
    bad_times = 0
    for record in records:
        origin = origins.get(record["ledger_id"], "")
        if (path and path not in origin) or (entry_id and record["ledger_id"] != entry_id):
            continue
        pairs = [(record.get("run_id"), audit_time(record.get("at")))]
        if record.get("compacted") is True:
            pairs.append((record.get("outcome_run_id"), audit_time(record.get("outcome_at"))))
        bad_times += sum(at is None for _, at in pairs)
        if not any(
            (not run_id or rid == run_id)
            and (since is None or (at is not None and at >= since))
            and (until is None or (at is not None and at < until))
            for rid, at in pairs
        ):
            continue
        shown = {"original_path": origin} | record
        if not manifest:
            shown.pop("manifest", None)
            shown.pop("xattr_paths", None)
        selected.append(shown)
    if bad_times:
        print(f"tmp-sweep ledger: {bad_times} missing or damaged timestamp(s)", file=sys.stderr)
    return selected


def quarantine_rows(ledger: Ledger, *, now: float, quarantine_s: float | None) -> list[dict[str, Any]]:
    """Every entry the ledger holds in quarantine: state, age, size, purge date and presence."""
    entries, _ = ledger.entries()
    window = functools.cache(_quarantine_window)
    rows = []
    for entry in sorted(entries.values(), key=lambda item: item.quarantined_at):
        if entry.state not in HELD_STATES:
            continue
        try:
            present = _identity_at(entry.location, entry.identity)
        except OSError:
            present = None
        root = entry.original.parent if entry.relocation else entry.location.parent.parent
        rows.append(
            {
                "ledger_id": entry.ledger_id,
                "state": entry.state,
                "original_path": str(entry.original),
                "quarantine_path": str(entry.location),
                "quarantined_at": entry.intent["at"],
                "age_days": round((now - entry.quarantined_at) / 86400, 2),
                "purge_after": utc_iso(_purge_after(entry, window(root, quarantine_s))),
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
        help="Positive days before purge (default 1 on tmpfs, 7 elsewhere; example 14).",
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
            "Outputs: stdout table or JSON; restore puts one entry back and appends ledger records.\n"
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
        help="Restore one quarantined entry to its original path.",
        description=(
            "Publish the restored entry atomically, never replacing an existing path, "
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
    ledger = Ledger((args.state_dir or default_state_dir()).expanduser(), prefix=LedgerPrefix())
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
            days = args.quarantine_days
            if days is not None and (not math.isfinite(days) or days <= 0):
                parser.error("--quarantine-days must be finite and positive")
            rows = quarantine_rows(ledger, now=time.time(), quarantine_s=None if days is None else days * 86400)
            base_columns = ("ledger_id", "state", "age_days", "allocated_bytes", "purge_after", "present", "original_path")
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
            base_columns = ("at", "event", "ledger_id", "run_id", "original_path", "reason", "outcome", "found", "error")
    except LedgerError as error:
        print(f"ledger unavailable or not durable: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, sort_keys=True, indent=2))
        return 0
    columns = list(base_columns)
    if any(row.get("compacted") is True for row in rows):
        columns.extend(("outcome_at", "outcome_run_id"))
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
            "Use scheduled --help for the combined hourly passes. Use for legacy task residue and, with --unattributed-scratch, quiet hand-made scratch and AGY session scratch (default temp root only); "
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
        help="Limit quarantine and purge to settled-task entries and skip the separate pytest pass (default off).",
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
    parser.add_argument("--recovery-dir", type=Path, default=None, help="Git recovery root (default <state-root>/batch_state/cto-scratch-saved; YYYYMMDD retained 14d).")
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


def _scheduled_summary(part: str, **options: Any) -> dict[str, Any]:
    """Expose the exception class to the unit without private paths or entry names."""
    try:
        if part == "batch-scratch":
            options["temp_root"] = state_paths.batch_state_dir(state_root())
        return summarize(sweep(**options))
    except Exception as exc:
        raise RuntimeError(type(exc).__name__) from exc


def _scheduled(argv: list[str]) -> int:
    """Run the unit's temp passes, sharing only verified ledger lines and the watched task store."""
    parser = argparse.ArgumentParser(
        description="Use for the hourly temp passes. Prints a JSON summary for each pass, even after an error.",
        epilog=(f"Example: python -m {_mod('hygiene', 'tmp_sweep')} scheduled --apply. "
                "Exit codes: 0 complete, 1 any pass failed, 2 invalid arguments. Related: docs/runbooks/tmp-retention.md."),
    )
    parser.add_argument("--apply", action="store_true", help="Apply eligible cleanups. The week-old preview stays read-only.")
    parser.add_argument(
        "--worker-scratch-hours", type=float,
        help="Replace the settled-only and preview passes with one unattributed worker sweep at this age and quiet floor.",
    )
    args = parser.parse_args(argv)
    if args.worker_scratch_hours is not None and (
        not math.isfinite(args.worker_scratch_hours * 3600) or args.worker_scratch_hours <= 0
    ):
        parser.error("--worker-scratch-hours must be finite and positive")
    with contextlib.ExitStack() as stack:
        prefix = LedgerPrefix()
        if not args.apply:
            with contextlib.suppress(OSError, MachineryConfigError):
                directory = default_state_dir()
                watch = _StoreWatch(directory)
                stack.callback(watch.close)

                def quiet() -> bool:
                    events = watch.poll()
                    if events is None or _directory_identity(directory) != watch.identity:
                        prefix.preview_quiet = None
                        return False
                    return not events

                prefix.preview_quiet = quiet
                stack.callback(setattr, prefix, "preview_quiet", None)
        return _scheduled_passes(args, prefix)


def _scheduled_passes(args: argparse.Namespace, prefix: LedgerPrefix) -> int:
    from lu_machinery.maintenance.task_log_retention import DEFAULT_NIGHTLY_HOUR_UTC

    # Keep one full inventory for held-byte readings and overlapping reasons.
    skip_held = datetime.fromtimestamp(time.time(), UTC).hour != DEFAULT_NIGHTLY_HOUR_UTC
    preview: _BorrowerCache = {}
    failed = False
    week = 7 * 86400
    passes: dict[str, dict[str, Any]] = {
        "temp": dict(scratch=ScratchPolicy(), agy=True),
        "worker-scratch": dict(temp_root=_VAR_TMP, settled_task_only=True),
        "worker-scratch-preview": dict(temp_root=_VAR_TMP, scratch=ScratchPolicy(week, week)),
        "batch-scratch": dict(batch_state=True),
    }
    if args.worker_scratch_hours is not None:
        seconds = args.worker_scratch_hours * 3600
        passes["worker-scratch"] = dict(temp_root=_VAR_TMP, scratch=ScratchPolicy(seconds, seconds))
        del passes["worker-scratch-preview"]
    for part, options in passes.items():
        apply = args.apply and part != "worker-scratch-preview"
        try:
            summary = _scheduled_summary(
                part, **options, apply=apply, _prefix=prefix, _preview=preview, _skip_held_trees=skip_held,
            )
            summary["held_trees_skipped"] = skip_held and part != "batch-scratch"
        except RuntimeError as exc:
            # Separate ExecStart lines used to isolate failures. A failed pass cannot earn a mark.
            summary = {"errors": 1, "error": str(exc), "process_probe_complete": False,
                       "task_inventory_complete": False}
        failed |= bool(summary["errors"])
        if args.worker_scratch_hours is not None:
            # The three-part unit records success for all parts only on exit zero.
            failed |= (summary.get("process_probe_complete") is not True
                       or summary.get("task_inventory_complete") is not True)
        print(json.dumps({"part": part, **summary}, sort_keys=True), flush=True)
    return int(failed)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["scheduled"]:
        return _scheduled(argv[1:])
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
            quarantine_s=None if args.quarantine_days is None else args.quarantine_days * 86400,
            digest_limit=int(args.digest_limit_mib * (1 << 20)),
            batch_state=args.batch_state,
            settled_task_only=args.settled_task_only,
            recovery_dir=args.recovery_dir, agy=args.temp_root is None and args.unattributed_scratch,
        )
    except LedgerError as error:
        # The step in progress stays unconfirmed in the ledger, and the next run reconciles it.
        print(f"ledger unavailable or not durable, run stopped: {error}", file=sys.stderr)
        return 1
    except MachineryConfigError as error:
        parser.error(str(error))
    except (ValueError, OSError):
        parser.error("invalid or unreadable temporary/task area; no deletion authorized")
    if "ledger_compaction_error" in report:
        print(f"ledger compaction failed: {report['ledger_compaction_error']}", file=sys.stderr)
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
            f"bytes_to_disk={report['bytes_to_disk']} bytes_reclaimable={report['bytes_reclaimable']} bytes_reclaimed={report['bytes_reclaimed']} free_bytes={report['free_bytes']} projected_free_bytes={report['projected_free_bytes']}"
        )
        if "agy_scratch" in report:
            print("agy_scratch=" + json.dumps(report["agy_scratch"]))
        if "pytest_retention" in report:
            print("pytest_retention=" + json.dumps({
                key: value for key, value in report["pytest_retention"].items() if key != "rows"
            }, sort_keys=True))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
