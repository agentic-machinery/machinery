"""Host-wide test-run slot pool: worker pytest runs and the pre-push gate share the host's CPUs (#10662).

A governed test run takes slots from one pool before it starts its processes and returns them when it ends.
It asks for its xdist worker count (one for a serial run), capped at the pool size so every request can be met,
and waits in a priority-tiered first-come-first-served queue (trusted ``release`` cuts ahead of ``normal`` runs,
FCFS within each tier), printing its position, until that many slots are free. Only the head of the queue takes
slots, so a large request is never starved by smaller ones behind it, and running holders are never preempted.

``flock`` is the only liveness proof. Each slot is a lock file, and each waiting or holding run keeps its ticket
locked. The kernel drops a lock when its process exits, including on SIGKILL, so a crashed run frees its slots
at once. Files a dead process leaves behind are inert and the next waiter reaps them. Lock files are permanent:
deleting one while a holder keeps it open would let a second holder lock a fresh inode.

The pool is ``<fleet scratch root>/test-slots-<uid>``, beside the pre-push gate's ``pre-push-gate-<uid>``.
``LU_SCRATCH_ROOT`` overrides the default root (``DEFAULT_SCRATCH_ROOT``), as in ``scratch.py``. The whole path is
verified from ``/`` as the gate verifies its own (#10654): no directory or link on it may let another user redirect
it, and missing components are created mode 0700 whatever the umask. The pool is owned by this user and mode 0700.
It never falls back to a per-process temp directory, which would split the pool, and it never lies inside a Git
checkout or Git directory.

A holder's descendants run inside its slots through :data:`HOLDER_ENV`. The marker is checked, not trusted: it
counts only while it names a ticket in this pool's ``holders`` directory that this user owns and a live process
locks, whose record carries the marker's count for the same dispatch task, and while every slot that record
claims is locked and its slot file names that ticket and the marker's nonce, minted when the slots were issued.
A sandbox may not choose the pool (:data:`DIR_ENV`, :data:`SCRATCH_ROOT_ENV`). Native read-only
reviews use the launcher-bound pool (:func:`launcher_bound`) at the default location and take
slots only while tests run. Their xdist descendants join holds taken in the same user namespace.
Dispatched write workers use the ordinary host pool. A sandbox with a read-only view of the pool
can still join a ``review`` hold from a trusted launcher (#11230).

A review's governed test runs take turns: one run holds the hold's session lock, and only that run's own
descendants join its turn. They prove it through :data:`SESSION_ENV`, which names the turn's process, its start
time and the descriptor that holds the session lock; the kernel's ancestry and lock tables decide, so a sibling
that copies or guesses the value is refused (``session_unverified``). Every run of a turn also holds the hold's
slot files and its turn file shared, so slots stay taken, and no next turn starts, until the last of those runs
ends, even when the worker that issued the hold ends or is killed first.

Every hold keeps its slot files locked shared once issued. xdist starts a governed run's workers with their inherited
descriptors closed, so each worker joins the hold itself (:func:`join_as_worker`) and keeps its slots taken until
the worker exits, even when the run that started it is killed first.

Environment:
  LU_TEST_SLOTS         on or off. Default on, except where ``CI`` is true, so CI runs are unchanged.
  LU_TEST_SLOTS_COUNT   pool size. Default: half the CPU count, rounded down, and at least 2.
  LU_TEST_SLOTS_WAIT_S  longest wait for slots in seconds (default 3600), then a typed refusal.
  LU_TEST_SLOTS_DIR     absolute pool directory, for tests and experiments.
  LU_TEST_SLOTS_HOLDER  set by a holder for its descendants, which then run inside its slots.
  LU_TEST_SLOTS_SESSION set by the test run that holds a review hold's turn, for its own descendants to prove it.
  LU_TEST_SLOTS_PRIORITY queue priority tier: ``normal`` (default) or ``release`` (trusted host release cuts only).
  LU_TEST_THREAD_CAP    off preserves native thread settings; otherwise governed runs apply native thread caps.

Users: the dispatch pytest plugin (``scripts/ci/pytest_dispatch_cap.py``), the pre-push gate's pytest stage,
dispatch admission's queue-depth check, ``GET /api/ops/v1/test-slots`` and the CLI below.

Stdlib only, without package imports: direct-by-path consumers load this file before project package imports
are trustworthy. It loads stdlib-only siblings for bounded record decoding and capacity accounting. It follows
``scratch.py``'s scratch-root convention through the two constants below, which a test keeps equal to that module.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hmac
import json
import math
import os
import re
import runpy
import secrets
import selectors
import socket
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

# This module also runs directly by path, including under -I. Load only its
# stdlib-only siblings, without importing the rest of the project package.
_json_loads = runpy.run_path(str(Path(__file__).with_name("json_depth.py")))["loads"]

_memory = runpy.run_path(str(Path(__file__).with_name("admission_memory.py")))
MEMORY_FILE = _memory["NAME"]

# The fleet scratch-root convention of scripts/common/scratch.py, minus its per-process temp fallback.
SCRATCH_ROOT_ENV = "LU_SCRATCH_ROOT"
DEFAULT_SCRATCH_ROOT = Path("/var/tmp/lu")
# Matches lu_machinery.host_context.DEFAULT_PATH without importing project packages.
DEFAULT_HOST_CONTEXT_PATH = Path("/etc/machinery/host.v1.json")
_BWRAP_SEARCH_DIRS = ("/usr/local/bin", "/usr/bin", "/bin")
_NAMESPACE_PROBE_TIMEOUT_S = 15.0
_PR_CAPBSET_DROP = 24
# The namespace holder lives until its stdin closes, so the runner can join its namespaces first.
_HOLDER_WAIT = "import os, sys; print(os.getpid(), flush=True); sys.stdin.buffer.read()"

ENABLE_ENV = "LU_TEST_SLOTS"
COUNT_ENV = "LU_TEST_SLOTS_COUNT"
WAIT_ENV = "LU_TEST_SLOTS_WAIT_S"
DIR_ENV = "LU_TEST_SLOTS_DIR"
HOLDER_ENV = "LU_TEST_SLOTS_HOLDER"
SESSION_ENV = "LU_TEST_SLOTS_SESSION"
PRIORITY_ENV = "LU_TEST_SLOTS_PRIORITY"
TASK_ENV = "LEARN_UKRAINIAN_DISPATCH_TASK_ID"
XDIST_AUTO_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"
WORKER_CGROUP_ENV = "LU_WORKER_CGROUP_DIR"
SLOT_CHARGE_ENV = "DISPATCH_TEST_SLOT_MEM_GIB"
DEFAULT_SLOT_CHARGE_BYTES = 512 * 1024 * 1024  # 0.5 GiB fallback matching admission_limits.json test_slot_mem_gib
MIN_DEFAULT_SLOTS = 2
DEFAULT_WAIT_S = 3600.0
POLL_S = 0.1
REPORT_EVERY_S = 30.0
MAX_TICKETS = 1024
MAX_RECORD_BYTES = 4096
PENDING_GRACE_S = 60.0
LINK_LIMIT = 40  # links followed while verifying the pool directory, as Linux's MAXSYMLINKS
STATUS_SCHEMA = "test-slots.status.v1"
EXIT_REFUSED = 75  # EX_TEMPFAIL: the command did not run; retry once slots free up
KINDS = frozenset({"gate", "pytest", "launcher", "review"})
PRIORITY_NORMAL = "normal"
PRIORITY_RELEASE = "release"
PRIORITIES = frozenset({PRIORITY_NORMAL, PRIORITY_RELEASE})
_PRIORITY_RANK = {PRIORITY_RELEASE: 0, PRIORITY_NORMAL: 1}
_RELEASE_PRIORITY_KINDS = frozenset({"gate", "pytest", "launcher"})
RELEASE_QUEUE_DIR = "queue-release"
RELEASE_HELD_SUFFIX = ".held"
READONLY_POOL_ENTRIES = frozenset({MEMORY_FILE, RELEASE_QUEUE_DIR})
BROKER_ENV = "LU_WRITE_BOUNDARY_BROKER"
AGY_REVIEW_BROKER_ENV = "LU_AGY_REVIEW_BROKER"
_BROKER_RELEASE_VERIFY_VERB = "test-slots-release-verify"
_BROKER_TIMEOUT_S = 2.0
_BROKER_MAX_REPLY_BYTES = 65536
_WORKER_CGROUP_EXACT = frozenset({"lu-dispatch.slice"})
_WORKER_CGROUP_PREFIXES = ("lu-worker-", "lu-hand-")
_MAX_ENVIRON_BYTES = 1024 * 1024
SESSION_SUFFIX = ".session"  # a review hold's session lock, beside its holder ticket
TURN_SUFFIX = ".turn"  # every run of a review hold's current turn holds it shared
NONCE_BYTES = 16  # the nonce minted for each hold, recorded in its ticket and its slot files
ANCESTRY_LIMIT = 64  # parents followed when a run proves it descends from the turn
_WHOLE_ID_MAP = ["0", "0", "4294967295"]  # /proc/self/uid_map outside any user namespace
_TRUE = frozenset({"on", "1", "true", "yes"})
_FALSE = frozenset({"off", "0", "false", "no"})
_TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_COUNT_RE = re.compile(r"[0-9]{1,6}")
_NONCE_RE = re.compile(rf"[0-9a-f]{{{2 * NONCE_BYTES}}}")
_TOKEN_RE = re.compile(r"([0-9]{1,10}):([0-9]{1,20}):([0-9]{1,6})")
_PROCESS_FLAGS = ("-n", "--numprocesses")
_AUTO_VALUES = frozenset({"auto", "logical"})


class SlotError(Exception):
    """A typed refusal. ``reason`` is ``invalid_configuration``, ``pool_unavailable``, ``wait_timeout``,
    ``pool_override_refused`` (a sandboxed run chose the pool), ``priority_refused`` (an untrusted,
    dispatched or sandboxed run claimed release priority), ``session_unverified`` (a review turn's
    session value that does not prove this run descends from the run holding the turn), ``hold_ended`` (an
    xdist worker whose run's live hold ended before the worker could join it) or ``namespace_unavailable``
    (the host binding directory is present and cannot be hidden in a mount namespace).

    ``detail`` never names a path, so it is safe in API responses and public logs.
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"test_slots_{reason}: {detail}")
        self.reason = reason
        self.detail = detail


# ---- configuration --------------------------------------------------------------------------------------------


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether governed runs use the pool. Unset means on, except under a true ``CI`` variable."""
    env = os.environ if environ is None else environ
    value = env.get(ENABLE_ENV, "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    if value:
        raise SlotError("invalid_configuration", f"{ENABLE_ENV} must be on or off")
    return env.get("CI", "").strip().lower() not in _TRUE


def pool_size(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    value = env.get(COUNT_ENV, "").strip()
    if value:
        if _COUNT_RE.fullmatch(value) is None or int(value) < 1:
            raise SlotError("invalid_configuration", f"{COUNT_ENV} must be a positive whole number")
        return int(value)
    return max(MIN_DEFAULT_SLOTS, (os.cpu_count() or 0) // 2)


def wait_timeout(environ: Mapping[str, str] | None = None) -> float:
    env = os.environ if environ is None else environ
    value = env.get(WAIT_ENV, "").strip()
    if not value:
        return DEFAULT_WAIT_S
    try:
        seconds = float(value)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        raise SlotError("invalid_configuration", f"{WAIT_ENV} must be a non-negative number of seconds")
    return seconds


def priority(environ: Mapping[str, str] | None = None) -> str:
    """Configured queue priority tier from :data:`PRIORITY_ENV` (default ``normal``)."""
    env = os.environ if environ is None else environ
    value = env.get(PRIORITY_ENV, "").strip().lower()
    if not value:
        return PRIORITY_NORMAL
    if value not in PRIORITIES:
        raise SlotError("invalid_configuration", f"{PRIORITY_ENV} must be normal or release")
    return value


def _is_worker_cgroup_path(raw: str) -> bool:
    """Whether a cgroup v2 path belongs to a dispatched worker slice or unit."""
    return any(part in _WORKER_CGROUP_EXACT or part.startswith(_WORKER_CGROUP_PREFIXES) for part in Path(raw).parts)


def _proc_cgroup_path(pid: int | str = "self") -> str | None:
    """The unified cgroup v2 path of ``pid`` from ``/proc/<pid>/cgroup``, or ``None`` when unreadable."""
    try:
        text = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    paths = [line[3:] for line in text.splitlines() if line.startswith("0::")]
    if len(paths) != 1 or not paths[0].startswith("/") or ".." in paths[0].split("/"):
        return None
    return paths[0]


def _in_worker_cgroup(env: Mapping[str, str] | None = None, *, pid: int | str = "self") -> bool:
    """Whether ``pid`` runs inside a dispatched worker cgroup (fail-closed when unreadable)."""
    cgroup_path = _proc_cgroup_path(pid)
    if cgroup_path is None or _is_worker_cgroup_path(cgroup_path):
        return True
    if pid == "self":
        source = os.environ if env is None else env
        hint = source.get(WORKER_CGROUP_ENV, "").strip()
        if hint and _is_worker_cgroup_path(hint):
            return True
    return False


def _managed_host_binding_verified(path: Path | None = None) -> bool:
    """Whether the managed host binding exists as a real, unmasked, non-worker-writable file.

    On unmanaged hosts (without ``/etc/machinery/host.v1.json``), the dispatcher permits an unscoped
    ``Popen`` fallback for workspace-write workers where cgroups cannot distinguish workers from host
    callers. Requiring a verified managed host binding fails closed on unmanaged hosts and inside
    sandboxes where the binding is masked or hidden.
    """
    target = DEFAULT_HOST_CONTEXT_PATH if path is None else path
    if not target.is_absolute():
        return False
    try:
        parent = os.lstat(target.parent)
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid not in (0, os.geteuid()) or parent.st_mode & 0o022:
            return False
        for ancestor in target.parents:
            if _unsafe_component(os.lstat(ancestor)) is not None:
                return False
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_size > 0
        and info.st_nlink == 1
        and info.st_uid == parent.st_uid
        and not (info.st_mode & 0o022)
    )


def _authorize_release_priority(env: Mapping[str, str], *, kind: str, allow_namespaced: bool = False) -> None:
    """Refuse release priority unless this process is an un-sandboxed, non-worker caller on a managed host."""
    if kind not in _RELEASE_PRIORITY_KINDS:
        raise SlotError("priority_refused", f"release priority is not allowed for {kind} holds")
    if env.get(TASK_ENV, "").strip():
        raise SlotError("priority_refused", f"dispatched workers ({TASK_ENV}) cannot claim release priority")
    if not allow_namespaced and user_namespaced():
        raise SlotError("priority_refused", "a sandboxed run cannot claim release priority")
    if not allow_namespaced and not _managed_host_binding_verified():
        raise SlotError("priority_refused", "release priority requires a verified managed host binding")
    if _in_worker_cgroup(env):
        raise SlotError("priority_refused", "a dispatched worker cgroup cannot claim release priority")


def _resolve_priority(
    requested: str | None,
    *,
    env: Mapping[str, str],
    kind: str,
    allow_namespaced: bool = False,
) -> str:
    configured = priority(env)
    if requested is None:
        selected = configured
    else:
        normalized = requested.strip().lower() if isinstance(requested, str) else ""
        if normalized not in PRIORITIES:
            raise SlotError("invalid_configuration", "priority must be normal or release")
        selected = normalized
    if selected == PRIORITY_RELEASE:
        _authorize_release_priority(env, kind=kind, allow_namespaced=allow_namespaced)
    return selected


def auto_worker_cap(environ: Mapping[str, str] | None = None) -> int | None:
    """Workers ``-n auto`` starts under an existing :data:`XDIST_AUTO_ENV`, read as xdist reads it, else ``None``.

    A driver scope sets it as a memory cap (#9624); a governed run may lower it but never raise it. A negative
    value starts no worker, like ``0``.
    """
    env = os.environ if environ is None else environ
    try:
        return max(0, int(env.get(XDIST_AUTO_ENV, "")))
    except ValueError:  # unset or not a number: xdist ignores it and counts CPUs
        return None


def _validated_cgroup_env_dir(raw: str, cgroup_root: Path) -> Path | None:
    """Validate a launcher-provided cgroup directory stays strictly inside ``cgroup_root``."""
    value = raw.strip()
    if not value or not value.startswith("/") or "\x00" in value:
        return None
    parts = Path(value).parts
    if ".." in parts:
        return None
    try:
        root_real = Path(os.path.realpath(cgroup_root))
        candidate_real = Path(os.path.realpath(value))
        candidate_real.relative_to(root_real)
    except (OSError, ValueError):
        return None
    if candidate_real == root_real:
        return None
    return candidate_real


def _own_cgroup_dir(
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Return this process's cgroup v2 directory under ``cgroup_root``, or ``None`` if unavailable.

    Inside a cgroup namespace (such as ``write_boundary``'s ``bwrap --unshare-all``), ``/proc/self/cgroup``
    reads ``0::/`` while ``/sys/fs/cgroup`` still shows the host hierarchy. When that happens, fall back to
    the launcher-projected ``LU_WORKER_CGROUP_DIR`` validated strictly under ``cgroup_root``.
    """
    try:
        text = proc_cgroup.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    paths = [line[3:] for line in text.splitlines() if line.startswith("0::")]
    if len(paths) != 1 or not paths[0].startswith("/") or ".." in paths[0].split("/"):
        return None
    rel = paths[0].lstrip("/")
    if not rel:
        source = os.environ if env is None else env
        hint = source.get(WORKER_CGROUP_ENV, "")
        if hint:
            return _validated_cgroup_env_dir(hint, cgroup_root)
        return cgroup_root
    return cgroup_root / rel


def _slot_charge_bytes(
    env: Mapping[str, str],
    *,
    pool: Path | None = None,
    size: int | None = None,
) -> int:
    """Per-slot memory charge in bytes: published ``memory.v1`` authority, else env override, else 0.5 GiB."""
    if pool is not None and size is not None:
        try:
            cap = _memory["current"](pool, _memory["pool_cgroup"](env), size)
            if cap is not None and cap.charge > 0:
                return int(cap.charge)
        except (OSError, ValueError):
            pass
    raw = env.get(SLOT_CHARGE_ENV, "").strip()
    if raw:
        try:
            gib = float(raw)
        except ValueError:
            gib = math.nan
        if math.isfinite(gib) and gib > 0.0:
            return max(1, math.ceil(gib * 1024**3))
    return DEFAULT_SLOT_CHARGE_BYTES


def cgroup_slot_cap(
    environ: Mapping[str, str] | None = None,
    *,
    pool: Path | None = None,
    size: int | None = None,
    cgroup_dir: Path | None = None,
    slot_charge_bytes: int | None = None,
) -> int | None:
    """Maximum xdist slots fitting inside this process's finite cgroup ``memory.max``, or ``None`` if uncapped.

    Computes ``max(1, floor((memory.max - non_cache_use) / slot_charge))`` (#2960) so a multi-slot pytest
    run inside a worker cgroup does not OOM-kill itself against the worker's own memory cap.
    """
    env = os.environ if environ is None else environ
    directory = _own_cgroup_dir(env=env) if cgroup_dir is None else cgroup_dir
    if directory is None:
        return None
    try:
        raw_max = (directory / "memory.max").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if not raw_max.isdigit():
        return None
    memory_max = int(raw_max)
    if memory_max <= 0:
        return None
    try:
        raw_current = (directory / "memory.current").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if not raw_current.isdigit():
        return None
    current = int(raw_current)
    cache = _memory["file_cache_bytes"](directory)
    non_cache = max(0, current - cache) if cache is not None else current
    charge = (
        slot_charge_bytes
        if (type(slot_charge_bytes) is int and slot_charge_bytes > 0)
        else _slot_charge_bytes(env, pool=pool, size=size)
    )
    headroom = max(0, memory_max - non_cache)
    return max(1, headroom // charge)


def user_namespaced() -> bool:
    """Whether this process runs in a user namespace that maps only part of the id range, as a sandbox does.

    The kernel writes the map, so a process cannot hide it. An unreadable map counts as namespaced: the caller then
    refuses what a sandbox may not do, which is the safe side.
    """
    try:
        with open("/proc/self/uid_map", encoding="ascii") as handle:
            return handle.read().split() != _WHOLE_ID_MAP
    except OSError:
        return True


def _user_namespace() -> str:
    """This process's user namespace as the kernel names it (``user:[<inode>]``), or empty when unreadable."""
    try:
        return os.readlink("/proc/self/ns/user")
    except OSError:
        return ""


def _default_pool() -> Path:
    return DEFAULT_SCRATCH_ROOT / f"test-slots-{os.geteuid()}"


def _unescape_mount_path(value: str) -> str:
    """A mount point field of ``/proc/self/mountinfo``, whose space, tab, newline and backslash are octal escapes."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def launcher_bound(path: Path) -> bool:
    """Whether the trusted launcher mounted a usable pool exactly at this path.

    The shared review boundary mounts the two ticket directories and the lock files writable inside a
    read-only root. A legacy launcher can bind the writable pool itself (#557). The process cannot
    create mounts, so the kernel distinguishes either view from a directory created by the reviewer.
    """
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    target = str(path)
    mounts: dict[str, tuple[str, ...]] = {}
    for line in lines:
        fields = line.split(" ")
        if len(fields) > 5:
            mount = _unescape_mount_path(fields[4])
            if mount == target or mount.startswith(target + "/"):
                mounts[mount] = tuple(fields[5].split(","))
    if os.path.realpath(path) != target:
        return False
    options = mounts.get(target, ())
    return "rw" in options or (
        "ro" in options
        and all("rw" in mounts.get(str(path / name), ()) for name in ("queue", "holders", "pool.lock"))
    )


def pool_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The pool directory this environment selects; nothing is created.

    A sandboxed process (:func:`user_namespaced`) gets only the default location: a pool it could point at, such as
    one it built in a writable directory, would let it count slots no launcher issued (#11230). There
    :data:`SCRATCH_ROOT_ENV`, when it names a run's private scratch, does not select
    the pool when the launcher bound the host's pool at the default location (:func:`launcher_bound`); otherwise it
    refuses as a choice of pool.
    """
    env = os.environ if environ is None else environ
    override = env.get(DIR_ENV, "").strip()
    root = env.get(SCRATCH_ROOT_ENV, "").strip()
    if (override or root) and user_namespaced():
        if not override and launcher_bound(_default_pool()):
            return _default_pool()
        raise SlotError(
            "pool_override_refused",
            f"a sandboxed run cannot choose the pool; unset {DIR_ENV} and {SCRATCH_ROOT_ENV} so it uses the "
            "launcher's pool at its default location",
        )
    if override:
        if not os.path.isabs(override):
            raise SlotError("invalid_configuration", f"{DIR_ENV} must be an absolute path")
        return Path(override)
    if not root:
        return _default_pool()
    base = Path(root)
    if not base.is_absolute():
        raise SlotError("invalid_configuration", f"{SCRATCH_ROOT_ENV} must be an absolute path")
    return base / f"test-slots-{os.geteuid()}"


# ---- the pool directory ---------------------------------------------------------------------------------------


def _inside_git(path: Path) -> bool:
    """Whether ``path`` or an ancestor is a Git checkout, a linked worktree or a Git directory."""
    for candidate in (path, *path.parents):
        if candidate.name == ".git" or os.path.lexists(candidate / ".git"):
            return True
        if (candidate / "HEAD").is_file() and (candidate / "objects").is_dir() and (candidate / "refs").is_dir():
            return True
    return False


def _unsafe_component(info: os.stat_result) -> str | None:
    """Name the class of a directory or link another user could replace or redirect, or ``None`` if safe.

    Only this user and root are trusted. A directory writable by group or others is safe only when it is
    sticky, as the system temp directories are: there only an entry's owner can rename or replace it.
    """
    kind = "link" if stat.S_ISLNK(info.st_mode) else "directory"
    if info.st_uid not in (0, os.geteuid()):
        return f"a {kind} owned by another user"
    if kind == "directory" and info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not info.st_mode & stat.S_ISVTX:
        return "a directory writable by group or others without the sticky bit"
    return None


def _verified_directory(path: Path, *, create: bool) -> Path | None:
    """Resolve absolute ``path`` from ``/`` one component at a time, so no other user can redirect it.

    The pre-push gate verifies its pytest base temp root the same way (#10654), and both live under one
    scratch root. Every directory passed must be safe (``_unsafe_component``), and a link must be owned by
    this user or root and is followed only into a target that passes the same checks; the pool directory
    itself must not be a link. Missing components are created mode 0700, whatever the umask, after the Git
    check, and verified again: a umask-derived group-writable root would make the gate refuse its own base
    temp. Without ``create`` a missing component returns ``None`` and nothing is written. Raises
    ``SlotError`` for an unsafe, linked or in-Git path, else ``OSError`` when it cannot be inspected or created.
    """

    def verify(info: os.stat_result) -> None:
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise NotADirectoryError(errno.ENOTDIR, "a pool directory component is not a directory")
        problem = _unsafe_component(info)
        if problem is not None:
            raise SlotError(
                "pool_unavailable",
                f"the pool directory or one of its ancestors is {problem}, so another user could redirect it; "
                f"point {SCRATCH_ROOT_ENV} or {DIR_ENV} at a private directory",
            )

    current = Path("/")
    verify(os.lstat(current))
    pending, missing, links = list(reversed(path.parts[1:])), [], 0
    while pending:
        part = pending.pop()
        if part == "..":
            if missing:
                missing.pop()
            else:
                current = current.parent  # an ancestor of a verified directory, so verified itself
            continue
        if missing:
            missing.append(part)
            continue
        try:
            info = os.lstat(current / part)
        except FileNotFoundError:
            missing.append(part)
            continue
        verify(info)
        if not stat.S_ISLNK(info.st_mode):
            current = current / part
            continue
        if not pending:  # link targets stack above the requested path, so this is its last component
            raise SlotError("pool_unavailable", "the pool directory is a symbolic link")
        links += 1
        if links > LINK_LIMIT:
            raise SlotError("pool_unavailable", "the pool directory passes through a link loop")
        target = Path(os.readlink(current / part))
        if target.is_absolute():
            current = Path("/")
        pending.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    if missing and not create:
        return None
    if _inside_git(current.joinpath(*missing)):
        raise SlotError(
            "pool_unavailable",
            f"the pool directory lies inside a Git checkout or Git directory; point {DIR_ENV} or "
            f"{SCRATCH_ROOT_ENV} outside every checkout",
        )
    for part in missing:
        current = current / part
        with contextlib.suppress(FileExistsError):  # a concurrent run created it; verify it like any other
            os.mkdir(current, 0o700)
        info = os.lstat(current)
        verify(info)
        if stat.S_ISLNK(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "a created pool directory component is not a directory")
    return current


def _private_directory(path: Path) -> None:
    """Create ``path`` mode 0700, or accept it only as a real directory this user owns, made private."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SlotError("pool_unavailable", "a pool directory is a symbolic link or not a directory") from None
        raise
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise SlotError("pool_unavailable", "a pool directory belongs to another user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _bound_pool(path: Path) -> Path | None:
    """The launcher-bound pool of a sandboxed process (:func:`launcher_bound`), else ``None``.

    Inside a user namespace that maps only this user the pool's root-owned ancestors show an unmapped owner, so the
    walk of :func:`_verified_directory` cannot tell root from another user there. The launcher verified the whole
    path on the host with real owners before it bound the directory, a bind pins the directory itself rather than
    its name, and the sandbox can neither create nor move a mount. So here only the pool itself is checked: a real
    directory this user owns, private, never created by the sandbox.
    """
    if not user_namespaced() or path != _default_pool() or not launcher_bound(path):
        return None
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise SlotError("pool_unavailable", "the launcher-bound pool directory is not private to this user")
    return path


def _verify_private_readonly_dir(path: Path) -> None:
    """Verify ``path`` is an existing private directory of this user without writing it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return  # legacy read-only pool without release queue
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SlotError("pool_unavailable", "a pool directory is a symbolic link or not a directory") from None
        raise
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SlotError("pool_unavailable", "a pool directory is not private to this user")
    finally:
        os.close(fd)


def _open_pool(env: Mapping[str, str]) -> Path:
    """Return the verified, link-free pool directory with its queue and holder directories, creating them."""
    try:
        selected = pool_dir(env)
        bound = _bound_pool(selected)
        path = bound or _verified_directory(selected, create=True)
        assert path is not None  # creating never reports a missing component
        _private_directory(path)
        for name in ("queue", "holders"):
            _private_directory(path / name)
        if bound is not None:
            _verify_private_readonly_dir(path / RELEASE_QUEUE_DIR)
        else:
            _private_directory(path / RELEASE_QUEUE_DIR)
    except OSError as error:
        raise SlotError("pool_unavailable", f"the pool directory cannot be prepared ({type(error).__name__})") from None
    return path


def prepare_launcher_pool(env: Mapping[str, str], *, mask_unverified: bool = False) -> tuple[list[Path], dict[str, str]]:
    """Prepare the host entries a launcher may bind and their governed execution settings."""
    size = pool_size(env)
    settings = {ENABLE_ENV: "on", COUNT_ENV: str(size), WAIT_ENV: str(wait_timeout(env))}
    if env.get(PRIORITY_ENV, "").strip():
        settings[PRIORITY_ENV] = PRIORITY_NORMAL
    cg_root = Path("/sys/fs/cgroup")
    worker_cg = _own_cgroup_dir(cgroup_root=cg_root, env=env)
    if worker_cg is not None and worker_cg != cg_root:
        try:
            raw_max = (worker_cg / "memory.max").read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            raw_max = ""
        if raw_max.isdigit() and int(raw_max) > 0:
            settings[WORKER_CGROUP_ENV] = str(worker_cg)
    pool = _open_pool(env)
    # Each slot needs one bwrap option and two absolute paths. Leave half the argv budget for
    # the boundary's other mounts, environment, and provider invocation.
    paths_bytes = sum(len(os.fsencode(path)) for path in (pool, _default_pool()))
    mount_bytes = paths_bytes + 2 * len("/slot-999999.lock") + 32
    if size * mount_bytes > os.sysconf("SC_ARG_MAX") // 2:
        raise SlotError("invalid_configuration", "the pool has too many slots to project into the boundary")
    locks = [pool / "pool.lock", *(_slot_path(pool, index) for index in range(size))]
    try:
        for path in locks:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                _check_lock(fd)
            finally:
                os.close(fd)
        if _memory["managed"](pool, env):
            with _memory["authority"](pool, create=True) as fd:
                if os.fstat(fd).st_size and _memory["current"](pool, _memory["pool_cgroup"](env), size) is None:
                    # In particular, never hand a pre-gate debit to an older reader.
                    if mask_unverified:
                        _memory["read"](pool, size)  # malformed data still refuses
                        return [pool / "queue", pool / "holders", pool / RELEASE_QUEUE_DIR, *locks], settings
                    raise ValueError("unverified test memory authority")
                locks.append(pool / MEMORY_FILE)
    except (OSError, ValueError) as error:
        raise SlotError("pool_unavailable", f"a pool lock cannot be prepared ({type(error).__name__})") from None
    if not user_namespaced():
        _reap_release_dir_if_unlocked(pool)
    return [pool / "queue", pool / "holders", pool / RELEASE_QUEUE_DIR, *locks], settings


@contextlib.contextmanager
def _pool_mutex(pool: Path) -> Iterator[bool]:
    """Serialize queue decisions for a moment; ``False`` when another process is deciding now."""
    fd = os.open(pool / "pool.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _check_lock(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def _publish(
    directory: Path,
    record: dict[str, object],
    *,
    dir_fd: int | None = None,
    name: str | None = None,
) -> tuple[Path, int]:
    """Lock a complete record, then rename it into place: no observer can mistake it for a dead one."""
    pending_name = f".{uuid.uuid4().hex}.pending"
    ticket_name = name or f"{time.monotonic_ns():020d}-{uuid.uuid4().hex}.ticket"
    pending: Path | str = pending_name if dir_fd is not None else directory / pending_name
    fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if directory.name in {"holders", "queue", RELEASE_QUEUE_DIR}:
            record = {**record, "ticket_fd": fd}
        os.write(fd, json.dumps(record, sort_keys=True).encode("utf-8"))
        ticket = directory / ticket_name
        if dir_fd is not None:
            os.rename(pending_name, ticket_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.rename(directory / pending_name, ticket)
    except BaseException:
        with contextlib.suppress(OSError):
            if dir_fd is not None:
                os.unlink(pending_name, dir_fd=dir_fd)
            else:
                (directory / pending_name).unlink()
        os.close(fd)
        raise
    return ticket, fd


def _discard(path: Path, fd: int, *, dir_fd: int | None = None) -> None:
    with contextlib.suppress(OSError):
        if dir_fd is not None:
            os.unlink(path.name, dir_fd=dir_fd)
        else:
            path.unlink()
    os.close(fd)


def _read_record(fd: int) -> dict[str, object]:
    try:
        data = os.pread(fd, MAX_RECORD_BYTES + 1, 0)
        record = _json_loads(data, max_depth=512) if len(data) <= MAX_RECORD_BYTES else None
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _open_private_dir_fd(directory: Path) -> int | None:
    """Open ``directory`` without following symlinks and verify user ownership and 0700 privacy.

    Returns ``None`` when ``directory`` does not exist; raises :class:`SlotError` on symlink or privacy failure.
    """
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SlotError("pool_unavailable", "a pool directory is a symbolic link or not a directory") from None
        raise
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SlotError("pool_unavailable", "a pool directory is not private to this user")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _scan_entries(
    directory: Path,
    *,
    reap: bool,
    own: Path | None = None,
    dir_fd: int | None = None,
    stat_out: dict[Path, os.stat_result] | None = None,
) -> list[tuple[Path, dict[str, object]]]:
    """Live tickets in one verified directory with their records (and optional ``fstat`` map)."""
    owned_fd: int | None = None
    if dir_fd is None:
        owned_fd = _open_private_dir_fd(directory)
        if owned_fd is None:
            return []
        scan_fd = owned_fd
    else:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SlotError("pool_unavailable", "a pool directory is not private to this user")
        scan_fd = dir_fd
    try:
        names = sorted(name for name in os.listdir(scan_fd) if name.endswith(".ticket") and not name.startswith("."))
        if len(names) > MAX_TICKETS and not reap:
            raise SlotError("pool_unavailable", f"more than {MAX_TICKETS} tickets; the queue scan stopped")
        live = []
        for name in names:
            path = directory / name
            if path == own:
                live.append((path, {}))
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=scan_fd)
            except FileNotFoundError:  # its holder finished between listing and opening
                continue
            except OSError:  # a symlink or another unsafe entry is never a live ticket
                if reap:
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=scan_fd)
                continue
            try:
                stat_info = os.fstat(fd)
                if not stat.S_ISREG(stat_info.st_mode):
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if stat_out is not None:
                        stat_out[path] = stat_info
                    live.append((path, _read_record(fd)))
                    continue
                if reap:  # names are never reused, so this name still denotes the dead inode
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=scan_fd)
            finally:
                os.close(fd)
        if len(live) > MAX_TICKETS:
            raise SlotError("pool_unavailable", f"more than {MAX_TICKETS} live tickets; no further run may queue")
        return live
    finally:
        if owned_fd is not None:
            os.close(owned_fd)


def _scan(directory: Path, *, reap: bool, own: Path | None = None) -> list[tuple[Path, dict[str, object]]]:
    """Live tickets in queue order with their records; ``reap`` unlinks the ones no process holds.

    When scanning ``pool / "queue"``, also includes live tickets from ``pool / "queue-release"`` so callers
    such as ``host_admission.test_slot_transition()`` observe every queued normal and release waiter without
    relying on mutable companion files in ``pool / "queue"``.

    At most :data:`MAX_TICKETS` may be live. A reaping scan unlinks dead tickets before it counts, so tickets
    left by killed runs or a reboot never refuse the pool for good; the read-only scan stays bounded instead.
    """
    primary = _scan_entries(directory, reap=reap, own=own)
    if directory.name != "queue":
        return primary
    release = _scan_entries(
        directory.parent / RELEASE_QUEUE_DIR, reap=reap and not user_namespaced(), own=own
    )
    if len(primary) + len(release) > MAX_TICKETS:
        raise SlotError("pool_unavailable", f"more than {MAX_TICKETS} live tickets; no further run may queue")
    return [*primary, *release]


def _in_private_pid_namespace() -> bool:
    """Whether this process runs in a private PID namespace where host PIDs are hidden."""
    euid = os.geteuid()
    try:
        proc1_uid = os.lstat("/proc/1").st_uid
    except OSError:
        return True
    if euid != 0 and proc1_uid == euid:
        return True
    if user_namespaced():
        return proc1_uid == euid
    return False


def _proc_owned_by_self(pid: int) -> bool:
    try:
        return os.lstat(f"/proc/{pid}").st_uid == os.geteuid()
    except OSError:
        return False


def _proc_locks_holds_write(
    pid: int, path: Path, *, wanted: tuple[int, int, int] | None = None
) -> bool:
    """Whether ``/proc/locks`` records an exclusive ``FLOCK`` held by ``pid`` on ``path``."""
    try:
        if wanted is None:
            info = os.lstat(path)
            wanted = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        lines = Path("/proc/locks").read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if "->" in fields or "FLOCK" not in fields or "WRITE" not in fields:
            continue
        try:
            idx = fields.index("WRITE")
            lock_pid = int(fields[idx + 1])
            major, minor, inode = fields[idx + 2].split(":")
            if lock_pid == pid and (int(major, 16), int(minor, 16), int(inode)) == wanted:
                return True
        except (ValueError, IndexError):
            continue
    return False


def _holds_lock_alone_status(
    pid: int, fd: int, path: Path, *, wanted: tuple[int, int, int] | None = None
) -> str:
    """Verify ``fd`` of ``pid`` holds the exclusive ``flock`` on ``path``: ``ok``, ``cross_userns`` or ``no``."""
    try:
        if wanted is None:
            info = os.lstat(path)
            wanted = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        with open(f"/proc/{pid}/fdinfo/{fd}", encoding="ascii", errors="replace") as handle:
            lines = handle.read().splitlines()
    except PermissionError:
        if user_namespaced() and _proc_owned_by_self(pid) and _proc_locks_holds_write(pid, path, wanted=wanted):
            return "cross_userns"
        return "no"
    except OSError:
        return "no"
    for line in lines:
        # lock:  1: FLOCK  ADVISORY  WRITE <pid> <major>:<minor>:<inode> 0 EOF; a waiting request carries "->"
        fields = line.split()
        if fields[:1] != ["lock:"] or "->" in fields or "FLOCK" not in fields or "WRITE" not in fields:
            continue
        try:
            major, minor, inode = fields[fields.index("WRITE") + 2].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == wanted:
                return "ok"
        except (ValueError, IndexError):
            continue
    return "no"


def _pid_task_env_status(pid: int) -> str:
    """Whether ``pid`` carries a non-empty :data:`TASK_ENV`: ``clean``, ``cross_userns`` or ``worker``."""
    if pid == os.getpid():
        return "worker" if os.environ.get(TASK_ENV, "").strip() else "clean"
    prefix = f"{TASK_ENV}=".encode("ascii")
    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            data = handle.read(_MAX_ENVIRON_BYTES + 1)
    except PermissionError:
        return "cross_userns" if user_namespaced() and _proc_owned_by_self(pid) else "worker"
    except OSError:
        return "worker"
    if len(data) > _MAX_ENVIRON_BYTES:
        return "worker"
    for entry in data.split(b"\x00"):
        if entry.startswith(prefix) and entry[len(prefix) :].strip():
            return "worker"
    return "clean"


def _broker_verified_release_state(
    env: Mapping[str, str] | None = None,
) -> tuple[frozenset[str], frozenset[str]] | None:
    """Query the host write-boundary or AGY review broker for verified release tickets, or ``None`` fail-closed."""
    source = os.environ if env is None else env
    endpoint = source.get(BROKER_ENV, "").strip() or source.get(AGY_REVIEW_BROKER_ENV, "").strip()
    if not endpoint or "\x00" in endpoint or not os.path.isabs(endpoint):
        return None
    request = json.dumps(
        {"verb": _BROKER_RELEASE_VERIFY_VERB, "request_id": uuid.uuid4().hex, "payload": {}}
    ).encode("ascii")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(_BROKER_TIMEOUT_S)
            directory, name = os.path.split(endpoint)
            if directory and len(os.fsencode(endpoint)) >= 100:
                dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    connection.connect(f"/proc/self/fd/{dir_fd}/{name}")
                finally:
                    os.close(dir_fd)
            else:
                connection.connect(endpoint)
            connection.sendall(request)
            connection.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            total = 0
            while chunk := connection.recv(4096):
                total += len(chunk)
                if total > _BROKER_MAX_REPLY_BYTES:
                    return None
                chunks.append(chunk)
        reply = _json_loads(b"".join(chunks), max_depth=32)
        if not isinstance(reply, dict) or reply.get("returncode") != 0:
            return None
        stdout = reply.get("stdout")
        if not isinstance(stdout, str):
            return None
        body = _json_loads(stdout.encode("utf-8"), max_depth=16)
        if not isinstance(body, dict):
            return None
        queue_names, holder_names = body.get("queue"), body.get("holders")
        if (
            not isinstance(queue_names, list)
            or not isinstance(holder_names, list)
            or not all(isinstance(name, str) for name in queue_names)
            or not all(isinstance(name, str) for name in holder_names)
        ):
            return None
        return frozenset(queue_names), frozenset(holder_names)
    except (OSError, ValueError, UnicodeError):
        return None


def _verify_release_queue_ticket(
    path: Path,
    record: Mapping[str, object],
    *,
    stat_info: os.stat_result | None = None,
    broker_verified: frozenset[str] | None = None,
) -> str:
    """Verify a live ticket in ``queue-release``; downgrade malformed or worker-forged entries to ``normal``.

    Never raises on forged or malformed queue metadata so a rogue ticket cannot DoS the pool.
    """
    if record.get("priority") != PRIORITY_RELEASE:
        return PRIORITY_NORMAL
    kind = record.get("kind")
    if not isinstance(kind, str) or kind not in _RELEASE_PRIORITY_KINDS:
        return PRIORITY_NORMAL
    pid, ticket_fd = record.get("pid"), record.get("ticket_fd")
    if type(pid) is not int or pid <= 0 or type(ticket_fd) is not int or ticket_fd < 0:
        return PRIORITY_NORMAL
    try:
        info = os.lstat(path) if stat_info is None else stat_info
    except OSError:
        return PRIORITY_NORMAL
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        return PRIORITY_NORMAL
    if _in_private_pid_namespace():
        # Inside a private PID namespace (e.g. write_boundary --unshare-pid), host PIDs are hidden from /proc
        # and native workspace-write workers share the host UID. Require host-broker arbitration and fail closed.
        return PRIORITY_RELEASE if broker_verified is not None and path.name in broker_verified else PRIORITY_NORMAL
    if not user_namespaced() and not _managed_host_binding_verified():
        # Unmanaged hosts allow unscoped Popen workspace-write fallback outside worker cgroups; fail closed.
        return PRIORITY_NORMAL
    if not _proc_owned_by_self(pid):
        return PRIORITY_NORMAL
    if _in_worker_cgroup(pid=pid):
        return PRIORITY_NORMAL
    wanted = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    if _holds_lock_alone_status(pid, ticket_fd, path, wanted=wanted) == "no":
        return PRIORITY_NORMAL
    if _pid_task_env_status(pid) == "worker":
        return PRIORITY_NORMAL
    return PRIORITY_RELEASE


def _effective_holder_priority(
    pool: Path,
    path: Path,
    record: Mapping[str, object],
    *,
    stat_info: os.stat_result | None = None,
    broker_verified_holders: frozenset[str] | None = None,
) -> str:
    """Report ``release`` for a holder only when both its host-immutable attestation and ticket verify."""
    if record.get("priority") != PRIORITY_RELEASE:
        return PRIORITY_NORMAL
    nonce = record.get("nonce")
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        return PRIORITY_NORMAL
    try:
        rel_dir_fd = _open_private_dir_fd(pool / RELEASE_QUEUE_DIR)
    except (SlotError, OSError):
        return PRIORITY_NORMAL
    if rel_dir_fd is None:
        return PRIORITY_NORMAL
    try:
        try:
            fd = os.open(
                f"{path.name}{RELEASE_HELD_SUFFIX}",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=rel_dir_fd,
            )
        except OSError:
            return PRIORITY_NORMAL
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                return PRIORITY_NORMAL
            attestation = _read_record(fd)
        finally:
            os.close(fd)
    finally:
        os.close(rel_dir_fd)
    att_nonce = attestation.get("nonce")
    if (
        attestation.get("ticket") != path.name
        or not isinstance(att_nonce, str)
        or not _NONCE_RE.fullmatch(att_nonce)
        or not hmac.compare_digest(att_nonce, nonce)
    ):
        return PRIORITY_NORMAL
    return _verify_release_queue_ticket(
        path, record, stat_info=stat_info, broker_verified=broker_verified_holders
    )


def verified_release_state(environ: Mapping[str, str] | None = None) -> dict[str, list[str]]:
    """Host-side arbitration view for private-PID sandboxes: verified release queue and holder ticket names.

    Read-only and never takes ``pool.lock``. Returns empty lists when the pool is absent, unmanaged, or unreadable.
    """
    env = os.environ if environ is None else environ
    if _in_private_pid_namespace():
        return {"queue": [], "holders": []}
    if not user_namespaced() and not _managed_host_binding_verified():
        return {"queue": [], "holders": []}
    try:
        selected = pool_dir(env)
        path = _bound_pool(selected) or _verified_directory(selected, create=False)
        if path is None:
            return {"queue": [], "holders": []}
        pool_fd = _open_private_dir_fd(path)
        if pool_fd is None:
            return {"queue": [], "holders": []}
        os.close(pool_fd)
        queue_stats: dict[Path, os.stat_result] = {}
        queue_verified = sorted(
            ticket.name
            for ticket, record in _scan_entries(path / RELEASE_QUEUE_DIR, reap=False, stat_out=queue_stats)
            if _verify_release_queue_ticket(ticket, record, stat_info=queue_stats.get(ticket)) == PRIORITY_RELEASE
        )
        holder_stats: dict[Path, os.stat_result] = {}
        holders_verified = sorted(
            ticket.name
            for ticket, record in _scan_entries(path / "holders", reap=False, stat_out=holder_stats)
            if _effective_holder_priority(path, ticket, record, stat_info=holder_stats.get(ticket)) == PRIORITY_RELEASE
        )
        return {"queue": queue_verified, "holders": holders_verified}
    except (SlotError, OSError):
        return {"queue": [], "holders": []}


def _ordered_queue(
    pool: Path,
    *,
    reap: bool,
    own: Path | None = None,
    own_priority: str = PRIORITY_NORMAL,
    environ: Mapping[str, str] | None = None,
    broker_verified_queue: frozenset[str] | None = None,
    release_dir_fd: int | None = None,
    verification_unavailable_out: list[bool] | None = None,
) -> list[tuple[Path, dict[str, object], str]]:
    """Live queue tickets in acquisition order: verified ``queue-release`` FCFS, then ``queue`` FCFS.

    Tickets in ``queue`` always stay ``normal`` regardless of their JSON contents so a worker with
    write access to ``queue`` can never promote its own or another waiter's ticket to ``release``.
    """
    normal_live = _scan_entries(pool / "queue", reap=reap, own=own if own_priority == PRIORITY_NORMAL else None)
    release_stats: dict[Path, os.stat_result] = {}
    release_live = _scan_entries(
        pool / RELEASE_QUEUE_DIR,
        reap=reap and (release_dir_fd is not None or not user_namespaced()),
        own=own if own_priority == PRIORITY_RELEASE else None,
        dir_fd=release_dir_fd,
        stat_out=release_stats,
    )
    if len(normal_live) + len(release_live) > MAX_TICKETS:
        raise SlotError("pool_unavailable", f"more than {MAX_TICKETS} live tickets; no further run may queue")
    verified_queue = broker_verified_queue
    if release_live and _in_private_pid_namespace() and verified_queue is None:
        broker_state = _broker_verified_release_state(environ)
        if broker_state is None:
            if verification_unavailable_out is not None:
                verification_unavailable_out.append(True)
            verified_queue = frozenset()
        else:
            verified_queue = broker_state[0]
    annotated = [(path, record, PRIORITY_NORMAL) for path, record in normal_live]
    annotated.extend(
        (
            path,
            record,
            own_priority
            if path == own
            else _verify_release_queue_ticket(
                path, record, stat_info=release_stats.get(path), broker_verified=verified_queue
            ),
        )
        for path, record in release_live
    )
    annotated.sort(key=lambda item: (_PRIORITY_RANK[item[2]], item[0].name))
    return annotated


def _reap_release_held(pool: Path, *, dir_fd: int | None = None) -> None:
    """Remove release-holder attestations in ``queue-release`` whose holder ticket is gone."""
    release_dir = pool / RELEASE_QUEUE_DIR
    holders_dir = pool / "holders"
    owned_fd: int | None = None
    if dir_fd is None:
        try:
            owned_fd = _open_private_dir_fd(release_dir)
        except (SlotError, OSError):
            return
        if owned_fd is None:
            return
        scan_fd = owned_fd
    else:
        scan_fd = dir_fd
    try:
        try:
            names = [
                name
                for name in os.listdir(scan_fd)
                if name.endswith(RELEASE_HELD_SUFFIX) and not name.startswith(".")
            ]
        except OSError:
            return
        for name in names:
            holder_name = name.removesuffix(RELEASE_HELD_SUFFIX)
            if not holder_name or "/" in holder_name or holder_name in {".", ".."}:
                continue
            if not os.path.lexists(holders_dir / holder_name):
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=scan_fd)
    finally:
        if owned_fd is not None:
            os.close(owned_fd)


def _reap_pending(directory: Path, *, dir_fd: int | None = None) -> None:
    """Remove registrations a process abandoned between creating and publishing them."""
    cutoff = time.time() - PENDING_GRACE_S
    owned_fd: int | None = None
    if dir_fd is None:
        try:
            owned_fd = _open_private_dir_fd(directory)
        except (SlotError, OSError):
            return
        if owned_fd is None:
            return
        scan_fd = owned_fd
    else:
        scan_fd = dir_fd
    try:
        try:
            names = [name for name in os.listdir(scan_fd) if name.startswith(".") and name.endswith(".pending")]
        except OSError:
            return
        for name in names:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=scan_fd)
            except OSError:
                continue
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=scan_fd)
            finally:
                os.close(fd)
    finally:
        if owned_fd is not None:
            os.close(owned_fd)


def _reap_release_dir_if_unlocked(pool: Path) -> None:
    """Best-effort non-blocking host reap of dead tickets, stale pending files, and orphaned .held markers."""
    try:
        with _pool_mutex(pool) as acquired:
            if acquired:
                _scan_entries(pool / RELEASE_QUEUE_DIR, reap=True)
                _reap_pending(pool / RELEASE_QUEUE_DIR)
                _reap_release_held(pool)
    except (OSError, SlotError):
        pass


def _reap_sessions(directory: Path) -> None:
    """Remove review session and turn files whose holder ticket is gone: no live marker can name them any more.

    A run still inside a turn keeps its descriptors, and with them its locks on the slot files, which is what keeps
    those slots taken; the names are only how new runs find a live hold.
    """
    for suffix in (SESSION_SUFFIX, TURN_SUFFIX):
        for path in directory.glob(f"*{suffix}"):
            if not os.path.lexists(path.with_suffix(".ticket")):
                with contextlib.suppress(OSError):
                    path.unlink()


def _slot_path(pool: Path, index: int) -> Path:
    return pool / f"slot-{index:03d}.lock"


def _check_lock(fd: int) -> None:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise SlotError("pool_unavailable", "a pool lock is not a private regular file")


def locked_slots(pool: Path, size: int) -> set[int]:
    """Count kernel locks, even after the issuing ticket has gone away.

    Unlike the diagnostic status view, any unreadable lock makes the decision
    unavailable. Callers hold pool.lock, so only releases can race the scan.
    """
    if not 1 <= size <= _memory["MAX_SLOTS"]:
        raise SlotError("invalid_configuration", "shared memory accounting requires 1 to 8 test slots")
    locked = set()
    for index in range(_memory["MAX_SLOTS"]):
        try:
            fd = os.open(_slot_path(pool, index), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue  # slots are created lazily
        try:
            _check_lock(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if index >= size:
                    raise SlotError("pool_unavailable", "a live slot exceeds the configured pool size") from None
                locked.add(index)
        finally:
            os.close(fd)
    return locked


def verified_claims(pool: Path, locked: set[int]) -> dict[str, tuple[int, int]]:
    """Verify the ticket's exclusive file lock in the named process, then each slot.

    A recycled or namespace-local PID, stale ticket, or mismatched count cannot
    identify a host scope. The slots still count at their full price.
    """
    claims: dict[str, tuple[int, int]] = {}
    seen: set[int] = set()
    for path, record in _scan(pool / "holders", reap=False):
        task = _task_label(record.get("task_id"))
        pid, nonce, slots = record.get("pid"), record.get("nonce"), record.get("slots")
        if (task == "unknown" or task in claims or type(pid) is not int or pid <= 0
                or type(ticket_fd := record.get("ticket_fd")) is not int or ticket_fd < 0
                or not _holds_lock_alone(pid, ticket_fd, path)
                or not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce)
                or not isinstance(slots, list) or not slots or len(slots) != _whole(record.get("held"))):
            return {}
        for index in slots:
            if (type(index) is not int or index not in locked or index in seen
                    or not _slot_claimed_by(pool, index, path.name, nonce)):
                return {}
            seen.add(index)
        claims[task] = (pid, len(slots))
    return claims if seen == locked else {}


def _pays_from_its_own_cap(env: Mapping[str, str]) -> bool:
    """Whether this run's memory counts against a placed worker's own cap instead of the shared slice.

    A placed worker (``lu-hand-*``) runs beside the slice under a finite ``memory.max``, and
    :func:`cgroup_slot_cap` already fits the run inside it. An explicitly configured slice keeps its accounting.
    """
    if env.get("LU_SLICE_CGROUP", "").strip():
        return False
    directory = _own_cgroup_dir(env=env)
    if (directory is None or not any(part.startswith("lu-hand-") for part in directory.parts)
            or directory.is_relative_to(_memory["pool_cgroup"](env))):
        return False
    try:
        return (directory / "memory.max").read_text(encoding="ascii").strip().isdigit()
    except (OSError, UnicodeError):
        return False


def memory_available(pool: Path, env: Mapping[str, str], size: int, count: int) -> bool:
    if not _memory["managed"](pool, env):
        return True
    total = len(locked_slots(pool, size)) + count
    return total <= size and (_pays_from_its_own_cap(env) or bool(_memory["fits"](pool, env, size, total)))


def _take_slots(pool: Path, count: int, size: int) -> list[tuple[int, int]] | None:
    """Lock ``count`` free slot files, or none at all.

    A slot is free only when no process holds its file in any mode: holds, the runs of a review turn and xdist
    workers hold it shared.
    """
    taken: list[tuple[int, int]] = []
    try:
        for index in range(size):
            fd = os.open(_slot_path(pool, index), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            taken.append((index, fd))
            if len(taken) == count:
                return taken
    except BaseException:
        for _, fd in taken:
            os.close(fd)
        raise
    for _, fd in taken:
        os.close(fd)
    return None


# ---- holding slots --------------------------------------------------------------------------------------------


class Hold:
    """Slots held for one run. ``release()``, or the end of the holding process, returns them."""

    def __init__(
        self,
        *,
        count: int,
        requested: int,
        pool_size: int,
        waited: float,
        queue_position: int,
        record: Path | None = None,
        nonce: str = "",
        descriptors: tuple[int, ...] = (),
        companions: tuple[Path, ...] = (),
        session_environment: Mapping[str, str] | None = None,
        priority: str = PRIORITY_NORMAL,
    ) -> None:
        self.count = count
        self.requested = requested
        self.pool_size = pool_size
        self.waited = waited
        self.queue_position = queue_position
        self.priority = priority
        self._record = record
        self._nonce = nonce
        self._descriptors = descriptors
        self._companions = companions  # a review hold's session and turn files, removed with its record
        self._session_environment = dict(session_environment or {})
        self._released = False

    @classmethod
    def inherited(cls, count: int) -> Hold:
        """The slots of a live ancestor holder: nothing to release, and children inherit its marker."""
        return cls(count=count, requested=count, pool_size=count, waited=0.0, queue_position=0)

    def marker(self) -> str:
        """``<count>:<nonce>:<holder record>`` for :data:`HOLDER_ENV`; empty for an inherited hold."""
        return f"{self.count}:{self._nonce}:{self._record}" if self._record is not None else ""

    def environment(self) -> dict[str, str]:
        """Variables a child needs to run inside these slots rather than queue for its own."""
        marker = {HOLDER_ENV: self.marker()} if self._record is not None else {}
        return {**marker, **self._session_environment}

    def inheritable(self) -> None:
        """Keep the locks across ``exec``, so the command itself holds the slots until it exits."""
        for fd in self._descriptors:
            os.set_inheritable(fd, True)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        for path in (self._record, *self._companions):
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink()
        for fd in self._descriptors:
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> Hold:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _task_label(value: object) -> str:
    return value if isinstance(value, str) and _TASK_RE.fullmatch(value) else "unknown"


def _print_progress(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def acquire(
    requested: int,
    *,
    kind: str,
    task_id: str | None = None,
    wait_s: float | None = None,
    progress: Callable[[str], None] | None = None,
    environ: Mapping[str, str] | None = None,
    priority: str | None = None,
) -> Hold:
    """Wait in priority-tiered FIFO order for ``min(requested, pool size)`` slots and hold them.

    Trusted host ``release`` requests wait ahead of ``normal`` runs without preempting active holders;
    equal-priority waiters remain FCFS and only the queue head takes slots. Raises :class:`SlotError` on
    invalid configuration, unauthorized release priority (``priority_refused``), an unusable pool directory,
    or a wait longer than ``wait_s`` (default :data:`WAIT_ENV`). The caller decides whether the pool is
    :func:`enabled`.
    """
    return _acquire(
        requested,
        kind=kind,
        task_id=task_id,
        wait_s=wait_s,
        progress=progress,
        environ=environ,
        requested_priority=priority,
        allow_namespaced_release=False,
    )


def _acquire(
    requested: int,
    *,
    kind: str,
    task_id: str | None = None,
    wait_s: float | None = None,
    progress: Callable[[str], None] | None = None,
    environ: Mapping[str, str] | None = None,
    requested_priority: str | None = None,
    allow_namespaced_release: bool = False,
    release_dir_fd: int | None = None,
) -> Hold:
    if kind not in KINDS:
        raise ValueError(f"unknown slot holder kind: {kind!r}")
    env = os.environ if environ is None else environ
    enabled(env)  # invalid settings refuse even an explicit request
    size = pool_size(env)
    configured_wait = wait_timeout(env)
    effective_priority = _resolve_priority(
        requested_priority, env=env, kind=kind, allow_namespaced=allow_namespaced_release
    )
    limit = configured_wait if wait_s is None else wait_s
    pool = _open_pool(env)
    count = min(max(1, int(requested)), size)
    mem_cap = cgroup_slot_cap(env, pool=pool, size=size)
    if mem_cap is not None:
        count = min(count, mem_cap)
    report = progress or _print_progress
    identity = {
        "kind": kind,
        "priority": effective_priority,
        "task_id": _task_label(task_id if task_id is not None else env.get(TASK_ENV)),
        "pid": os.getpid(),
        "userns": _user_namespace(),  # only runs in this namespace join a non-review hold from a sandbox (#557)
        "requested": int(requested),
        "queued_at": time.time(),
    }
    queue_dir = pool / RELEASE_QUEUE_DIR if effective_priority == PRIORITY_RELEASE else pool / "queue"
    queue_dir_fd = release_dir_fd if effective_priority == PRIORITY_RELEASE else None
    started = time.monotonic()
    try:
        ticket, ticket_fd = _publish(queue_dir, identity, dir_fd=queue_dir_fd)
    except OSError as error:
        raise SlotError("pool_unavailable", f"cannot join the queue ({type(error).__name__})") from None
    last_report: tuple[int, int] | None = None
    reported_at = started
    first_position = 0
    priority_note = f"priority {effective_priority}; " if effective_priority != PRIORITY_NORMAL else ""
    try:
        while True:
            with _pool_mutex(pool) as deciding:
                if deciding:
                    verification_unavailable: list[bool] = []
                    live = [
                        path
                        for path, _, _ in _ordered_queue(
                            pool,
                            reap=True,
                            own=ticket,
                            own_priority=effective_priority,
                            environ=env,
                            release_dir_fd=queue_dir_fd,
                            verification_unavailable_out=verification_unavailable,
                        )
                    ]
                    if ticket not in live:
                        raise SlotError("pool_unavailable", "this run's queue ticket disappeared")
                    position, depth = live.index(ticket) + 1, len(live)
                    first_position = first_position or position
                    if position == 1:
                        _scan_entries(pool / "holders", reap=True)
                        _reap_sessions(pool / "holders")
                        _reap_pending(pool / "queue")
                        _reap_pending(pool / "holders")
                        if queue_dir_fd is not None or not user_namespaced():
                            _reap_pending(pool / RELEASE_QUEUE_DIR, dir_fd=queue_dir_fd)
                            _reap_release_held(pool, dir_fd=queue_dir_fd)
                        # When a private-PID normal waiter cannot reach the host broker while live
                        # queue-release tickets exist, defer acquisition rather than treating an
                        # unavailable verdict as a negative classification.
                        defer_for_unverified_release = (
                            bool(verification_unavailable) and effective_priority == PRIORITY_NORMAL
                        )
                        slots = (
                            _take_slots(pool, count, size)
                            if (not defer_for_unverified_release and memory_available(pool, env, size, count))
                            else None
                        )
                        if slots is not None:
                            return _hold(
                                pool,
                                identity,
                                slots,
                                count,
                                size,
                                started,
                                first_position,
                                ticket,
                                ticket_fd,
                                release_dir_fd=queue_dir_fd,
                            )
            waited = time.monotonic() - started
            if deciding and ((position, depth) != last_report or time.monotonic() - reported_at >= REPORT_EVERY_S):
                report(
                    f"TEST SLOTS: waiting for {count} of {size} slot(s); {priority_note}queue position {position}/{depth}; "
                    f"waited {waited:.1f}s (limit {limit:g}s)"
                )
                last_report, reported_at = (position, depth), time.monotonic()
            if waited >= limit:
                where = f"at queue position {position}/{depth}" if last_report else "before reaching the queue"
                raise SlotError(
                    "wait_timeout",
                    f"waited {waited:.1f}s for {count} of {size} slot(s) {where} (limit {limit:g}s, {WAIT_ENV})",
                )
            time.sleep(min(POLL_S, max(0.0, limit - waited)))
    except OSError as error:
        _discard(ticket, ticket_fd, dir_fd=queue_dir_fd)
        raise SlotError("pool_unavailable", f"the pool could not be read ({type(error).__name__})") from None
    except BaseException:
        _discard(ticket, ticket_fd, dir_fd=queue_dir_fd)
        raise


def _hold(
    pool: Path,
    identity: dict[str, object],
    slots: list[tuple[int, int]],
    count: int,
    size: int,
    started: float,
    position: int,
    ticket: Path,
    ticket_fd: int,
    *,
    release_dir_fd: int | None = None,
) -> Hold:
    """Publish the holder record and leave the queue while the queue decision is still serialized.

    The record carries a nonce minted here, never an inherited value, and each slot file names the ticket and that
    nonce: the pool's own record of who holds the slot, which a marker must match. Every hold then keeps its slots
    shared, so the runs of a review's turns and the xdist workers of any run inside it can hold them too and keep
    them taken after this process ends. A ``review`` hold also gets its session and turn files (created exclusive,
    mode 0600). A ``release`` hold records its host-immutable attestation in ``queue-release``.
    """
    waited = time.monotonic() - started
    nonce = secrets.token_hex(NONCE_BYTES)
    record = {
        **identity,
        "held": count,
        "slots": [index for index, _ in slots],
        "nonce": nonce,
        "acquired_at": time.time(),
        "waited_s": round(waited, 3),
    }
    descriptors = tuple(fd for _, fd in slots)
    try:
        holder, holder_fd = _publish(pool / "holders", record)
    except BaseException:
        for fd in descriptors:
            os.close(fd)
        raise
    review = identity["kind"] == "review"
    is_release = identity.get("priority") == PRIORITY_RELEASE
    companions: list[Path] = [holder.with_suffix(SESSION_SUFFIX), holder.with_suffix(TURN_SUFFIX)] if review else []
    created: list[tuple[Path, int | None]] = []
    try:
        claim = json.dumps({"ticket": holder.name, "nonce": nonce}, sort_keys=True).encode("utf-8")
        for fd in descriptors:
            os.ftruncate(fd, 0)
            os.pwrite(fd, claim, 0)
        for path in companions:  # created before any marker names the hold, so every run joining it finds them
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
            created.append((path, None))
        if is_release:
            held_name = f"{holder.name}{RELEASE_HELD_SUFFIX}"
            held_path = pool / RELEASE_QUEUE_DIR / held_name
            held_target: Path | str = held_name if release_dir_fd is not None else held_path
            held_fd = os.open(
                held_target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=release_dir_fd
            )
            try:
                os.write(held_fd, claim)
            finally:
                os.close(held_fd)
            created.append((held_path, release_dir_fd))
            if release_dir_fd is None:
                companions.append(held_path)
        for fd in descriptors:  # still inside the pool mutex: no other run takes a slot between the two modes
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BaseException:
        for path, dir_fd in created:
            with contextlib.suppress(OSError):
                if dir_fd is not None:
                    os.unlink(path.name, dir_fd=dir_fd)
                else:
                    path.unlink()
        _discard(holder, holder_fd)
        for fd in descriptors:
            os.close(fd)
        raise
    _discard(ticket, ticket_fd, dir_fd=release_dir_fd)
    return Hold(
        count=count,
        requested=int(identity["requested"]),  # type: ignore[call-overload]
        pool_size=size,
        waited=waited,
        queue_position=position,
        record=holder,
        nonce=nonce,
        descriptors=(*descriptors, holder_fd),
        companions=tuple(companions),
        priority=str(identity.get("priority", PRIORITY_NORMAL)),
    )


class _Marked(NamedTuple):
    """A verified marker: the hold's slot count, kind, ticket, claimed slots and issued nonce."""

    count: int
    kind: str
    record: Path
    slots: tuple[int, ...]
    nonce: str


def _parse_marker(value: str) -> tuple[int, str, Path] | None:
    """``(count, nonce, ticket)`` from ``<count>:<nonce>:<ticket>``, else ``None``."""
    count, _, rest = value.partition(":")
    nonce, _, record = rest.partition(":")
    path = Path(record)
    if _COUNT_RE.fullmatch(count) is None or int(count) < 1 or _NONCE_RE.fullmatch(nonce) is None:
        return None
    if not path.is_absolute() or path.parent.name != "holders" or path.suffix != ".ticket":
        return None
    return int(count), nonce, path


def _slot_claimed_by(pool: Path, index: int, ticket: str, nonce: str) -> bool:
    """Whether slot ``index`` is locked and its slot file names ``ticket`` and ``nonce``.

    Only reads, so a sandbox that mounts the pool read-only can check it. Probing a free slot locks it for a moment,
    as the queue's own liveness scans do; closing the descriptor drops that lock.
    """
    try:
        fd = os.open(_slot_path(pool, index), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            return False  # nobody holds it, so no hold owns it
        claim = _read_record(fd)
    finally:
        os.close(fd)
    return claim.get("ticket") == ticket and hmac.compare_digest(str(claim.get("nonce", "")), nonce)


def _live_holder(env: Mapping[str, str]) -> _Marked | None:
    """The live hold :data:`HOLDER_ENV` names, else ``None``.

    The marker is checked, not trusted. It counts only when it names a ticket in the ``holders`` directory of the
    pool this environment selects, the ticket is a regular file this user owns, a live process holds its lock (a
    dead holder's record is unlocked, so a stale variable is ignored), its record holds exactly the marked count,
    and the run names no dispatch task other than the hold's. (A run that names none, such as a test the suite runs
    without the agent's identity, stays inside its ancestor's slots, as before.) Then the pool itself must agree:
    every slot the record claims is locked, and its slot file names this ticket and the marker's nonce, the one
    minted when the slots were issued. A hand-written ticket, a copy claiming another run's slots or free ones, or a ticket in a pool the
    caller made without holding its slots therefore runs nothing. A sandboxed process (:func:`user_namespaced`)
    cannot choose the pool (:func:`pool_dir` refuses, typed) and may join only a ``review`` hold. Only reads, so a
    sandbox that mounts the pool read-only can check a marker its trusted launcher issued.
    """
    parsed = _parse_marker(env.get(HOLDER_ENV, ""))
    if parsed is None:
        return None
    count, nonce, path = parsed
    pool = pool_dir(env)  # a sandbox's pool override refuses here, typed, rather than counting as no marker
    try:
        if os.path.realpath(path.parent.parent) != os.path.realpath(pool):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held = _read_record(fd)
        else:
            return None
    finally:
        os.close(fd)
    kind = held.get("kind")
    if _whole(held.get("held")) != count or not isinstance(kind, str) or kind not in KINDS:
        return None
    claimed = held.get("slots")
    if not isinstance(claimed, list) or len(claimed) != count or any(_whole(index) is None for index in claimed):
        return None
    slots = tuple(claimed)
    if len(set(slots)) != count:
        return None
    tasks = {_task_label(held.get("task_id")), _task_label(env.get(TASK_ENV))} - {"unknown"}
    if len(tasks) > 1:
        return None
    # A sandboxed run joins a hold its trusted launcher issued only as a review turn (#11230). A hold a run in the
    # same sandbox took in the launcher-bound pool (#557) is that sandbox's own, and its xdist workers join it.
    if kind != "review" and user_namespaced() and (not held.get("userns") or held.get("userns") != _user_namespace()):
        return None
    root = path.parent.parent
    if not all(_slot_claimed_by(root, index, path.name, nonce) for index in slots):
        return None
    return _Marked(count, kind, path, slots, nonce)


def inherited_hold(environ: Mapping[str, str] | None = None) -> int | None:
    """Slots of the live ancestor holder :data:`HOLDER_ENV` names (checked as :func:`_live_holder`), else ``None``."""
    found = _live_holder(os.environ if environ is None else environ)
    return found.count if found is not None else None


def join_inherited(
    environ: Mapping[str, str] | None = None,
    *,
    wait_s: float | None = None,
    progress: Callable[[str], None] | None = None,
) -> Hold | None:
    """Run inside a live ancestor's slots, or ``None`` when no valid marker names one.

    A ``review`` hold serves every test run of one sandboxed review, so its runs take turns. A run without
    :data:`SESSION_ENV` waits, up to ``wait_s`` (default :data:`WAIT_ENV`), for the hold's session lock and then
    for every run of the previous turn to end, and holds the turn until it ends. Its descendants (xdist workers,
    through :func:`join_as_worker`; a pytest a test starts; a run the launcher execs) receive :data:`SESSION_ENV`, a
    token naming the turn's process, its start time and the descriptor holding the session lock, and join that turn
    without waiting once the kernel confirms the named process is this run or one of its ancestors and holds the
    lock through that descriptor. Every run of a turn holds the hold's slot files and its turn file shared until it
    ends, so the slots stay taken while any of them runs, whatever happens to the issuing worker.

    Raises :class:`SlotError`: ``session_unverified`` for a session value that proves nothing (a path, a copied
    token, a turn that ended), ``wait_timeout``, ``pool_override_refused`` (see :func:`pool_dir`), or
    ``pool_unavailable`` when the hold's files are unusable. Other holds keep the per-run inheritance of
    :func:`inherited_hold`.
    """
    env = os.environ if environ is None else environ
    found = _live_holder(env)
    if found is None:
        return None
    if found.kind != "review":
        return Hold.inherited(found.count)
    session = found.record.with_suffix(SESSION_SUFFIX)
    turn = found.record.with_suffix(TURN_SUFFIX)
    token = env.get(SESSION_ENV, "")
    limit = wait_timeout(env) if wait_s is None else wait_s
    report = progress or _print_progress
    started = time.monotonic()
    descriptors: list[int] = []
    try:
        if token:
            _verify_turn_token(token, session)
            turn_fd = _share(turn)
            if turn_fd is None:  # only the next turn's run holds it alone, so this run's turn has ended
                raise SlotError("session_unverified", f"the review's turn that {SESSION_ENV} names has ended")
            descriptors.append(turn_fd)
        else:
            session_fd, _ = _join_session(session, limit, report)
            descriptors.append(session_fd)
            descriptors.append(_wait_for_turn(turn, started + limit, limit, report))
            token = f"{os.getpid()}:{_start_ticks(os.getpid())}:{session_fd}"
        shared = _share_slots(found, descriptors)
        if env.get(SESSION_ENV):  # the turn this run proved is still the one whose files it now holds
            _verify_turn_token(token, session)
        # The hold ended while this run waited or joined when a slot is held alone or no longer names it.
        if not shared or _live_holder(env) is None:
            for fd in descriptors:
                os.close(fd)
            return None
    except BaseException:
        for fd in descriptors:
            os.close(fd)
        raise
    return Hold(
        count=found.count,
        requested=found.count,
        pool_size=found.count,
        waited=time.monotonic() - started,
        queue_position=0,
        descriptors=tuple(descriptors),
        session_environment={SESSION_ENV: token},
    )


def _share_slots(found: _Marked, descriptors: list[int]) -> bool:
    """Hold every slot ``found`` claims shared; ``False`` when a run holds one alone, so the hold has ended.

    Each descriptor joins ``descriptors`` as soon as it is open, so the caller's cleanup closes it whatever fails
    next: an open failure on a later slot never leaves an earlier one held.
    """
    pool = found.record.parent.parent
    for index in found.slots:
        fd = _share(_slot_path(pool, index))
        if fd is None:
            return False
        descriptors.append(fd)
    return True


def join_as_worker(environ: Mapping[str, str] | None = None) -> Hold | None:
    """Hold the slots of the run that started this xdist worker until the worker ends, or ``None``.

    xdist starts its workers with every inherited descriptor closed, so a worker holds nothing of its controller's
    hold. A worker that joins keeps the slots taken while it runs tests, even when its controller ends or is killed
    first, and no other run takes them or starts the review's next turn until the last worker exits. A worker
    queues for nothing and takes no turn: it joins the hold :data:`HOLDER_ENV` names, checked as
    :func:`_live_holder` checks it, and for a ``review`` hold the turn its controller holds, proved through
    :data:`SESSION_ENV` as :func:`join_inherited` proves a nested run.

    ``None`` only for a worker no live hold names (no valid marker, or a ``review`` marker without a turn token),
    which runs as any ungoverned run does. A worker a live hold names must keep that hold's slots before it runs a
    test: when it cannot, it raises :class:`SlotError` (``hold_ended`` when the hold or its turn ended while it
    joined, ``pool_unavailable`` when a file of the hold cannot be opened, ``session_unverified``) and nothing stays
    held, so its run is refused rather than run on slots a killed controller would free beneath it.
    """
    env = os.environ if environ is None else environ
    found = _live_holder(env)
    if found is None:
        return None
    if found.kind == "review":
        if not env.get(SESSION_ENV):
            return None  # its controller took no turn of this review, so the hold does not cover this worker
        # A worker presents its controller's turn token: it joins that turn or is refused, and never waits for one.
        hold = join_inherited(env, wait_s=0.0)
        if hold is None:
            raise SlotError("hold_ended", "the review turn this xdist worker's run holds ended before it joined")
        return hold
    descriptors: list[int] = []
    try:
        if not _share_slots(found, descriptors) or _live_holder(env) is None:
            raise SlotError("hold_ended", "the hold this xdist worker's run holds ended before it joined")
    except BaseException:
        for fd in descriptors:
            os.close(fd)
        raise
    return Hold(
        count=found.count,
        requested=found.count,
        pool_size=found.count,
        waited=0.0,
        queue_position=0,
        descriptors=tuple(descriptors),
    )


def _share(path: Path) -> int | None:
    """Hold ``path``, a regular file of this user, shared; the descriptor, or ``None`` while a run holds it alone."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise SlotError("pool_unavailable", f"a file of the hold cannot be opened ({type(error).__name__})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise SlotError("pool_unavailable", "a file of the hold is not a regular file of this user")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _wait_for_turn(turn: Path, deadline: float, limit: float, report: Callable[[str], None]) -> int:
    """Wait until no run of the previous turn holds ``turn``, then hold it shared for this turn; the descriptor."""
    try:
        fd = os.open(turn, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise SlotError("pool_unavailable", f"the hold's turn file cannot be opened ({type(error).__name__})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise SlotError("pool_unavailable", "the hold's turn file is not a regular file of this user")
        reported_at: float | None = None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                # Only the session holder takes it alone, and this run holds the session, so nothing joins in between.
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return fd
            now = time.monotonic()
            if reported_at is None or now - reported_at >= REPORT_EVERY_S:
                report("TEST SLOTS: waiting for the previous test run of this review to end")
                reported_at = now
            if now >= deadline:
                raise SlotError(
                    "wait_timeout",
                    f"waited for the previous test run of this review to end (limit {limit:g}s, {WAIT_ENV})",
                )
            time.sleep(min(POLL_S, max(0.0, deadline - now)))
    except BaseException:
        os.close(fd)
        raise


def _proc_stat(pid: int) -> tuple[int, int] | None:
    """``(parent pid, start time in clock ticks)`` of ``pid``, or ``None`` when it is gone or unreadable."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            text = handle.read().decode("ascii", "replace")
        fields = text[text.rindex(")") + 2 :].split()
        return int(fields[1]), int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def _start_ticks(pid: int) -> int:
    found = _proc_stat(pid)
    if found is None:
        raise SlotError("pool_unavailable", "this run's own start time cannot be read from /proc")
    return found[1]


def _is_self_or_ancestor(pid: int, start: int) -> bool:
    """Whether ``pid``, started at ``start``, is this process or one of its ancestors in this pid namespace."""
    current = os.getpid()
    for _ in range(ANCESTRY_LIMIT):
        if current <= 0:
            return False
        found = _proc_stat(current)
        if found is None:
            return False
        if current == pid:
            return found[1] == start
        current = found[0]
    return False


def _holds_lock_alone(pid: int, fd: int, path: Path) -> bool:
    """Whether descriptor ``fd`` of ``pid`` holds the exclusive ``flock`` on ``path``.

    ``/proc/<pid>/fdinfo/<fd>`` lists only the locks of that open file, so another descriptor of the same file,
    even in the same process, never passes.
    """
    return _holds_lock_alone_status(pid, fd, path) == "ok"


def _verify_turn_token(token: str, session: Path) -> None:
    """Refuse, ``session_unverified``, unless ``token`` names this run or an ancestor that holds the turn."""
    match = _TOKEN_RE.fullmatch(token)
    if match is None:
        raise SlotError(
            "session_unverified",
            f"{SESSION_ENV} is not a turn token; a run outside the turn must wait for it, so unset {SESSION_ENV}",
        )
    pid, start, fd = map(int, match.groups())
    if not _is_self_or_ancestor(pid, start):
        raise SlotError("session_unverified", f"{SESSION_ENV} names no test run this run descends from")
    if not _holds_lock_alone(pid, fd, session):
        raise SlotError("session_unverified", f"the test run {SESSION_ENV} names does not hold this review's turn")


def _join_session(session: Path, limit: float, report: Callable[[str], None]) -> tuple[int, float]:
    """Lock a review hold's session file, waiting while another of its runs holds it; ``(descriptor, waited)``."""
    try:
        fd = os.open(session, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise SlotError(
            "pool_unavailable", f"the hold's session lock cannot be opened ({type(error).__name__})"
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise SlotError("pool_unavailable", "the hold's session lock is not a regular file of this user")
        started = time.monotonic()
        reported_at: float | None = None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd, time.monotonic() - started
            except BlockingIOError:
                pass
            waited = time.monotonic() - started
            if reported_at is None or time.monotonic() - reported_at >= REPORT_EVERY_S:
                report(
                    f"TEST SLOTS: waiting for another test run of this review to finish; "
                    f"waited {waited:.1f}s (limit {limit:g}s)"
                )
                reported_at = time.monotonic()
            if waited >= limit:
                raise SlotError(
                    "wait_timeout",
                    f"waited {waited:.1f}s for another test run of this review (limit {limit:g}s, {WAIT_ENV})",
                )
            time.sleep(min(POLL_S, max(0.0, limit - waited)))
    except BaseException:
        os.close(fd)
        raise


# ---- visibility -----------------------------------------------------------------------------------------------


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        with contextlib.suppress(OverflowError):
            return float(value) if math.isfinite(value) else None
    return None


def _age(timestamp: object, now: float) -> float:
    """Seconds since a wall-clock timestamp in a record; 0.0 when the record lacks one."""
    value = _number(timestamp)
    return round(max(0.0, now - value), 1) if value is not None else 0.0


def _kind(value: object) -> str:
    return value if isinstance(value, str) and value in KINDS else "unknown"


def _slot_locked(pool: Path, index: int) -> bool:
    """Whether some process holds slot ``index``'s file in any mode; probing a free one locks it for a moment."""
    try:
        fd = os.open(_slot_path(pool, index), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def status(environ: Mapping[str, str] | None = None) -> dict[str, object]:
    """Read-only pool view: holders by task, the queue in order, and wait times. Never names a path.

    ``slots_draining`` counts slots no live holder claims that are still taken: runs of a review turn keep them
    after the worker that issued the hold has ended, until the last of those runs ends (#11230).
    """
    env = os.environ if environ is None else environ
    report: dict[str, object] = {
        "schema": STATUS_SCHEMA,
        "enabled": None,
        "pool_size": None,
        "wait_timeout_s": None,
        "location": "override" if env.get(DIR_ENV, "").strip() else "default",
        "pool_exists": False,
        "slots_in_use": 0,
        "slots_draining": 0,
        "slots_free": None,
        "queue_depth": 0,
        "release_queue_depth": 0,
        "longest_wait_s": 0.0,
        "holders": [],
        "queue": [],
        "error": None,
    }
    try:
        report["enabled"] = enabled(env)
        size = pool_size(env)
        priority(env)
        report.update(pool_size=size, slots_free=size, wait_timeout_s=wait_timeout(env))
        selected = pool_dir(env)
        path = _bound_pool(selected) or _verified_directory(selected, create=False)  # verifies, creates nothing
        if path is None:
            return report
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return report
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SlotError("pool_unavailable", "the pool directory is not private to this user")
        report["pool_exists"] = True
        now = time.time()
        holder_stats: dict[Path, os.stat_result] = {}
        holder_entries = _scan_entries(path / "holders", reap=False, stat_out=holder_stats)
        records = [record for _, record in holder_entries]
        claimed = {index for record in records if isinstance(record.get("slots"), list)
                   for value in record["slots"] if (index := _whole(value)) is not None}
        draining = sum(1 for index in range(size) if index not in claimed and _slot_locked(path, index))
        normal_entries = _scan_entries(path / "queue", reap=False)
        release_stats: dict[Path, os.stat_result] = {}
        release_entries = _scan_entries(path / RELEASE_QUEUE_DIR, reap=False, stat_out=release_stats)
        if len(normal_entries) + len(release_entries) > MAX_TICKETS:
            raise SlotError("pool_unavailable", f"more than {MAX_TICKETS} live tickets; no further run may queue")
        broker_queue: frozenset[str] | None = None
        broker_holders: frozenset[str] | None = None
        if _in_private_pid_namespace() and (
            any(record.get("priority") == PRIORITY_RELEASE for record in records) or bool(release_entries)
        ):
            broker_state = _broker_verified_release_state(env)
            broker_queue, broker_holders = (
                broker_state if broker_state is not None else (frozenset(), frozenset())
            )
        holders = [
            {
                "task_id": _task_label(record.get("task_id")),
                "kind": _kind(record.get("kind")),
                "priority": _effective_holder_priority(
                    path,
                    ticket_path,
                    record,
                    stat_info=holder_stats.get(ticket_path),
                    broker_verified_holders=broker_holders,
                ),
                "pid": _whole(record.get("pid")),
                "requested": _whole(record.get("requested")),
                "slots": _whole(record.get("held")),
                "held_s": _age(record.get("acquired_at"), now),
                "waited_s": round(max(0.0, _number(record.get("waited_s")) or 0.0), 1),
            }
            for ticket_path, record in holder_entries
        ]
        ordered = [(ticket_path, record, PRIORITY_NORMAL) for ticket_path, record in normal_entries]
        ordered.extend(
            (
                ticket_path,
                record,
                _verify_release_queue_ticket(
                    ticket_path,
                    record,
                    stat_info=release_stats.get(ticket_path),
                    broker_verified=broker_queue,
                ),
            )
            for ticket_path, record in release_entries
        )
        ordered.sort(key=lambda item: (_PRIORITY_RANK[item[2]], item[0].name))
        queue = [
            {
                "position": position,
                "task_id": _task_label(record.get("task_id")),
                "kind": _kind(record.get("kind")),
                "priority": prio,
                "pid": _whole(record.get("pid")),
                "requested": _whole(record.get("requested")),
                "waiting_s": _age(record.get("queued_at"), now),
            }
            for position, (_, record, prio) in enumerate(ordered, start=1)
        ]
        in_use = sum(holder["slots"] or 0 for holder in holders)
        report.update(
            holders=holders,
            queue=queue,
            slots_in_use=in_use,
            slots_draining=draining,
            slots_free=max(0, size - in_use - draining),
            queue_depth=len(queue),
            release_queue_depth=sum(1 for entry in queue if entry["priority"] == PRIORITY_RELEASE),
            longest_wait_s=max((entry["waiting_s"] for entry in queue), default=0.0),
        )
    except SlotError as error:
        report["error"] = {"reason": error.reason, "detail": error.detail}
    except OSError as error:
        report["error"] = {
            "reason": "pool_unavailable",
            "detail": f"the pool could not be read ({type(error).__name__})",
        }
    return report


# ---- the launcher ---------------------------------------------------------------------------------------------


def _process_value(command: list[str], index: int) -> tuple[int, int, str] | None:
    """``(token index, value index, value)`` when ``command[index]`` sets the xdist worker count."""
    token = command[index]
    if token in _PROCESS_FLAGS:
        return (index, index + 1, command[index + 1]) if index + 1 < len(command) else None
    if token.startswith("--numprocesses="):
        return index, index, token.partition("=")[2]
    if token.startswith("-n") and not token.startswith("--"):
        value = token[2:]
        if value.isdigit() or value in _AUTO_VALUES:
            return index, index, value
    return None


def requested_processes(command: list[str], size: int, auto_cap: int | None = None) -> int:
    """The worker count a wrapped command asks for: its last ``-n``, otherwise 1.

    ``-n auto`` asks for the pool, or for ``auto_cap`` (:func:`auto_worker_cap`) when that is lower.
    """
    requested = 1
    for index in range(len(command)):
        found = _process_value(command, index)
        if found is None:
            continue
        value = found[2]
        if value in _AUTO_VALUES:
            requested = size if auto_cap is None else max(1, min(size, auto_cap))
        elif value.isdigit():
            requested = max(1, int(value))
    return requested


def limit_processes(command: list[str], count: int, auto_cap: int | None = None) -> list[str]:
    """Rewrite every visible ``-n`` above ``count`` to ``count``, and ``-n auto`` to ``count`` or a lower ``auto_cap``."""
    auto = count if auto_cap is None else min(count, auto_cap)
    limited = list(command)
    for index in range(len(command)):
        found = _process_value(command, index)
        if found is None:
            continue
        token_index, value_index, value = found
        if value in _AUTO_VALUES:
            limit = auto
        elif value.isdigit() and int(value) > count:
            limit = count
        else:
            continue
        if value_index == token_index:
            prefix = limited[token_index][: len(limited[token_index]) - len(value)]
            limited[token_index] = f"{prefix}{limit}"
        else:
            limited[value_index] = str(limit)
    return limited


def _exec(command: list[str], env: dict[str, str], *, on_error: str | None = None) -> int:
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execvpe(command[0], command, env)
    except OSError as error:
        if on_error is not None:
            return _refuse(SlotError(on_error, f"cannot execute the isolated runner ({type(error).__name__})"))
        print(f"TEST SLOTS: cannot run {command[0]}: {error.strerror}", file=sys.stderr)
        return 127
    return 0  # pragma: no cover - execvpe does not return


def _refuse(error: SlotError) -> int:
    print(f"TEST SLOTS: the command did not run ({error})", file=sys.stderr)
    print(json.dumps({"test_slots": {"outcome": "refused", "reason": error.reason}}), file=sys.stderr)
    return EXIT_REFUSED


def _is_dev_null(info: os.stat_result) -> bool:
    if not stat.S_ISCHR(info.st_mode):
        return False
    try:
        null = os.stat("/dev/null")
    except OSError:
        return False
    return stat.S_ISCHR(null.st_mode) and info.st_rdev == null.st_rdev


def _host_binding_present(path: Path | None = None) -> bool:
    """Whether the default host binding exists (or cannot be confirmed absent) in this mount namespace.

    Inside an existing user-namespace sandbox (such as ``write_boundary``), a ``/dev/null`` bind mask on
    the binding path already prevents reading the host binding, so no nested namespace is needed.
    """
    target = DEFAULT_HOST_CONTEXT_PATH if path is None else path
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return not (user_namespaced() and _is_dev_null(info))


def _binding_mount_dir(path: Path) -> Path:
    binding_dir = path.parent
    try:
        info = os.lstat(binding_dir)
    except OSError as error:
        raise SlotError(
            "namespace_unavailable",
            f"the host binding directory cannot be inspected ({type(error).__name__})",
        ) from None
    if not stat.S_ISDIR(info.st_mode):
        raise SlotError("namespace_unavailable", "the host binding directory is not a real directory")
    return binding_dir


def _find_bwrap() -> Path:
    for directory in _BWRAP_SEARCH_DIRS:
        candidate = Path(directory) / "bwrap"
        try:
            linfo = candidate.lstat()
            if linfo.st_uid not in (0, os.geteuid()):
                continue
            info = candidate.stat()
        except OSError:
            continue
        if (
            stat.S_ISREG(info.st_mode)
            and os.access(candidate, os.X_OK)
            and info.st_uid in (0, os.geteuid())
            and not (info.st_mode & 0o022)
        ):
            return candidate
    raise SlotError(
        "namespace_unavailable",
        "bubblewrap (bwrap) is required to hide the host binding from test children",
    )


def _namespace_prefix(binding_path: Path, *, pool_mounts: tuple[str, ...] = ()) -> list[str]:
    """Build the ``bwrap`` prefix that hides ``binding_path.parent`` as an empty read-only tmpfs."""
    binding_dir = _binding_mount_dir(binding_path)
    bwrap = _find_bwrap()
    return [
        str(bwrap),
        "--die-with-parent",
        "--dev-bind",
        "/",
        "/",
        "--tmpfs",
        str(binding_dir),
        "--remount-ro",
        str(binding_dir),
        *pool_mounts,
    ]


def _readable(descriptor: int, timeout: float) -> bool:
    """Whether ``descriptor`` turns readable (data or end of file) within ``timeout`` seconds; <= 0 polls once.

    poll(2) takes any descriptor number, where select(2) refuses one at or above FD_SETSIZE (1024), which a
    process holding many descriptors reaches (#2303); unlike epoll it opens no descriptor of its own to wait.
    """
    with selectors.PollSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _holder_pid(stream: int) -> int:
    """The pid the holder prints, within the probe timeout.

    ``bwrap`` execs the holder only after it has built every mount, so the printed line also proves the namespace is
    complete (``bwrap --info-fd`` reports its child before the mounts exist).
    """
    deadline = time.monotonic() + _NAMESPACE_PROBE_TIMEOUT_S
    data = b""
    try:
        while not data.endswith(b"\n") and len(data) <= 16:
            if not _readable(stream, deadline - time.monotonic()):
                break
            chunk = os.read(stream, 32)
            if not chunk:
                break
            data += chunk
    except OSError:
        data = b""
    if re.fullmatch(rb"[1-9][0-9]{0,9}\n", data) is None:
        raise SlotError("namespace_unavailable", "cannot create a mount namespace that hides the host binding")
    return int(data)


def _enter_namespaces(pid: int) -> None:
    descriptors: list[int] = []
    try:
        descriptors = [os.open(f"/proc/{pid}/ns/{kind}", os.O_RDONLY) for kind in ("user", "mnt")]
        joined, own = os.fstat(descriptors[0]), os.stat("/proc/self/ns/user")
        if (joined.st_dev, joined.st_ino) != (own.st_dev, own.st_ino):  # a privileged bwrap keeps the user namespace
            os.setns(descriptors[0], os.CLONE_NEWUSER)
        os.setns(descriptors[1], os.CLONE_NEWNS)
    except OSError as error:
        raise SlotError(
            "namespace_unavailable", f"cannot join the mount namespace that hides the host binding ({type(error).__name__})"
        ) from None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def _drop_capability_bounding_set() -> None:
    try:
        last = int(Path("/proc/sys/kernel/cap_last_cap").read_text(encoding="ascii"))
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = [ctypes.c_int, *([ctypes.c_ulong] * 4)]
        prctl.restype = ctypes.c_int
        failed = [cap for cap in range(last + 1) if prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0) != 0]
    except (AttributeError, OSError, ValueError) as error:
        raise SlotError("namespace_unavailable", f"cannot drop capabilities ({type(error).__name__})") from None
    if failed:
        raise SlotError("namespace_unavailable", "cannot drop capabilities")


def _join_isolated_namespace(binding_path: Path, *, pool_mounts: tuple[str, ...] = (),
                             pass_fds: tuple[int, ...] = ()) -> None:
    """Join, from outside, a ``bwrap`` mount namespace that hides ``binding_path.parent``, then drop capabilities.

    A command started inside ``bwrap`` stays under any confinement a host security policy attaches to ``bwrap``'s
    children; an AppArmor policy that restricts unprivileged user namespaces denies them every capability, so a test
    command could never start a sandbox of its own. Joining the holder's user and mount namespaces with ``setns``
    keeps this process's own confinement instead. With an empty bounding set and the unchanged non-root user, the
    command execs with no capabilities, so it cannot unmount the mask, and a namespace it creates inherits the mask
    as a locked mount. The runner itself becomes the command, so no runner can die and orphan it.
    """
    prefix = _namespace_prefix(binding_path, pool_mounts=pool_mounts)
    try:
        cwd = os.getcwd()
        holder = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [*prefix, "--", sys.executable, "-I", "-c", _HOLDER_WAIT],
            cwd="/",
            pass_fds=pass_fds,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SlotError(
            "namespace_unavailable",
            f"cannot create a mount namespace to hide the host binding ({type(error).__name__})",
        ) from None
    assert holder.stdin is not None and holder.stdout is not None
    status: int | None = None
    try:
        _enter_namespaces(_holder_pid(holder.stdout.fileno()))
    finally:
        for stream in (holder.stdin, holder.stdout):
            with contextlib.suppress(OSError):
                stream.close()
        try:
            status = holder.wait(timeout=_NAMESPACE_PROBE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            holder.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                holder.wait(timeout=_NAMESPACE_PROBE_TIMEOUT_S)
    if status != 0:  # a holder that failed, or had to be killed, proves no namespace
        raise SlotError("namespace_unavailable", "the namespace holder did not exit cleanly")
    try:
        os.lstat(binding_path)
    except FileNotFoundError:
        pass
    except OSError:
        raise SlotError("namespace_unavailable", "cannot create a mount namespace that hides the host binding") from None
    else:
        raise SlotError("namespace_unavailable", "cannot create a mount namespace that hides the host binding")
    try:
        os.chdir(cwd)  # setns moves the working directory to the namespace root
    except OSError as error:
        raise SlotError(
            "namespace_unavailable", f"the working directory is not reachable in the namespace ({type(error).__name__})"
        ) from None
    _drop_capability_bounding_set()


def _ensure_default_pool_mountpoint() -> Path:
    target = _default_pool()
    try:
        existing = _verified_directory(target, create=False)
        if existing is None:
            existing = _verified_directory(target, create=True)
        assert existing is not None
        info = os.lstat(existing)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SlotError("pool_unavailable", "the default pool mount point is not private to this user")
    except OSError as error:
        raise SlotError(
            "pool_unavailable",
            f"the default pool mount point cannot be prepared ({type(error).__name__})",
        ) from None
    return target


def _apply_thread_caps(env: dict[str, str]) -> dict[str, str]:
    if __package__:
        from .test_thread_caps import apply
    else:
        _root = str(Path(__file__).resolve().parents[2])
        if _root not in sys.path:
            sys.path.insert(0, _root)
        from lu_machinery.common.test_thread_caps import apply
    return apply(env)


def _exec_held(command: list[str], env: dict[str, str], hold: Hold, auto_cap: int | None) -> int:
    env.pop(PRIORITY_ENV, None)
    env.update(hold.environment())
    env = _apply_thread_caps(env)
    mem_cap = cgroup_slot_cap(env)
    effective = hold.count if mem_cap is None else min(hold.count, mem_cap)
    env[XDIST_AUTO_ENV] = str(effective if auto_cap is None else min(effective, auto_cap))
    hold.inheritable()
    return _exec(limit_processes(command, effective, auto_cap), env)


def _enter_isolated_namespace(env: dict[str, str], *, is_enabled: bool) -> dict[str, str]:
    """Join a namespace that hides the host binding and return the command's environment.

    Joining the mount namespace before slot acquisition keeps the runner, pytest, xdist workers and nested
    ``test_slots`` invocations in one user namespace while binding the host-verified pool at the default path.
    """
    binding_path = DEFAULT_HOST_CONTEXT_PATH
    if not is_enabled:
        _join_isolated_namespace(binding_path)
        return env
    pool_size(env)
    wait_timeout(env)
    found = _live_holder(env)
    if found is not None and found.kind != "review":
        raise SlotError(
            "namespace_unavailable",
            "cannot hide the host binding inside a non-review slot hold from the outer namespace; "
            "start the outer run through test_slots run so it enters the namespace before acquiring slots",
        )
    child_env = dict(env)
    pool_mounts: tuple[str, ...] = ()
    if found is not None:
        pool = found.record.parent.parent
        if not user_namespaced():
            target = _ensure_default_pool_mountpoint()
            pool_mounts = ("--ro-bind", os.path.realpath(pool), str(target))
            child_env.pop(DIR_ENV, None)
            child_env.pop(SCRATCH_ROOT_ENV, None)
            child_env[HOLDER_ENV] = f"{found.count}:{found.nonce}:{target / 'holders' / found.record.name}"
    else:
        pool = _open_pool(env)
        if not user_namespaced():
            target = _default_pool() if pool == _default_pool() else _ensure_default_pool_mountpoint()
            if pool != target and (pool in target.parents or target in pool.parents):
                raise SlotError("pool_unavailable", "overlapping test pool mounts")
            pool_mounts = (
                "--bind", os.path.realpath(pool), str(target),
                "--ro-bind", os.path.realpath(pool / RELEASE_QUEUE_DIR), str(target / RELEASE_QUEUE_DIR),
            )
            if _memory["managed"](pool, env):
                entries, _ = prepare_launcher_pool(env, mask_unverified=True)
                pool_mounts = (
                    "--ro-bind", os.path.realpath(pool), str(target),
                    *(
                        item for path in entries if path.name not in READONLY_POOL_ENTRIES
                        for item in ("--bind", str(path), str(target / path.name))
                    ),
                    "--ro-bind", os.path.realpath(pool / RELEASE_QUEUE_DIR), str(target / RELEASE_QUEUE_DIR),
                )
                if pool != target:
                    # The inherited root would otherwise leave a writable alias.
                    pool_mounts += ("--tmpfs", str(pool), "--remount-ro", str(pool))
                if pool / MEMORY_FILE not in entries:
                    # A different checkout can use the two resident slots. Cover
                    # the host debit with an empty read-only file in this view.
                    with open(os.devnull, "rb") as empty:
                        pool_mounts += ("--perms", "0600", "--ro-bind-data", str(empty.fileno()), str(target / MEMORY_FILE))
                        _join_isolated_namespace(binding_path, pool_mounts=pool_mounts, pass_fds=(empty.fileno(),))
                    child_env.pop(DIR_ENV, None)
                    return child_env
            elif pool != target:
                pool_mounts += ("--tmpfs", str(pool), "--remount-ro", str(pool))
            child_env.pop(DIR_ENV, None)
    _join_isolated_namespace(binding_path, pool_mounts=pool_mounts)
    return child_env


def _run(arguments: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    command = arguments.command[1:] if arguments.command[:1] == ["--"] else list(arguments.command)
    if not command:
        parser.error("run needs a command after --")
    env = dict(os.environ)
    auto_cap = auto_worker_cap(env)
    release_dir_fd: int | None = None
    try:
        is_enabled = enabled(env)
        requested_priority = _resolve_priority(arguments.priority, env=env, kind="launcher")
        if _host_binding_present():
            if is_enabled and not user_namespaced() and _live_holder(env) is None:
                host_pool = _open_pool(env)
                _reap_release_dir_if_unlocked(host_pool)
                if requested_priority == PRIORITY_RELEASE:
                    try:
                        release_dir_fd = _open_private_dir_fd(host_pool / RELEASE_QUEUE_DIR)
                    except OSError as error:
                        raise SlotError(
                            "pool_unavailable",
                            f"the release queue directory cannot be opened ({type(error).__name__})",
                        ) from None
                    if release_dir_fd is None:
                        raise SlotError("pool_unavailable", "the release queue directory is missing")
            env = _enter_isolated_namespace(env, is_enabled=is_enabled)
        if not is_enabled:
            env.pop(PRIORITY_ENV, None)
            return _exec(command, env)
        size = pool_size(env)
        hold = join_inherited(env)
        if hold is None:
            requested = arguments.slots if arguments.slots is not None else requested_processes(command, size, auto_cap)
            hold = _acquire(
                requested,
                kind="launcher",
                environ=env,
                requested_priority=requested_priority,
                allow_namespaced_release=(requested_priority == PRIORITY_RELEASE),
                release_dir_fd=release_dir_fd,
            )
    except SlotError as error:
        return _refuse(error)
    finally:
        if release_dir_fd is not None:
            os.close(release_dir_fd)
    return _exec_held(command, env, hold, auto_cap)


def _print_status(report: dict[str, object]) -> int:
    error = report["error"]
    if error:
        print(f"test slots: unavailable ({error['reason']}: {error['detail']})")  # type: ignore[index]
        return 1
    state = "enabled" if report["enabled"] else "disabled"
    release_queued = report.get("release_queue_depth") or 0
    release_note = f", {release_queued} release" if release_queued else ""
    print(
        f"test slots: {state}; {report['slots_in_use']} of {report['pool_size']} slots in use; "
        f"queue {report['queue_depth']} (longest wait {report['longest_wait_s']}s{release_note}); "
        f"wait limit {report['wait_timeout_s']:g}s"
    )
    for holder in report["holders"]:  # type: ignore[attr-defined]
        prio = f" [{holder['priority']}]" if holder.get("priority") == PRIORITY_RELEASE else ""
        print(
            f"  holder {holder['task_id']} {holder['kind']}{prio}: {holder['slots']} slot(s), held {holder['held_s']}s, "
            f"waited {holder['waited_s']}s, pid {holder['pid']}"
        )
    for entry in report["queue"]:  # type: ignore[attr-defined]
        prio = entry.get("priority", PRIORITY_NORMAL)
        print(
            f"  queued {entry['position']}. {entry['task_id']} {entry['kind']} [{prio}]: "
            f"requests {entry['requested']}, waiting {entry['waiting_s']}s, pid {entry['pid']}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    # Named as it was started: by its import name under ``-m``, else by its file.
    entry = f"-m {__spec__.name}" if __spec__ is not None else os.fspath(__file__)
    parser = argparse.ArgumentParser(
        prog=f"python {entry}",
        description=(
            "Run a test command inside host-wide test slots, or show who holds and waits for them (#10662).\n"
            "Use it to wrap test commands that start several processes. Dispatch-worker pytest runs and the "
            "pre-push gate already take slots, so they need no wrapper."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python {entry} run -- .venv/bin/python -m pytest -n 4 -q tests/x.py\n"
            f"  .venv/bin/python {entry} run --slots 2 -- bash scripts/some_suite.sh\n"
            f"  .venv/bin/python {entry} status --json\n\n"
            "Environment: LU_TEST_SLOTS (on|off; default on, off under CI=true), LU_TEST_SLOTS_COUNT (pool size;\n"
            "default half the CPUs rounded down, at least 2), LU_TEST_SLOTS_WAIT_S (default 3600), LU_TEST_SLOTS_DIR,\n"
            "LU_TEST_SLOTS_PRIORITY (normal|release; default normal; release refused for workers and sandboxes).\n"
            "LU_TEST_THREAD_CAP (off preserves native thread settings; otherwise applies native thread caps).\n\n"
            "Outputs: lock and ticket files in the private pool directory; progress lines on stderr while waiting.\n"
            "Exit codes: run: the command's own exit code; 75 refused (wait timeout, unusable pool, invalid\n"
            "configuration, unauthorized priority, unavailable namespace) and the command did not run; 127 command not found. status: 0, or 1 when the pool\n"
            "cannot be read.\n"
            "Related: docs/runbooks/test-slots.md; GET /api/ops/v1/test-slots; issue #10662."
        ),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser(
        "run",
        help="hold slots, then exec the command so it holds them until it exits",
        description="Wait for slots in priority-tiered FIFO order, cap the command's xdist workers at the slots held, then exec it.",
    )
    run.add_argument(
        "--slots",
        type=int,
        default=None,
        metavar="N",
        help="slots to request; default: the command's -n/--numprocesses value, the pool size for -n auto "
        "(or a lower PYTEST_XDIST_AUTO_NUM_WORKERS already set), otherwise 1 (capped at the pool size)",
    )
    run.add_argument(
        "--priority",
        choices=sorted(PRIORITIES),
        default=None,
        help="queue priority tier: 'normal' (default) or 'release' (trusted host release cuts only; "
        "waits ahead of normal runs without preempting active holders; refused for dispatched workers and sandboxes)",
    )
    run.add_argument("command", nargs=argparse.REMAINDER, help="the command to run, after --")
    view = commands.add_parser("status", help="read-only view of holders, the queue and wait times")
    view.add_argument("--json", action="store_true", help="print the status object as JSON (default: a summary)")
    arguments = parser.parse_args(argv)
    if arguments.action == "run":
        return _run(arguments, parser)
    report = status()
    if arguments.json:
        print(json.dumps(report, sort_keys=True))
        return 1 if report["error"] else 0
    return _print_status(report)


if __name__ == "__main__":
    sys.exit(main())
