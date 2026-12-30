"""A dispatched write worker's task scratch: its ``TMPDIR``, created before launch and removed at settlement.

The scratch is ``environment.task_scratch_path(task_id)``, exported as ``LU_TASK_SCRATCH`` and, for a
workspace-write worker, as ``TMPDIR`` (``environment.child_env``). :func:`create` makes it before the provider
starts and returns the identity the task record keeps as ``task_scratch``. :func:`settle` removes exactly that
directory, whatever the task's terminal status, once the caller has proven the provider's whole process tree gone,
and records ``task_scratch_disposition``, ``task_scratch_disposition_reason`` and ``task_scratch_bytes``.
:func:`pending` tells the scheduled sweep which finished tasks to retry.

A tree that holds a FIFO or a socket some process may have bound (including one in a ``tmux-*`` or ``ssh-*``
directory), or any part of which a live process holds, is kept whole and retried. A socket file its process left
behind keeps nothing. Collected files (audio, PDFs, e-books) whose content is not proven in a local Git clone stay
at their path inside the folder while everything else goes, and the folder is retried until those files are moved
or committed. A removal that fails partway records ``failed``, and the next pass judges what remains.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth, task_scratch
from lu_machinery.dispatcher import environment, store

# Outcomes the scheduled sweep retries: a provider not yet proven gone, a holder or rendezvous entry that may go
# away, a transient error. Every other outcome (removed, absent, refused, kept) is final.
RETRY = frozenset({"retained", "in_use", "failed"})
_DIR_FLAGS = task_scratch._DIR_OPEN_FLAGS | os.O_CLOEXEC


def create(task_id: str) -> dict:
    """Create the task's scratch, private and exclusively; return the identity :func:`settle` removes.

    An entry already at the name is never adopted (``FileExistsError``), since a task id can name anything in the
    base. Linux cannot create and open a directory in one step, so the directory held afterwards is accepted only
    when it is empty, private to this user (mode 0700) and on the base's own mount: such a directory is the
    run's fresh one or indistinguishable from it, and everything it later holds arrived as the task's temp
    output. Anything else raises ``ValueError`` and the launch fails closed, and so does a path longer than
    ``environment.TASK_SCRATCH_PATH_MAX``: a Unix socket below ``TMPDIR`` (Python's multiprocessing makes one)
    must fit the kernel's 107-byte socket path.
    """
    path = environment.task_scratch_path(task_id)
    if (size := len(os.fsencode(str(path)))) > environment.TASK_SCRATCH_PATH_MAX:
        raise ValueError(f"{path} is {size} bytes, over the {environment.TASK_SCRATCH_PATH_MAX}-byte budget that "
                         "leaves room for Unix sockets below TMPDIR")
    base_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        os.mkdir(path.name, 0o700, dir_fd=base_fd)
        fd = os.open(path.name, _DIR_FLAGS, dir_fd=base_fd)
        try:
            held, base = os.fstat(fd), os.fstat(base_fd)
            with os.scandir(fd) as entries:
                empty = next(entries, None) is None
            mount, base_mount = task_scratch.fd_mount_id(fd), task_scratch.fd_mount_id(base_fd)
        finally:
            os.close(fd)
    finally:
        os.close(base_fd)
    if not (empty and mount is not None and mount == base_mount and held.st_dev == base.st_dev
            and held.st_uid == os.geteuid() and stat.S_IMODE(held.st_mode) == 0o700):
        raise ValueError(f"{path} is not a fresh private directory of uid {os.geteuid()} on its base's mount")
    return {"path": str(path), "dev": held.st_dev, "ino": held.st_ino}


# What settlement records about a scratch. A new scratch starts with none of them.
_OUTCOME_FIELDS = ("task_scratch_disposition", "task_scratch_disposition_reason", "task_scratch_bytes")


def start(record: dict, task_id: str) -> None:
    """Create the task's scratch (:func:`create`) and record it, dropping any earlier scratch outcome."""
    identity = create(task_id)
    for key in _OUTCOME_FIELDS:
        record.pop(key, None)
    record["task_scratch"] = identity


def settleable(record: dict) -> bool:
    """Whether settlement may (re)settle this scratch: never settled, or a retried outcome.

    A malformed disposition reads as final, so a damaged record is left as it is.
    """
    if "task_scratch_disposition" not in record:
        return True
    disposition = record["task_scratch_disposition"]
    return isinstance(disposition, str) and disposition in RETRY


def _placed_write(record: dict) -> bool:
    """Whether ``record`` is a workspace-write run placed on a peer server (its scratch lives there)."""
    placement = record.get("placement")
    return (
        record.get("mode") == "workspace-write"
        and isinstance(placement, dict)
        and isinstance(placement.get("server"), str)
        and placement["server"] not in ("", "main")
    )


def pending(record: dict) -> bool:
    """Whether a terminal task's recorded scratch still waits: never settled (a dead supervisor) or retried.

    Field types are checked before any membership test. Only a known terminal status counts; a malformed or
    unknown one reads as live.
    """
    status = record.get("status")
    return (
        isinstance(status, str)
        and status in store.TERMINAL
        and (isinstance(record.get("task_scratch"), dict) or _placed_write(record))
        and settleable(record)
    )


def settle(record: dict, provider_gone: Callable[[], bool], kept: str | None = None, *, final: bool = False,
           hold: Callable[[], str | None] | None = None, clones: Iterable[Path] | None = None) -> None:
    """Remove the recorded scratch once ``provider_gone()`` proves the provider's process tree gone.

    The scratch is the worker's temp area, never deliverable state, so a kept worktree does not keep it.
    ``provider_gone`` is asked only when there is a recorded scratch to remove, and anything but ``True`` keeps
    it. ``kept``, a reason the caller has for keeping it, keeps it too: as ``retained`` (retried), or as ``kept``
    (final) with ``final``. ``hold``, asked only after that proof, returns a reason that keeps it as ``retained``.
    Collected files whose content is not proven in a local Git clone stay at their path inside the scratch while
    everything regenerable goes (#3198). ``task_scratch_bytes`` is the allocated bytes measured before removal
    for ``removed``, ``in_use`` and ``failed``, or the remaining allocated bytes when ``retained`` after pruning
    regenerable files (None when the pass did not measure). A refusal or failure is recorded and never raised.
    """
    try:
        disposition, reason, found = _remove(record, provider_gone, kept, final, hold, clones=clones)
    except Exception as exc:  # recorded, never raised: settlement must still publish the record
        disposition, reason, found = "failed", f"{type(exc).__name__}: {exc}"[:300], None
    record.update(task_scratch_disposition=disposition, task_scratch_disposition_reason=reason,
                  task_scratch_bytes=found)


# (disposition, reason, allocated bytes this pass found, or None when it did not measure)
_Outcome = tuple[str, str, int | None]


def _remove(record: dict, provider_gone: Callable[[], bool], kept: str | None, final: bool,
            hold: Callable[[], str | None] | None, *, clones: Iterable[Path] | None = None) -> _Outcome:
    task_id, created = record.get("task_id"), record.get("task_scratch")
    if not isinstance(task_id, str):
        return "refused", "task id missing", None
    try:
        path = environment.task_scratch_path(task_id)
    except ValueError:
        return "refused", "task id fails validation", None
    if created is None:
        if os.path.lexists(path):
            return "refused", "the scratch directory was not created by this run", None
        return "absent", "no scratch created by this run", None
    if (not isinstance(created, dict) or created.get("path") != str(path)
            or type(created.get("dev")) is not int or type(created.get("ino")) is not int):
        return "refused", "the recorded scratch identity is malformed", None
    if kept:
        return ("kept" if final else "retained"), kept, None
    try:
        gone = provider_gone() is True
    except Exception:  # unknown liveness is not proof the provider is gone
        gone = False
    if not gone:
        return "retained", "the provider is not proven gone", None
    if hold is not None and (held := hold()):
        return "retained", held, None
    base_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        return _remove_held(base_fd, path.name, (created["dev"], created["ino"]), clones=clones)
    finally:
        os.close(base_fd)


def _census_outcome(exc: task_scratch.ContainmentError) -> str:
    """A census refusal is final, except unavailable mount information, which a later pass may read."""
    return "failed" if "mount information unavailable" in str(exc) else "refused"


def _prune_fd(
    dir_fd: int,
    *,
    prefix: tuple[str, ...],
    keep_files: frozenset[tuple[str, ...]],
    keep_dirs: frozenset[tuple[str, ...]],
    device: int,
    mount_id: int,
) -> None:
    """Remove every entry below ``dir_fd`` except ``keep_files`` and their ancestor ``keep_dirs``."""
    with os.scandir(dir_fd) as it:
        entries = [(entry.name, entry.stat(follow_symlinks=False)) for entry in it]
    for name, st in entries:
        rel = (*prefix, name)
        if rel in keep_files:
            continue
        if stat.S_ISDIR(st.st_mode):
            if st.st_dev != device:
                raise task_scratch.ContainmentError(f"refusing to cross a mount boundary at {name!r}")
            try:
                child_fd = task_scratch._open_dir_at(dir_fd, name)
            except PermissionError:
                task_scratch.grant_owner_rwx(dir_fd, name, st, device=device, mount_id=mount_id)
                child_fd = task_scratch._open_dir_at(dir_fd, name)
            try:
                child_st = task_scratch._verify_held_dir(
                    child_fd,
                    expected_dev=st.st_dev,
                    expected_ino=st.st_ino,
                    device=device,
                    mount_id=mount_id,
                    what=f"directory {name!r}",
                )
                if stat.S_IMODE(child_st.st_mode) & stat.S_IRWXU != stat.S_IRWXU:
                    os.fchmod(child_fd, stat.S_IMODE(child_st.st_mode) | stat.S_IRWXU)
                if rel in keep_dirs:
                    _prune_fd(
                        child_fd,
                        prefix=rel,
                        keep_files=keep_files,
                        keep_dirs=keep_dirs,
                        device=device,
                        mount_id=mount_id,
                    )
                else:
                    task_scratch._rmtree_fd(child_fd, device=device, mount_id=mount_id)
                    task_scratch._rmdir_held(dir_fd, name, held_fd=child_fd, held_st=child_st)
            finally:
                os.close(child_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)


def _prune_except(
    namespace_fd: int,
    name: str,
    *,
    namespace: Path,
    expected_dev: int,
    expected_ino: int,
    keep_files: frozenset[tuple[str, ...]],
) -> None:
    """Remove all entries below ``name`` except ``keep_files`` and their ancestors, with full containment checks."""
    if "/" in name or name in {"", ".", ".."}:
        raise task_scratch.ContainmentError(f"invalid invocation directory name {name!r}")
    mounts = task_scratch.mount_points()
    if mounts is None:
        raise task_scratch.ContainmentError("mount information unavailable (/proc/self/mountinfo); refusing to prune")
    below = task_scratch._mounts_below(namespace / name, mounts)
    if below:
        raise task_scratch.ContainmentError(f"mount point(s) below {name!r}: {len(below)}")
    ns_st = os.fstat(namespace_fd)
    ns_mount = task_scratch.fd_mount_id(namespace_fd)
    if ns_mount is None:
        raise task_scratch.ContainmentError("mount information unavailable for the namespace; refusing to prune")
    st = os.stat(name, dir_fd=namespace_fd, follow_symlinks=False)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise task_scratch.ContainmentError(f"{name!r} is not a plain directory")
    if (st.st_dev, st.st_ino) != (expected_dev, expected_ino):
        raise task_scratch.ContainmentError(f"{name!r} no longer matches its recorded device/inode")
    if st.st_uid != os.geteuid():
        raise task_scratch.ContainmentError(f"{name!r} is not owned by uid {os.geteuid()}")
    if st.st_dev != ns_st.st_dev:
        raise task_scratch.ContainmentError(f"{name!r} sits on a different device than the namespace")
    keep_dirs = frozenset(rel[:depth] for rel in keep_files for depth in range(1, len(rel)))
    inv_fd = task_scratch._open_dir_at(namespace_fd, name)
    try:
        inv_st = task_scratch._verify_held_dir(
            inv_fd,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
            device=ns_st.st_dev,
            mount_id=ns_mount,
            what=f"invocation directory {name!r}",
        )
        task_scratch._walk_stats(inv_fd, device=inv_st.st_dev, mount_id=ns_mount, opaque_locked=True)
        _prune_fd(
            inv_fd,
            prefix=(),
            keep_files=keep_files,
            keep_dirs=keep_dirs,
            device=inv_st.st_dev,
            mount_id=ns_mount,
        )
    finally:
        os.close(inv_fd)


def preview(path: Path, *, clones: Iterable[Path] | None = None) -> dict[str, Any]:
    """Read-only preview of what the settlement rule would remove and what would stay in ``path`` (#3198)."""
    from lu_machinery.hygiene.tmp_sweep import unbacked_collected_files

    started = time.monotonic()
    resolved = path.resolve()
    census = _StorageCensus(task_scratch.mount_points())
    census.measure(resolved, "scratch", expect_dir=True)
    total_bytes = census.totals()["scratch_bytes"]
    kept_rels = unbacked_collected_files(resolved, clones=clones)
    kept_files: list[dict[str, Any]] = []
    kept_bytes = 0
    for rel in kept_rels:
        file_path = resolved.joinpath(*rel)
        try:
            info = file_path.lstat()
            alloc = info.st_blocks * 512
        except OSError:
            alloc = 0
        kept_bytes += alloc
        kept_files.append({"path": "/".join(rel), "bytes": alloc})
    would_remove_bytes = max(0, total_bytes - kept_bytes)
    return {
        "path": str(resolved),
        "total_bytes": total_bytes,
        "would_remove_bytes": would_remove_bytes,
        "would_keep_bytes": kept_bytes,
        "kept_count": len(kept_files),
        "kept_files": kept_files,
        "disposition": "retained" if kept_files else "removed",
        "elapsed_s": round(time.monotonic() - started, 3),
    }


def _remove_held(base_fd: int, name: str, identity: tuple[int, int], *,
                 clones: Iterable[Path] | None = None) -> _Outcome:
    try:
        info = os.stat(name, dir_fd=base_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent", "no scratch directory", None
    if (info.st_dev, info.st_ino) != identity:
        return "refused", "the scratch directory is not the one this run created", None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        return "refused", "the scratch path is not a directory this user owns", None
    device, mount_id, mounts = os.fstat(base_fd).st_dev, task_scratch.fd_mount_id(base_fd), task_scratch.mount_points()
    if info.st_dev != device:
        return "refused", "the scratch directory is on another filesystem", None
    if mount_id is None or mounts is None:
        return "failed", "mount information unavailable", None
    # /proc names real paths: compare against the held base's, whatever symlinks lead to it.
    base = Path(os.readlink(f"/proc/self/fd/{base_fd}"))
    if task_scratch._mounts_below(base / name, mounts):
        return "refused", "a mount point lies below the scratch directory", None
    try:
        found = _census(base_fd, name, info, device=device, mount_id=mount_id)
    except task_scratch.ContainmentError as exc:
        return _census_outcome(exc), str(exc)[:300], None
    if found.rendezvous:
        reason = f"provider gone; kept whole for {found.rendezvous} socket or FIFO"
        return "in_use", reason, found.allocated
    holders = _holders(found, str(base / name))
    if holders is None:
        return "failed", "the process table cannot be listed", found.allocated
    if holders:
        return "in_use", f"provider gone; kept whole while {holders} live process(es) hold part of it", found.allocated
    from lu_machinery.hygiene.tmp_sweep import unbacked_collected_files  # the temp sweep's own rule for the same folder

    try:
        kept_files = unbacked_collected_files(base / name, clones=clones)
    except OSError as exc:
        return "failed", f"{type(exc).__name__}: {exc}"[:300], found.allocated
    if kept_files:
        try:
            _prune_except(
                base_fd,
                name,
                namespace=base,
                expected_dev=info.st_dev,
                expected_ino=info.st_ino,
                keep_files=frozenset(kept_files),
            )
            remaining = _census(base_fd, name, info, device=device, mount_id=mount_id)
        except (task_scratch.ContainmentError, OSError) as exc:
            return "failed", f"{type(exc).__name__}: {exc}"[:300], found.allocated
        return (
            "retained",
            f"provider gone; kept {len(kept_files)} collected audio, PDF or e-book file(s) not in Git",
            remaining.allocated,
        )
    try:
        task_scratch._remove_invocation_dir(base_fd, name, namespace=base, expected_dev=info.st_dev,
                                            expected_ino=info.st_ino)
    except (task_scratch.ContainmentError, OSError) as exc:
        # Retried: the next pass's census decides afresh, and only a census refusal is final.
        return "failed", f"{type(exc).__name__}: {exc}"[:300], found.allocated
    return "removed", "provider gone", found.allocated


@dataclass
class _Census:
    """One walk of the scratch: its inodes and link counts, its rendezvous entries and the bytes it holds."""

    rendezvous: int = 0
    # (device, inode) -> [allocated bytes, link count, names seen in the tree, is a directory]
    _links: dict[tuple[int, int], list[int]] = field(default_factory=dict)

    def add(self, info: os.stat_result, *, dead_socket: bool = False) -> None:
        """Count one entry's rendezvous status, inode link count and allocated bytes."""
        key = (info.st_dev, info.st_ino)
        if (stat.S_ISSOCK(info.st_mode) and not dead_socket) or stat.S_ISFIFO(info.st_mode):
            self.rendezvous += 1
        entry = self._links.setdefault(key, [info.st_blocks * 512, info.st_nlink, 0, stat.S_ISDIR(info.st_mode)])
        entry[2] += 1

    @property
    def owned(self) -> set[tuple[int, int]]:
        """Directories and the files whose every name lies in the tree."""
        return {key for key, (_size, links, seen, is_dir) in self._links.items() if is_dir or seen >= links}

    @property
    def shared(self) -> set[tuple[int, int]]:
        """Files also linked from outside the tree, such as a package cache's link into a virtual environment."""
        return set(self._links) - self.owned

    @property
    def allocated(self) -> int:
        """Allocated bytes of the owned inodes: a shared file keeps its outside name and its blocks."""
        return sum(self._links[key][0] for key in self.owned)


def _census(base_fd: int, name: str, info: os.stat_result, *, device: int, mount_id: int) -> _Census:
    """Walk the scratch without leaving its device or mount, giving an owner-locked directory owner rwx.

    Every descent re-proves the directory it opened (identity, device, mount id), as the remover does. Owner rwx
    on a directory of ours is what removal would grant anyway; without it a locked directory would hide its
    contents from the rendezvous and holder checks.
    """
    found = _Census()
    found.add(info)
    fd = _open_proven(base_fd, name, info, device=device, mount_id=mount_id)
    try:
        _walk(fd, found, device=device, mount_id=mount_id)
    finally:
        os.close(fd)
    return found


def _grant_owner_rwx(dir_fd: int, name: str, info: os.stat_result, *, device: int, mount_id: int) -> None:
    """Give owner rwx to the directory ``name`` below ``dir_fd`` through a descriptor proven to be it.

    As ``task_scratch.grant_owner_rwx``, except that unavailable mount information is reported as such (a later
    pass may read it), apart from a proven mismatch (final).
    """
    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino) or held.st_uid != os.geteuid():
            raise task_scratch.ContainmentError(f"directory {name!r} changed before its permission repair")
        held_mount = task_scratch.fd_mount_id(fd)
        if held_mount is None:
            raise task_scratch.ContainmentError(f"mount information unavailable for {name!r}; refusing to repair")
        if held.st_dev != device or held_mount != mount_id:
            raise task_scratch.ContainmentError(f"refusing to repair permissions across a mount at {name!r}")
        os.chmod(f"/proc/self/fd/{fd}", stat.S_IMODE(held.st_mode) | stat.S_IRWXU)
    finally:
        os.close(fd)


def _open_proven(dir_fd: int, name: str, info: os.stat_result, *, device: int, mount_id: int) -> int:
    if info.st_dev != device:
        raise task_scratch.ContainmentError(f"refusing to cross a mount boundary at {name!r}")
    try:
        fd = task_scratch._open_dir_at(dir_fd, name)
    except PermissionError:
        if info.st_uid != os.geteuid():
            raise task_scratch.ContainmentError(f"directory {name!r} belongs to another user") from None
        _grant_owner_rwx(dir_fd, name, info, device=device, mount_id=mount_id)
        fd = task_scratch._open_dir_at(dir_fd, name)
    try:
        held = task_scratch._verify_held_dir(fd, expected_dev=info.st_dev, expected_ino=info.st_ino, device=device,
                                             mount_id=mount_id, what=f"directory {name!r}")
        if stat.S_IMODE(held.st_mode) & stat.S_IRWXU != stat.S_IRWXU:
            # Readable without search (0400, 0600) still hides its entries' details: repair through the proven fd.
            os.fchmod(fd, stat.S_IMODE(held.st_mode) | stat.S_IRWXU)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _dead_socket(dir_fd: int, name: str) -> bool:
    """Whether no process has the socket ``name`` bound, by the temp sweep's own check; unknown is ``False``.

    The answer holds until removal: ``bind`` refuses an existing name, so a dead socket file never comes back.
    """
    from lu_machinery.hygiene.tmp_sweep import socket_unbound  # loaded only for a scratch that holds a socket

    return socket_unbound(Path(f"/proc/self/fd/{dir_fd}/{name}"))


def _walk(dir_fd: int, found: _Census, *, device: int, mount_id: int) -> None:
    with os.scandir(dir_fd) as it:
        entries = [(entry.name, entry.stat(follow_symlinks=False)) for entry in it]
    for name, info in entries:
        found.add(info, dead_socket=stat.S_ISSOCK(info.st_mode) and _dead_socket(dir_fd, name))
        if stat.S_ISDIR(info.st_mode):
            child = _open_proven(dir_fd, name, info, device=device, mount_id=mount_id)
            try:
                _walk(child, found, device=device, mount_id=mount_id)
            finally:
                os.close(child)


def _holders(found: _Census, root: str) -> int | None:
    """Count the other processes holding part of the scratch at ``root``; None when ``/proc`` cannot be listed.

    A holder is a working directory, root, executable, open descriptor or file mapping, matched by device and
    inode, never by name, so a renamed, deleted or oddly named file is still seen, through the process's view
    and each of its threads' (a leader that exited before its threads). A file also linked from outside counts
    unless the reference is proven to come through an outside name. A process the kernel will not let this user
    inspect is skipped: the caller's provider-exit proof, not this scan, covers the task's own processes.
    """
    try:
        pids = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return None
    me, owned, shared = str(os.getpid()), found.owned, found.shared
    return sum(1 for pid in pids if pid != me and _holds(Path("/proc", pid), owned, shared, root))


def _holds(proc: Path, owned: set[tuple[int, int]], shared: set[tuple[int, int]], root: str) -> bool:
    views = [proc]
    with contextlib.suppress(OSError):
        views += [proc / "task" / tid for tid in os.listdir(proc / "task")]
    return any(_view_holds(view, owned, shared, root) for view in views)


def _inside(reference: str | None, root: str) -> bool:
    """Whether a reference may come through the scratch: unknown, relative, or below ``root`` as written."""
    if reference is None or not reference.startswith("/"):
        return True
    spellings = (reference, reference.removesuffix(" (deleted)"))
    return any(path == root or path.startswith(root + "/") for path in spellings)


def _view_holds(proc: Path, owned: set[tuple[int, int]], shared: set[tuple[int, int]], root: str) -> bool:
    links = [proc / "cwd", proc / "root", proc / "exe"]
    with contextlib.suppress(OSError):
        links += [proc / "fd" / fd for fd in os.listdir(proc / "fd")]
    for link in links:
        with contextlib.suppress(OSError):
            held = os.stat(link)
            key = (held.st_dev, held.st_ino)
            if key in owned:
                return True
            if key in shared:
                try:
                    reference: str | None = os.readlink(link)
                except OSError:
                    reference = None
                if _inside(reference, root):
                    return True
    try:
        lines = (proc / "maps").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split(maxsplit=5)
        with contextlib.suppress(IndexError, ValueError):
            major, minor = fields[3].split(":")
            key = (os.makedev(int(major, 16), int(minor, 16)), int(fields[4]))
            if key in owned or (key in shared and _inside(fields[5] if len(fields) == 6 else None, root)):
                return True
    return False


# Live per-task storage measurement (#3198 AC-03)
_STORAGE_CATEGORIES = ("scratch", "artifacts", "logs")


def storage_limit_bytes() -> int:
    """Return the fixed per-task storage limit in bytes from ``task_log_retention.yaml``."""
    from lu_machinery.config_layer import load_config_data

    return int(load_config_data("task_log_retention.yaml")["task_storage"]["limit_bytes"])


def _is_real_dir(path: Path) -> bool:
    return not stat.S_ISLNK(mode := path.lstat().st_mode) and stat.S_ISDIR(mode)


class _StorageCensus:
    def __init__(self, mounts: frozenset[str] | None) -> None:
        self.mounts, self.uid = mounts, os.geteuid()
        self.incomplete: list[str] = []
        self._links: dict[tuple[int, int], list[Any]] = {}
        self._dirs: set[tuple[int, int]] = set()
        self._entries: set[tuple[int, int, str]] = set()
        self.folders: Counter[str] = Counter()

    def note(self, cat: str, reason: str) -> None:
        if (tag := f"{cat}:{reason}") not in self.incomplete:
            self.incomplete.append(tag)

    def _add(self, parent: tuple[int, int], name: str, info: os.stat_result, cat: str, folder: str) -> None:
        if (ek := (*parent, name)) not in self._entries:
            self._entries.add(ek)
            row = self._links.setdefault((info.st_dev, info.st_ino), [info.st_blocks * 512, info.st_nlink, 0, stat.S_ISDIR(info.st_mode), cat, folder])
            row[1], row[2] = max(row[1], info.st_nlink), row[2] + 1

    def measure(self, path: Path, cat: str, *, expect_dir: bool) -> None:
        try:
            pfd = os.open(path.parent, _DIR_FLAGS)
        except OSError as exc:
            return None if isinstance(exc, FileNotFoundError) else self.note(cat, "unreadable")
        stack: list[Any] = [(pfd, (0, 0), None, None, None, [path.name], expect_dir, "")]
        try:
            stack[0] = (pfd, ((ps := os.fstat(pfd)).st_dev, ps.st_ino), None, None, None, [path.name], expect_dir, "")
            while stack:
                fd, parent, dev, mnt, cur, pending, exp, folder = stack[-1]
                os.close(stack.pop()[0]) if not pending else self._visit(stack, fd, parent, pending.pop(), cat, expect_dir=exp, dev=dev, mnt=mnt, cur=cur, folder=folder)
        except OSError:
            self.note(cat, "unreadable")
        finally:
            while stack:
                os.close(stack.pop()[0])

    def _visit(self, stack: list[Any], pfd: int, parent: tuple[int, int], name: str, cat: str, *, expect_dir: bool | None, dev: int | None, mnt: int | None, cur: Path | None, folder: str) -> None:
        try:
            info = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        except OSError as exc:
            return None if isinstance(exc, FileNotFoundError) else self.note(cat, "unreadable" if expect_dir is not None else "stat_error")
        if stat.S_ISLNK(info.st_mode):
            return self.note(cat, "symlink_skipped") if expect_dir is not None else self._add(parent, name, info, cat, folder)
        if expect_dir is False or not stat.S_ISDIR(info.st_mode):
            if expect_dir is True:
                return self.note(cat, "non_directory_skipped")
            if expect_dir is False and (info.st_uid != self.uid or not stat.S_ISREG(info.st_mode)):
                return self.note(cat, "foreign_owner" if info.st_uid != self.uid else "non_regular_skipped")
            return self._add(parent, name, info, cat, folder)
        if info.st_uid != self.uid or self.mounts is None or (dev is not None and info.st_dev != dev) or (cur is not None and str(cur / name) in self.mounts):
            return self.note(cat, "foreign_owner" if info.st_uid != self.uid else "mount_info_unavailable" if self.mounts is None else "mount_boundary_skipped")
        try:
            fd = os.open(name, _DIR_FLAGS, dir_fd=pfd)
        except OSError as exc:
            return None if isinstance(exc, FileNotFoundError) else self.note(cat, "unreadable")
        try:
            held, hm = os.fstat(fd), task_scratch.fd_mount_id(fd)
            if (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino) or held.st_uid != self.uid or hm is None or (dev is not None and held.st_dev != dev) or (mnt is not None and hm != mnt):
                self.note(cat, "changed_during_measure" if (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino) or held.st_uid != self.uid else "mount_info_unavailable" if hm is None else "mount_boundary_skipped")
            elif (dk := (held.st_dev, held.st_ino)) not in self._dirs:
                self._dirs.add(dk)
                if len(stack) == 2:
                    folder = name
                self._add(parent, name, held, cat, folder)
                sub: Path | None = None
                with contextlib.suppress(OSError):
                    sub = Path(os.readlink(f"/proc/self/fd/{fd}"))
                with os.scandir(fd) as it:
                    stack.append((fd, dk, held.st_dev, hm, sub, [e.name for e in it], None, folder))
                    return
        except OSError:
            self.note(cat, "unreadable")
        os.close(fd)

    def totals(self) -> dict[str, int]:
        by_cat, shared = dict.fromkeys(_STORAGE_CATEGORIES, 0), 0
        for alloc, links, seen, is_dir, cat, folder in self._links.values():
            if is_dir or seen >= links:
                by_cat[cat] += alloc
                if folder:
                    self.folders[folder] += alloc
            else:
                shared += alloc
        return {**{f"{c}_bytes": by_cat[c] for c in _STORAGE_CATEGORIES}, "total_bytes": sum(by_cat.values()), "shared_bytes": shared}


def _measure_task(rec: dict[str, Any], sdir: Path, odir: Path | None, src: str, limit: int, mounts: frozenset[str] | None) -> dict[str, Any]:
    tid, nonce = str(rec["task_id"]), rec.get("run_nonce") if isinstance(rec.get("run_nonce"), str) else ""
    census, exp = _StorageCensus(mounts), environment.task_scratch_path(tid)
    remote = src == "tasks" and isinstance(rec.get("placement"), dict) and rec["placement"].get("server") not in (None, "main")
    rs, ro = rec.get("task_scratch"), rec.get("read_only_scratch")
    if (isinstance(rs, dict) and rs.get("path") == str(exp)) or (rs is None and not remote and rec.get("mode") in ("workspace-write", "danger")):
        census.measure(exp, "scratch", expect_dir=True)
    elif rs is not None:
        census.note("scratch", "invalid_path")
    if (isinstance(ro, str) and ro) or (not remote and rec.get("mode") == "read-only" and rec.get("agent") == "codex"):
        from lu_machinery.agent_runtime.read_only_tmp import dispatch_lease
        exp_ro, rec_ro = dispatch_lease(tid), Path(ro) if isinstance(ro, str) and ro else dispatch_lease(tid)
        census.measure(rec_ro, "scratch", expect_dir=True) if (rec_ro.name, rec_ro.parent.name) == (exp_ro.name, exp_ro.parent.name) else census.note("scratch", "invalid_path")
    if not remote:
        from lu_machinery.common.scratch import resolve_scratch_root
        sroot = resolve_scratch_root()
        for bname in (f"write-boundary-{tid}", f"agy-read-only-{tid}"):
            census.measure(sroot / bname, "scratch", expect_dir=True)
        if src == "hands" and odir is not None and odir.parent.name.isdigit() and len(odir.parents) >= 4 and odir.parents[3].name == "runs":
            placed_key = f"{odir.parents[2].name}-{odir.parent.name}"
            if environment.PLACED_SCRATCH_KEY.fullmatch(placed_key):
                census.measure(sroot / f"placed-boundary-{placed_key}", "scratch", expect_dir=True)
    for suf in (".artifacts", ".evidence", ".snapshots"):
        census.measure(sdir / f"{tid}{suf}", "artifacts", expect_dir=True)
    arts = [sdir / f"{tid}.result", *((sdir / "final", odir / "final") if odir else ())]
    logs = [sdir / "logs" / n for n in (f"{tid}.stdout.log", f"{tid}.stderr.log", f"{tid}.stdout.log.gz", f"{tid}.stderr.log.gz", *((f"{tid}.{nonce}.sources.jsonl",) if nonce else ()))] + ([Path(v) for v in lp.values() if isinstance(v, str) and v and Path(v).is_absolute()] if isinstance(lp := rec.get("log_paths"), dict) else [])
    if odir is not None:
        logs.extend((odir / "stdout", odir / "stderr"))
        try:
            arts.extend(odir / e.name for e in os.scandir(odir) if e.name.startswith("artifact-"))
        except OSError:
            census.note("artifacts", "unreadable")
    for cat, paths in (("artifacts", arts), ("logs", logs)):
        for p in paths:
            census.measure(p, cat, expect_dir=False)
    totals = census.totals()
    folders = ["".join(c if c.isprintable() else "?" for c in name[:64]) for name, _ in census.folders.most_common(3)]
    return {"task_id": tid, "run_nonce": nonce, "source": src, "status": str(rec.get("status") or ""), **totals, "limit_bytes": limit,
            "folders": folders,
            "over_limit": totals["total_bytes"] > limit, "complete": not census.incomplete, "incomplete": sorted(census.incomplete),
            "largest_category": max(_STORAGE_CATEGORIES, key=lambda c: totals[f"{c}_bytes"]) if totals["total_bytes"] > 0 else "none"}


def _collect_hands(hands_root: Path, errors: list[str]) -> list[tuple[dict[str, Any], Path, Path | None, str]]:
    found: list[tuple[dict[str, Any], Path, Path | None, str]] = []
    try:
        if not _is_real_dir(runs_dir := hands_root / "runs"):
            errors.append("hands_runs_unsafe")
            return []
        names = sorted(os.listdir(runs_dir))
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            errors.append("hands_runs_unreadable")
        return []
    for rh in names:
        try:
            if not _is_real_dir(rdir := runs_dir / rh) or (rdir / "fence").exists() or (hands_root / "tombstones" / rh).exists():
                continue
            launches = sorted((int(n) for n in os.listdir(rdir / "launches") if n.isdigit() and str(int(n)) == n), reverse=True)
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                errors.append(f"hands_run_unreadable:{rh}")
            continue
        for num in launches:
            if ((ld := rdir / "launches" / str(num)) / "seal").exists() or not (tf := ld / "out" / ".task" / "task.json").exists():
                continue
            try:
                rec = json_depth.loads(store.read_regular_bytes(tf).decode("utf-8"), max_depth=store._JSON_MAX_DEPTH)
                if not isinstance(rec, dict):
                    raise ValueError("not object")
            except (OSError, ValueError, RecursionError):
                errors.append(f"hands_task_unreadable:{rh}")
                continue
            if isinstance(st := rec.get("status"), str) and st in store.ACTIVE and not rec.get("settling_at"):
                found.append((rec, tf.parent, ld / "out", "hands"))
                break
    return found


def measure_running_tasks(*, tasks_root: Path | None = None, hands_root: Path | None = None, limit_bytes: int | None = None) -> dict[str, Any]:
    """Measure scratch, artifacts and logs of every running task on this host without mutating live files."""
    from lu_machinery.api.occupancy_sanitize import opaque_host_id
    from lu_machinery.orchestration.task_record_store import TaskInventory, iter_indexed_task_records

    limit = storage_limit_bytes() if limit_bytes is None else limit_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("task storage limit must be a positive integer byte count")
    mounts, errors, rows, seen, host_id = task_scratch.mount_points(), [], [], set(), None
    cands: list[tuple[dict[str, Any], Path, Path | None, str]] = []
    if tasks_root is not None:
        try:
            if not _is_real_dir(tasks_root):
                errors.append("tasks_dir_unsafe")
            else:
                for _, rec in iter_indexed_task_records(tasks_root, include_archive=False, strict=False, match_index=lambda r: r.status in store.ACTIVE,
                        inventory=TaskInventory(lambda p, _e: errors.append(f"unreadable_task_record:{p.name}"), include_sidecars=False),
                        on_error=lambda p, _e: errors.append(f"tasks_dir_unreadable:{p.name}") if p == tasks_root or not p.is_dir() else None):
                    if rec.get("schema_version") == 2 and isinstance(st := rec.get("status"), str) and st in store.ACTIVE and not rec.get("settling_at"):
                        cands.append((rec, tasks_root, None, "tasks"))
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                errors.append("tasks_dir_unreadable")
    cands.extend(_collect_hands(hands_root, errors) if hands_root is not None else ())
    for rec, sd, od, src in cands:
        try:
            environment.task_scratch_path(tid := (raw_tid if isinstance(raw_tid := rec.get("task_id"), str) else ""))
        except ValueError:
            errors.append(f"invalid_task_id:{src}")
            continue
        if (rk := (tid, rec.get("run_nonce") if isinstance(rec.get("run_nonce"), str) else "")) not in seen:
            seen.add(rk)
            rows.append(_measure_task(rec, sd, od, src, limit, mounts))
    rows.sort(key=lambda r: (-r["total_bytes"], r["task_id"]))
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        from lu_machinery import host_context
        host_id = loaded if isinstance(loaded := host_context.load_host_id(), str) and opaque_host_id(loaded) else None
    return {"limit_bytes": limit, "host": host_id, "complete": not errors and all(r["complete"] for r in rows), "errors": errors,
            "tasks": rows, "overruns": [r for r in rows if r["over_limit"]], "incomplete_tasks": [r for r in rows if not r["complete"]]}


REFERENCE_BYTES = 32 * 1024 * 1024  # not-a-parameter: retention's memory guard for a single record or sidecar
MAX_ARTIFACT_COUNT = 2**63 - 1  # not-a-parameter: largest signed 64-bit count accepted on the wire


def check_receipt_space(record: dict) -> None:
    """Reserve room for both counts before any removal, even when the record is nearly full."""
    counts = {"folders": MAX_ARTIFACT_COUNT, "bytes": MAX_ARTIFACT_COUNT}
    store.bounded_record_json(dict(record, test_artifacts=counts), trailing_newline=True)


def artifact_reference(fd: int, name: str, *, digest: str | None = None, limit: int = REFERENCE_BYTES) -> str:
    """Read a sibling answer or handoff without following a link, blocking on a FIFO or trusting stale bytes."""
    try:
        source = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        if digest is not None:
            raise
        return ""
    with os.fdopen(source, "rb") as stream:
        info = os.fstat(source)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("unsafe artifact reference")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size or (digest is not None and store.digest(data) != digest):
            raise ValueError("stale artifact reference")
        return data.decode()


def reference_text(*sources: str) -> str:
    """Keep plain answers and include JSON strings with their real line breaks and path characters."""
    parts = list(sources)

    def collect(value: Any) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            parts.extend(value)
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for source in sources:
        if "\\" in source and source.lstrip().startswith(("{", "[", '"')):
            with contextlib.suppress(ValueError):
                collect(json_depth.loads(source, max_depth=store._JSON_MAX_DEPTH))
    return "\n".join(parts)


@dataclass
class TestArtifacts:
    """One rule for peer export, local settlement and retention. Count outer roots and logical leaf bytes."""

    references: str = ""
    kinds: Counter[str] = field(default_factory=Counter)
    sizes: Counter[str] = field(default_factory=Counter)

    @property
    def size(self) -> int:
        return self.sizes.total()

    def summary(self) -> dict[str, int]:
        return {"folders": self.kinds.total(), "bytes": self.size}

    def named(self, path: str) -> bool:
        # A reference to a descendant keeps the entire marked folder. A named parent keeps its whole tree.
        # Quiet collection adds a placed-<nonce>/ wrapper after the provider wrote its answer.
        parts = path.split("/")
        if re.fullmatch(r"placed-[a-f0-9]{32}", parts[0]) and len(parts) > 1:
            parts = parts[1:]
        for depth in range(1, len(parts) + 1):
            candidate = "/".join(parts[:depth])
            if candidate not in self.references:
                continue
            end = r"(?![\w-]|\.[\w.-])" if depth == len(parts) else r"/?(?![\w/-]|\.[\w.-])"
            if re.search(r"(?<![\w.-])" + re.escape(candidate) + end, self.references):
                return True
        return parts[-1] in self.references and bool(
            re.search(r"(?<![\w./-])" + re.escape(parts[-1]) + r"(?![\w-]|\.[\w.-])", self.references)
        )

    def exclude(self, path: str, info: os.stat_result, child: int | None, *, mount: int, apply_at: int | None = None) -> bool:
        """A missing child descriptor denotes a link, never inspect its target."""
        name = path.rsplit("/", 1)[-1]
        if name in {"site-packages", "node_modules", "__pycache__"}:
            kind = name
        elif re.fullmatch(r"pytest-of-[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
            kind = "pytest"
        elif child is not None:
            try:
                marker = os.stat("pyvenv.cfg", dir_fd=child, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(marker.st_mode):
                return False
            kind = "virtualenv"
        else:
            return False
        if self.named(path):
            return False
        if child is None:
            size = info.st_size
            if apply_at is not None:
                if not os.path.samestat(info, os.stat(name, dir_fd=apply_at, follow_symlinks=False)):
                    raise ValueError("artifact link changed")
                os.unlink(name, dir_fd=apply_at)
        else:
            size, _ = task_scratch._walk_stats(child, device=info.st_dev, mount_id=mount)
            if apply_at is not None:
                if not info.st_mode & stat.S_IWUSR:
                    os.fchmod(child, stat.S_IMODE(info.st_mode) | stat.S_IWUSR)
                task_scratch._rmtree_fd(child, device=info.st_dev, mount_id=mount)
                task_scratch._rmdir_held(apply_at, name, held_fd=child, held_st=info)
        self.kinds[kind] += 1
        self.sizes[kind] += size
        return True

    def prune(self, parent: int, name: str, *, apply: bool, expected: os.stat_result | None = None) -> None:
        """The caller holds the task lock and has proved settlement. Even preview pins each plain directory."""
        mount = task_scratch.fd_mount_id(parent)
        if mount is None:
            raise ValueError("artifact mount unknown")
        device = os.fstat(parent).st_dev

        def visit(fd: int, key: str, info: os.stat_result, path: str) -> None:
            target = fd if apply else None
            if stat.S_ISLNK(info.st_mode) and path:
                self.exclude(path, info, None, mount=mount, apply_at=target)
            if not stat.S_ISDIR(info.st_mode):
                return
            child = os.open(key, _DIR_FLAGS, dir_fd=fd)
            try:
                held = task_scratch._verify_held_dir(child, expected_dev=info.st_dev, expected_ino=info.st_ino,
                                                     device=device, mount_id=mount, what=key)
                if held.st_uid != os.geteuid():
                    raise ValueError("foreign artifact directory")
                if path and self.exclude(path, info, child, mount=mount, apply_at=target):
                    return
                with os.scandir(child) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                            visit(child, entry.name, entry.stat(follow_symlinks=False),
                                  f"{path}/{entry.name}" if path else entry.name)
            finally:
                os.close(child)

        visit(parent, name, expected or os.stat(name, dir_fd=parent, follow_symlinks=False), "")
