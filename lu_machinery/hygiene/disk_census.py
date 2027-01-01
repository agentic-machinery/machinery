"""Disk census: how each filesystem's used bytes split into named categories (#2302).

One walk per category per run, then one walk of the rest of the filesystem, the
explicit ``unclassified`` category. What no walk could read (directories this user
may not list, filesystem metadata, deleted files still open) is the filesystem's
``unmeasured`` remainder. A filesystem's census is complete only when every walk
finished inside the run's time budget and ``unmeasured`` is within
:data:`TOLERANCE` of ``df`` used bytes, so the categories plus ``unclassified``
add up to used bytes within that tolerance.

A file with several hard links (uv links its cache into every virtual environment)
counts ``blocks / links`` at each link, so its bytes split between the categories
that hold its links and are never counted twice. A walk stays on its filesystem
and never follows a symbolic link. A category path inside another category's path
belongs to the more specific category: the outer walk skips it. Configured paths
are opened component by component without following a link, so they must be the
real, link-free paths: a filesystem path that is not fails the census
(``filesystem_root_unreadable``), and a category path that is not is counted as
unreadable and left unwalked.

Category paths are host configuration, read from a host-local settings file
(``--settings``, else ``$LU_DISK_CENSUS_SETTINGS``, else
``disk-census.json`` in the machinery user config directory) and never written anywhere:
the Prometheus textfile and the JSON summary carry only the server, filesystem and
category names, which must match :data:`NAME_PATTERN`. Nothing is deleted.

Retention: a category with ``retention_days`` reports its items (the entries
``item_depth`` levels below each of its paths) whose newest modification time is
older than the limit as ``over_limit_bytes``. Without a limit, the item age is still
reported and ``over_limit_bytes`` is omitted, never 0. When part of a category could
not be read (a configured path or a directory below it), its oldest item age and
over-limit bytes are omitted too: a hidden newer file could change either.

Mount points below the filesystem path (from ``/proc/self/mountinfo``) are pruned by
their directory entry, so a bind mount of the same filesystem is not walked twice, and
a category path reached through another mount is counted as unreadable.

Shared blocks: on XFS and Btrfs a copy can share its blocks with the original
(``FICLONE``), and every copy's ``st_blocks`` counts them in full. There the categories
may add up to more than ``df`` used bytes; the census stays complete and reports the sum
minus used as ``shared_excess_bytes``. It is a lower bound: used bytes no walk could read
hide as many shared ones. On any other filesystem such a sum is a double count and the
census is incomplete (``categories_exceed_used``).

The session scratch folders of Antigravity are added to ``worker_scratch`` by this program,
on the filesystem whose device holds them. A configured path on another device still fails
the filesystem's census (``category_path_off_filesystem``).

Unreadable service-owned directories can optionally be supplemented by an existing
root-owned state-root Prometheus textfile (``state_root_prom`` and per-category
``state_roots`` in settings), without granting the census new privileges. The textfile
is accepted only when it is a symlink-free, owner-controlled regular file with
``lu_state_root_collect_ok == 1`` and a fresh ``lu_state_root_textfile_scraped_unixtime``
within ``state_root_max_age_s``; any missing, unreadable, stale, failed or malformed
textfile falls back to the unprivileged walk so unreadable space stays honestly
incomplete. Paths measured via a state root are pruned from all walks to prevent
double-counting, and omit item age and over-limit bytes because aggregate totals do
not observe per-item modification times.

The census is not a snapshot: an entry moved from one category to another between
their walks is counted in both or neither for that run, within the run's tolerance.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from prometheus_client import CollectorRegistry, Gauge, generate_latest
from prometheus_client.parser import text_string_to_metric_families

from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.cli_health.check import CliHealthConfigError, write_atomic_text
from lu_machinery.common import json_depth, user_config
from lu_machinery.common.task_scratch import fd_mount_id, mount_points

SETTINGS_SCHEMA = "disk-census.settings.v1"
SUMMARY_SCHEMA = "disk-census.summary.v1"
SETTINGS_ENV = "LU_DISK_CENSUS_SETTINGS"
SETTINGS_NAME = "disk-census.json"
SETTINGS_MAX_BYTES = 64 * 1024
_STATE_ROOT_CLOCK_SKEW_S = 60.0  # not-a-parameter: integer-second scrape timestamp clock-skew guard
_STATE_ROOT_MAX_BYTES = 2**63  # not-a-parameter: 64-bit integer bound for Prometheus byte gauges
_STATE_ROOT_USED_METRIC = "lu_state_root_used_bytes"
_STATE_ROOT_OK_METRIC = "lu_state_root_collect_ok"
_STATE_ROOT_SCRAPED_METRIC = "lu_state_root_textfile_scraped_unixtime"
# Categories plus unclassified must reach df used bytes within this share of it.
TOLERANCE = 0.02
DEFAULT_TIME_BUDGET_S = 900.0
MAX_ITEM_DEPTH = 3
UNCLASSIFIED = "unclassified"
# Filesystem and category names are public output: no path, no host name. The server
# name is an opaque Monitor host id (occupancy_sanitize.opaque_host_id).
NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,47}")
# Incomplete reasons, a fixed set so the textfile label never carries free text.
REASON_NONE = "none"
REASON_BUDGET = "time_budget_exceeded"
REASON_UNMEASURED = "unmeasured_over_tolerance"
REASON_OVERCOUNT = "categories_exceed_used"
REASON_STATVFS = "statvfs_failed"
REASON_ROOT = "filesystem_root_unreadable"
REASON_OFF_FILESYSTEM = "category_path_off_filesystem"
REASON_WALK = "walk_failed"
REASON_MOUNTS = "mount_table_unreadable"
REASONS = (REASON_NONE, REASON_BUDGET, REASON_UNMEASURED, REASON_OVERCOUNT, REASON_STATVFS, REASON_ROOT,
           REASON_OFF_FILESYSTEM, REASON_WALK, REASON_MOUNTS)
# How often (in entries) a walk checks its deadline.
_DEADLINE_STRIDE = 2048
# Filesystem types whose files can share blocks, so the sum of st_blocks may pass the used bytes.
_BLOCK_SHARING_TYPES = frozenset({"xfs", "btrfs"})
_MOUNTINFO = Path("/proc/self/mountinfo")


class SettingsError(ValueError):
    """The settings file is missing, unsafe or invalid; the run writes nothing."""


class _BudgetExceeded(Exception):
    """The run's deadline passed during a walk."""


class _WalkFailed(Exception):
    """A walk stopped on an error it cannot skip (its root became unreadable, or a listing failed midway)."""


@dataclass(frozen=True)
class CategorySettings:
    name: str
    paths: tuple[str, ...]
    retention_days: float | None
    item_depth: int
    state_roots: tuple[tuple[str, str], ...] = ()  # (normalized_path, state_root_name)


@dataclass(frozen=True)
class FilesystemSettings:
    name: str
    path: str
    categories: tuple[CategorySettings, ...]


@dataclass(frozen=True)
class Settings:
    server: str
    prom_out: str
    time_budget_s: float
    filesystems: tuple[FilesystemSettings, ...]
    state_root_prom: str | None = None
    state_root_max_age_s: float | None = None


@dataclass
class CategoryResult:
    name: str
    retention_days: float | None
    bytes: float = 0.0
    items: int = 0
    oldest_item_mtime: float | None = None
    over_limit_bytes: float | None = None
    missing_paths: int = 0
    unreadable_paths: int = 0
    unreadable_dirs: int = 0  # directories below its paths the walk could not list
    state_root_paths: int = 0  # configured paths measured via the state-root textfile
    complete: bool = False


@dataclass
class FilesystemResult:
    name: str
    size_bytes: int | None = None
    used_bytes: int | None = None
    shared_excess_bytes: int | None = None  # None: the filesystem cannot share blocks, or not every walk finished
    categories: list[CategoryResult] = field(default_factory=list)
    unreadable_dirs: int = 0
    complete: bool = False
    reason: str = REASON_NONE

    def measured_bytes(self) -> float:
        """Bytes of the complete categories only: the same totals the textfile and the API publish."""
        return sum(category.bytes for category in self.categories if category.complete)

    def unmeasured_bytes(self) -> float | None:
        return None if self.used_bytes is None else self.used_bytes - self.measured_bytes()


# --------------------------------------------------------------------------------------------- settings


def default_settings_path(env: dict[str, str] | None = None) -> Path:
    """``$LU_DISK_CENSUS_SETTINGS``, else ``disk-census.json`` in the user config directory (``user_config``)."""
    environ = os.environ if env is None else env
    explicit = environ.get(SETTINGS_ENV, "").strip()
    if explicit:
        return Path(explicit)
    return user_config.config_path(SETTINGS_NAME, environ)


def _exact_keys(raw: object, required: set[str], optional: set[str], where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SettingsError(f"{where} must be an object")
    keys = set(raw)
    if not required <= keys or not keys <= required | optional:
        raise SettingsError(f"{where} keys must be {sorted(required)} plus optional {sorted(optional)}")
    return raw


def _name(value: object, where: str) -> str:
    if not isinstance(value, str) or not NAME_PATTERN.fullmatch(value):
        raise SettingsError(f"{where} must match {NAME_PATTERN.pattern}")
    return value


def _absolute(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        raise SettingsError(f"{where} must be an absolute path")
    return os.path.normpath(value)


def _positive_number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise SettingsError(f"{where} must be a positive number")
    return float(value)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def parse_settings(raw: object) -> Settings:
    """Validate a settings document; an unknown key, a wrong type or an overlap is refused, never ignored."""
    top = _exact_keys(
        raw,
        {"schema", "server", "prom_out", "filesystems"},
        {"time_budget_s", "state_root_prom", "state_root_max_age_s"},
        "settings",
    )
    if top["schema"] != SETTINGS_SCHEMA:
        raise SettingsError(f"settings schema must be {SETTINGS_SCHEMA}")
    server = top["server"]
    if not isinstance(server, str) or not opaque_host_id(server):
        raise SettingsError("server must be an opaque Monitor host id")
    prom_out = _absolute(top["prom_out"], "prom_out")
    if not prom_out.endswith(".prom"):
        raise SettingsError("prom_out must name a .prom file")
    raw_sr_prom = top.get("state_root_prom")
    state_root_prom: str | None = None
    if raw_sr_prom is not None:
        state_root_prom = _absolute(raw_sr_prom, "state_root_prom")
        if not state_root_prom.endswith(".prom"):
            raise SettingsError("state_root_prom must name a .prom file")
        if state_root_prom == prom_out:
            raise SettingsError("state_root_prom must not equal prom_out")
    raw_sr_max_age = top.get("state_root_max_age_s")
    if raw_sr_max_age is not None and state_root_prom is None:
        raise SettingsError("state_root_max_age_s requires state_root_prom")
    if state_root_prom is not None and raw_sr_max_age is None:
        raise SettingsError("state_root_prom requires state_root_max_age_s")
    state_root_max_age_s = (
        None if raw_sr_max_age is None else _positive_number(raw_sr_max_age, "state_root_max_age_s")
    )
    budget = _positive_number(top.get("time_budget_s", DEFAULT_TIME_BUDGET_S), "time_budget_s")
    if not isinstance(top["filesystems"], list) or not top["filesystems"]:
        raise SettingsError("filesystems must be a non-empty list")
    filesystems: list[FilesystemSettings] = []
    fs_names: set[str] = set()
    seen_state_roots: set[str] = set()
    for fs_raw in top["filesystems"]:
        fs = _exact_keys(fs_raw, {"name", "path", "categories"}, set(), "filesystem")
        fs_name = _name(fs["name"], "filesystem name")
        if fs_name in fs_names:
            raise SettingsError("filesystem names must be unique")
        fs_names.add(fs_name)
        fs_path = _absolute(fs["path"], "filesystem path")
        if not isinstance(fs["categories"], list):
            raise SettingsError("categories must be a list")
        categories: list[CategorySettings] = []
        seen_paths: dict[str, str] = {}
        fs_state_root_paths: set[str] = set()
        for cat_raw in fs["categories"]:
            cat = _exact_keys(
                cat_raw, {"name", "paths"}, {"retention_days", "item_depth", "state_roots"}, "category"
            )
            cat_name = _name(cat["name"], "category name")
            if cat_name == UNCLASSIFIED or any(c.name == cat_name for c in categories):
                raise SettingsError("category names must be unique and not 'unclassified'")
            if not isinstance(cat["paths"], list) or (not cat["paths"] and cat_name != "worker_scratch"):
                raise SettingsError("category paths must be a non-empty list")
            paths = tuple(_absolute(p, "category path") for p in cat["paths"])
            for path in paths:
                if not _inside(path, fs_path) or path == fs_path:
                    raise SettingsError("a category path must lie below its filesystem path")
                if path in seen_paths:
                    raise SettingsError("a path may belong to one category only")
                for other, owner in seen_paths.items():
                    if owner == cat_name and (_inside(path, other) or _inside(other, path)):
                        raise SettingsError("paths of one category must not nest")
                seen_paths[path] = cat_name
            cat_state_roots: list[tuple[str, str]] = []
            raw_cat_sr = cat.get("state_roots")
            if raw_cat_sr is not None:
                if not isinstance(raw_cat_sr, dict):
                    raise SettingsError("state_roots must be an object mapping path to root name")
                seen_cat_sr_paths: set[str] = set()
                for raw_path, raw_root in raw_cat_sr.items():
                    sr_path = _absolute(raw_path, "state_root path")
                    sr_name = _name(raw_root, "state_root name")
                    if sr_path in seen_cat_sr_paths:
                        raise SettingsError("duplicate state_root path")
                    if sr_path not in paths:
                        raise SettingsError("each state_root path must be listed in category paths")
                    if sr_name in seen_state_roots:
                        raise SettingsError("each state_root name may be used once only")
                    seen_cat_sr_paths.add(sr_path)
                    seen_state_roots.add(sr_name)
                    fs_state_root_paths.add(sr_path)
                    cat_state_roots.append((sr_path, sr_name))
                if cat_state_roots and state_root_prom is None:
                    raise SettingsError("state_roots requires state_root_prom")
            retention = cat.get("retention_days")
            retention_days = None if retention is None else _positive_number(retention, "retention_days")
            depth = cat.get("item_depth", 1)
            if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= MAX_ITEM_DEPTH:
                raise SettingsError(f"item_depth must be an integer from 1 to {MAX_ITEM_DEPTH}")
            categories.append(CategorySettings(cat_name, paths, retention_days, depth, tuple(cat_state_roots)))
        for sr_path in fs_state_root_paths:
            for other in seen_paths:
                if other != sr_path and _inside(other, sr_path):
                    raise SettingsError("no category path may nest inside a state_root path")
        filesystems.append(FilesystemSettings(fs_name, fs_path, tuple(categories)))
    return Settings(
        server,
        prom_out,
        budget,
        tuple(filesystems),
        state_root_prom=state_root_prom,
        state_root_max_age_s=state_root_max_age_s,
    )


def load_settings(path: Path) -> Settings:
    """Read an owner-controlled settings file (no symbolic link, not group- or world-writable)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as exc:
        raise SettingsError(f"settings unreadable: {type(exc).__name__}") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in {os.geteuid(), 0} or info.st_mode & 0o022:
            raise SettingsError("settings must be an owner-controlled regular file")
        data = stream.read(SETTINGS_MAX_BYTES + 1)
    if len(data) > SETTINGS_MAX_BYTES:
        raise SettingsError("settings exceed the size limit")
    try:
        raw = json_depth.loads(data, max_depth=8)
    except (ValueError, RecursionError) as exc:
        raise SettingsError(f"settings are not valid JSON: {type(exc).__name__}") from None
    return parse_settings(raw)


# --------------------------------------------------------------------------------------------- walking

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def _components(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


def _open_dir(parts: list[str], base_fd: int | None = None) -> int:
    """A descriptor for the directory ``parts`` below ``base_fd`` (else ``/``), one component at a time.

    No symbolic link is followed: a component that is (or becomes) one fails the open instead of
    leading elsewhere, so a path inside the walked tree cannot be redirected by whoever writes there.
    """
    fd = os.open("/", _DIR_FLAGS) if base_fd is None else os.dup(base_fd)
    try:
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _share(info: os.stat_result) -> float:
    """Allocated bytes this directory entry carries: a file with N links carries 1/N at each link."""
    allocated = info.st_blocks * 512
    if stat.S_ISDIR(info.st_mode) or info.st_nlink <= 1:
        return float(allocated)
    return allocated / info.st_nlink


def _load_state_root_usage(path_str: str, *, now: float, max_age_s: float) -> dict[str, int] | None:
    """Read a symlink-free, owner-controlled, fresh state-root Prometheus textfile; return None on any fault."""
    parts = _components(path_str)
    if not parts:
        return None
    *parents, name = parts
    try:
        parent_fd = _open_dir(parents)
    except OSError:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError:
        return None
    finally:
        os.close(parent_fd)
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {os.geteuid(), 0} or info.st_mode & 0o022:
                return None
            data = stream.read(SETTINGS_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > SETTINGS_MAX_BYTES:
        return None
    try:
        text = data.decode("utf-8")
        families = list(text_string_to_metric_families(text))
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        return None
    ok_values: list[float] = []
    scraped_values: list[float] = []
    used: dict[str, int] = {}
    for family in families:
        for sample in family.samples:
            if sample.name == _STATE_ROOT_OK_METRIC:
                if sample.labels or not math.isfinite(sample.value):
                    return None
                ok_values.append(sample.value)
            elif sample.name == _STATE_ROOT_SCRAPED_METRIC:
                if sample.labels or not math.isfinite(sample.value):
                    return None
                scraped_values.append(sample.value)
            elif sample.name == _STATE_ROOT_USED_METRIC:
                if set(sample.labels) != {"root"}:
                    return None
                root_name = sample.labels["root"]
                val = sample.value
                if (
                    not NAME_PATTERN.fullmatch(root_name)
                    or root_name in used
                    or not math.isfinite(val)
                    or val < 0
                    or val > _STATE_ROOT_MAX_BYTES
                    or not val.is_integer()
                ):
                    return None
                used[root_name] = int(val)
    if ok_values != [1.0] or len(scraped_values) != 1:
        return None
    scraped_at = scraped_values[0]
    if scraped_at < 0 or scraped_at > now + _STATE_ROOT_CLOCK_SKEW_S or now - scraped_at > max_age_s:
        return None
    return used


@dataclass
class _Root:
    """One resolved category path: a directory descriptor, a file in its parent's descriptor, or a state-root total."""

    category: int
    fd: int  # -1 when measured via a state-root aggregate
    name: str | None  # None: ``fd`` is the directory itself; else the file's name inside ``fd``
    info: os.stat_result
    state_root_bytes: int | None = None


class _Walker:
    """Walks one filesystem through directory descriptors (``os.fwalk``), never across a mount or a symlink.

    ``prune_dirs`` holds the (device, inode) of directory roots of other categories; ``prune_entries`` holds
    (parent device, parent inode, name) of file roots, so another hard link to that file is still counted.
    """

    def __init__(self, dev: int, deadline: float, clock: Callable[[], float]) -> None:
        self.dev = dev
        self.deadline = deadline
        self.clock = clock
        self.prune_dirs: set[tuple[int, int]] = set()
        self.prune_entries: set[tuple[int, int, str]] = set()
        self.unreadable_dirs = 0
        self._ticks = 0

    def check_deadline(self) -> None:
        if self.clock() > self.deadline:
            raise _BudgetExceeded

    def _tick(self) -> None:
        self._ticks += 1
        if self._ticks % _DEADLINE_STRIDE == 0:
            self.check_deadline()

    def _unreadable(self, _error: OSError) -> None:
        self.unreadable_dirs += 1

    def walk(self, root_fd: int, root_info: os.stat_result, item_depth: int) -> tuple[float, list[list[float]]]:
        """Bytes under the directory ``root_fd`` (itself included) and ``[bytes, newest_mtime]`` per item.

        An item is an entry ``item_depth`` levels below the root. The deadline is checked at every
        directory, every :data:`_DEADLINE_STRIDE` entries and once more when the walk ends.
        """
        total = _share(root_info)
        items: list[list[float]] = []
        item_of_dir: dict[str, int] = {}
        try:
            total += self._walk_entries(root_fd, item_depth, items, item_of_dir)
        except OSError as exc:
            raise _WalkFailed(type(exc).__name__) from None
        self.check_deadline()
        return total, items

    def _walk_entries(self, root_fd: int, item_depth: int, items: list[list[float]],
                      item_of_dir: dict[str, int]) -> float:
        total = 0.0
        for dirpath, dirs, files, dirfd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False,
                                                    onerror=self._unreadable):
            self.check_deadline()
            depth = dirpath.count("/")
            item = item_of_dir.pop(dirpath, -1)
            here = os.fstat(dirfd)
            keep: list[str] = []
            denied = False
            for name in (*dirs, *files):
                self._tick()
                try:
                    info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                except FileNotFoundError:
                    continue  # vanished since the listing
                except OSError:
                    denied = True  # listed but not readable (a directory without search permission)
                    continue
                is_dir = stat.S_ISDIR(info.st_mode)
                if (info.st_dev != self.dev or (is_dir and (info.st_dev, info.st_ino) in self.prune_dirs)
                        or (here.st_dev, here.st_ino, name) in self.prune_entries):
                    continue
                size = _share(info)
                total += size
                child_item = item
                if depth + 1 == item_depth:
                    items.append([0.0, info.st_mtime])
                    child_item = len(items) - 1
                if child_item >= 0:
                    record = items[child_item]
                    record[0] += size
                    record[1] = max(record[1], info.st_mtime)
                if is_dir:
                    keep.append(name)
                    if child_item >= 0:
                        item_of_dir[f"{dirpath}/{name}"] = child_item
            if denied:
                self.unreadable_dirs += 1  # its entries' bytes stay unmeasured
            kept = set(keep)
            dirs[:] = [name for name in dirs if name in kept]
        return total


def _filesystem_type(mount_id: int) -> str | None:
    """The type of a mount from the kernel's mount table, or ``None`` when unknown."""
    try:
        lines = _MOUNTINFO.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.split(" ", 1)[0] == str(mount_id):
            return line.partition(" - ")[2].split(" ", 1)[0] or None
    return None


def _device(path: Path) -> int:
    """Device of ``path`` itself (a link is not followed), else of its nearest parent that can be read."""
    for node in (path, *path.parents):
        try:
            return os.lstat(node).st_dev
        except OSError:
            continue
    raise FileNotFoundError(path.name)


def _prune_mount_points(fs: FilesystemSettings, root_fd: int, root_mount: int, walker: _Walker) -> str:
    """Prune every mount point below the filesystem root by its entry, so no walk enters a mount.

    ``st_dev`` already stops a walk at another device; this also stops it at a bind mount of the same
    filesystem, which would count the aliased tree twice. The entry, not the inode, is pruned: the
    inode is also the original directory's, so only an entry on the root's own mount is pruned (a
    mount point inside a bind mount would name the original directory's entry). A mount point this
    user cannot reach cannot be walked either; without the mount table the census is incomplete.
    """
    points = mount_points()
    if points is None:
        return REASON_MOUNTS
    prefix = fs.path.rstrip("/") + "/"
    for point in points:
        if not point.startswith(prefix) or len(point) <= len(prefix):
            continue  # outside the filesystem path, or the filesystem's own mount
        *parents, name = _components(point[len(prefix):])
        try:
            parent_fd = _open_dir(parents, root_fd)
        except OSError:
            continue  # unreachable from the root without a link: no walk reaches it either
        try:
            here = os.fstat(parent_fd)
            on_root_mount = fd_mount_id(parent_fd) == root_mount
        finally:
            os.close(parent_fd)
        if on_root_mount:
            walker.prune_entries.add((here.st_dev, here.st_ino, name))
    return REASON_NONE


def _resolve_roots(
    fs: FilesystemSettings, root_fd: int, root_info: os.stat_result, root_mount: int,
    categories: list[CategoryResult], walker: _Walker,
    state_root_usage: dict[str, int] | None = None,
) -> tuple[list[_Root], str]:
    """Open every category path from the filesystem root's descriptor, following no symlink on the way.

    A configured path on another device is a settings error for the whole filesystem (checked first);
    an Antigravity scratch folder on another device belongs to that filesystem and is left out. A path
    that is a symlink, reached through or at another mount of this filesystem (a bind mount), or
    whose directory is already a root, is counted as unreadable and not walked, so no directory is
    walked twice.
    """
    roots: list[_Root] = []

    def off_filesystem(parent_fd: int) -> tuple[list[_Root], str]:
        os.close(parent_fd)
        for root in roots:
            if root.fd >= 0:
                os.close(root.fd)
        return [], REASON_OFF_FILESYSTEM

    for index, category in enumerate(fs.categories):
        cat_state_roots = dict(category.state_roots)
        paths = category.paths
        if category.name == "worker_scratch":
            from lu_machinery.hygiene.tmp_sweep import agy_brains, agy_scratch_paths
            try:
                paths += tuple(str(p) for brain in agy_brains() if _inside(str(brain), fs.path)
                               for p in agy_scratch_paths(brain) if _device(p) == root_info.st_dev)
            except (OSError, ValueError):
                categories[index].unreadable_paths += 1
        for configured in paths:
            *parents, name = _components(os.path.relpath(configured, fs.path))  # settings keep it below
            try:
                parent_fd = _open_dir(parents, root_fd)
            except FileNotFoundError:
                categories[index].missing_paths += 1
                continue
            except OSError:
                categories[index].unreadable_paths += 1
                continue
            here = os.fstat(parent_fd)
            if here.st_dev != root_info.st_dev:
                return off_filesystem(parent_fd)
            if fd_mount_id(parent_fd) != root_mount:  # reached through a bind mount of this filesystem
                os.close(parent_fd)
                categories[index].unreadable_paths += 1
                continue
            try:
                info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.close(parent_fd)
                categories[index].missing_paths += 1
                continue
            except OSError:
                os.close(parent_fd)
                categories[index].unreadable_paths += 1
                continue
            if info.st_dev != root_info.st_dev:
                return off_filesystem(parent_fd)
            if (here.st_dev, here.st_ino, name) in walker.prune_entries:
                os.close(parent_fd)  # a mount point of this filesystem, or a file entry already taken as a root
                categories[index].unreadable_paths += 1
                continue
            if stat.S_ISLNK(info.st_mode):
                os.close(parent_fd)  # not followed; the link itself stays with whatever holds its directory
                categories[index].unreadable_paths += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                sr_name = cat_state_roots.get(configured)
                sr_bytes = None if sr_name is None or state_root_usage is None else state_root_usage.get(sr_name)
                if sr_bytes is not None:
                    os.close(parent_fd)
                    key = (info.st_dev, info.st_ino)
                    if key == (root_info.st_dev, root_info.st_ino) or key in walker.prune_dirs:
                        categories[index].unreadable_paths += 1
                        continue
                    walker.prune_dirs.add(key)
                    walker.prune_entries.add((here.st_dev, here.st_ino, name))
                    roots.append(_Root(index, -1, None, info, state_root_bytes=sr_bytes))
                    continue
                try:
                    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
                except OSError:
                    categories[index].unreadable_paths += 1
                    continue
                finally:
                    os.close(parent_fd)
                opened = os.fstat(fd)
                key = (opened.st_dev, opened.st_ino)
                # Replaced between the stat and the open, or the same directory as the filesystem root or another root.
                if (key != (info.st_dev, info.st_ino) or key == (root_info.st_dev, root_info.st_ino)
                        or key in walker.prune_dirs or fd_mount_id(fd) != root_mount):
                    os.close(fd)
                    categories[index].unreadable_paths += 1
                    continue
                walker.prune_dirs.add(key)
                roots.append(_Root(index, fd, None, opened))
            else:
                walker.prune_entries.add((here.st_dev, here.st_ino, name))
                roots.append(_Root(index, parent_fd, name, info))
    return roots, REASON_NONE


def _census_filesystem(
    fs: FilesystemSettings,
    *,
    deadline: float,
    now: float,
    clock: Callable[[], float],
    statvfs: Callable[[int], Any],
    state_root_usage: dict[str, int] | None = None,
) -> FilesystemResult:
    result = FilesystemResult(fs.name)
    categories = [CategoryResult(c.name, c.retention_days) for c in fs.categories]
    unclassified = CategoryResult(UNCLASSIFIED, None)
    result.categories = [*categories, unclassified]
    try:
        root_fd = _open_dir(_components(fs.path))  # the configured path, symlink-free
    except OSError:
        result.reason = REASON_ROOT
        return result
    roots: list[_Root] = []
    shares_blocks = False
    try:
        root_info = os.fstat(root_fd)
        walker = _Walker(root_info.st_dev, deadline, clock)
        root_mount = fd_mount_id(root_fd)
        reason = REASON_MOUNTS if root_mount is None else _prune_mount_points(fs, root_fd, root_mount, walker)
        if reason == REASON_NONE and root_mount is not None:
            shares_blocks = _filesystem_type(root_mount) in _BLOCK_SHARING_TYPES
            roots, reason = _resolve_roots(
                fs, root_fd, root_info, root_mount, categories, walker, state_root_usage=state_root_usage
            )
        result.reason = reason
        if reason == REASON_NONE:
            # Without verified roots nothing is walked, but the sizes and unreadable count below are still read.
            try:
                for index, spec in enumerate(fs.categories):
                    before = walker.unreadable_dirs
                    for root in (row for row in roots if row.category == index):
                        if root.state_root_bytes is not None:
                            categories[index].bytes += float(root.state_root_bytes)
                            categories[index].state_root_paths += 1
                            walker.check_deadline()
                            continue
                        if root.name is None:
                            total, items = walker.walk(root.fd, root.info, spec.item_depth)
                        else:
                            total, items = _share(root.info), [[_share(root.info), root.info.st_mtime]]
                        categories[index].bytes += total
                        _add_items(categories[index], items, now)
                    categories[index].unreadable_dirs = walker.unreadable_dirs - before
                    walker.check_deadline()
                    categories[index].complete = True
                before = walker.unreadable_dirs
                unclassified.bytes, items = walker.walk(root_fd, root_info, 1)
                _add_items(unclassified, items, now)
                unclassified.unreadable_dirs = walker.unreadable_dirs - before
                unclassified.complete = True
            except _BudgetExceeded:
                result.reason = REASON_BUDGET
            except _WalkFailed:
                result.reason = REASON_WALK
        result.unreadable_dirs = walker.unreadable_dirs + sum(c.unreadable_paths for c in categories)
        try:
            usage = statvfs(root_fd)  # the filesystem actually walked, not the path read again
        except OSError:
            usage = None
    finally:
        for root in roots:
            if root.fd >= 0:
                os.close(root.fd)
        os.close(root_fd)
    for category in result.categories:
        if category.unreadable_paths or category.unreadable_dirs or category.state_root_paths:
            # Part of the category could not be walked, so its oldest item and over-limit bytes are unverified.
            category.oldest_item_mtime = None
            category.over_limit_bytes = None
        elif category.complete and category.retention_days is not None:
            category.over_limit_bytes = category.over_limit_bytes or 0.0  # a confirmed empty category: 0, not unknown
    if usage is None:
        result.reason = result.reason if result.reason != REASON_NONE else REASON_STATVFS
        return result
    result.size_bytes = int(usage.f_blocks * usage.f_frsize)
    result.used_bytes = int((usage.f_blocks - usage.f_bfree) * usage.f_frsize)
    if result.reason != REASON_NONE:
        return result
    unmeasured = round(result.used_bytes - result.measured_bytes())  # the whole bytes the summary publishes
    if shares_blocks:
        result.shared_excess_bytes = max(0, -unmeasured)
    if unmeasured < -TOLERANCE * result.used_bytes and not shares_blocks:
        result.reason = REASON_OVERCOUNT
    elif unmeasured > TOLERANCE * result.used_bytes:
        result.reason = REASON_UNMEASURED
    else:
        result.complete = True
    return result


def _add_items(category: CategoryResult, items: Iterable[list[float]], now: float) -> None:
    limit_s = None if category.retention_days is None else category.retention_days * 86400.0
    for size, newest in items:
        category.items += 1
        category.oldest_item_mtime = newest if category.oldest_item_mtime is None else min(
            category.oldest_item_mtime, newest)
        if limit_s is not None and now - newest > limit_s:
            category.over_limit_bytes = (category.over_limit_bytes or 0.0) + size


def run_census(
    settings: Settings,
    *,
    now: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    statvfs: Callable[[int], Any] | None = None,
) -> list[FilesystemResult]:
    """Measure every configured filesystem within the settings' time budget."""
    wall = time.time() if now is None else now
    deadline = clock() + settings.time_budget_s
    read_vfs = os.statvfs if statvfs is None else statvfs
    state_root_usage = (
        None if settings.state_root_prom is None or settings.state_root_max_age_s is None
        else _load_state_root_usage(settings.state_root_prom, now=wall, max_age_s=settings.state_root_max_age_s)
    )
    return [
        _census_filesystem(
            fs, deadline=deadline, now=wall, clock=clock, statvfs=read_vfs, state_root_usage=state_root_usage
        )
        for fs in settings.filesystems
    ]


# --------------------------------------------------------------------------------------------- output


def _category_summary(c: CategoryResult, used: int | None, now: float) -> dict[str, Any]:
    """One category; a partial walk's figures are null, the same as the textfile and the API leave them out."""
    figures = c.complete
    return {
        "category": c.name,
        **({"program": "lu_machinery.hygiene.tmp_sweep"} if c.name == "worker_scratch" else {}),
        "bytes": round(c.bytes) if figures else None,
        "share": round(c.bytes / used, 4) if figures and used else None,
        "items": c.items if figures else None,
        "oldest_item_age_s": (max(0, round(now - c.oldest_item_mtime))
                              if figures and c.oldest_item_mtime is not None else None),
        "retention_days": c.retention_days,
        "over_limit_bytes": round(c.over_limit_bytes) if figures and c.over_limit_bytes is not None else None,
        "missing_paths": c.missing_paths,
        "unreadable_paths": c.unreadable_paths,
        "unreadable_dirs": c.unreadable_dirs,
        "state_root_paths": c.state_root_paths,
        "complete": c.complete,
    }


def summary(settings: Settings, results: list[FilesystemResult], *, now: float, duration_s: float) -> dict[str, Any]:
    """The run as a path-free JSON document (names and numbers only)."""
    filesystems = []
    for fs in results:
        used = fs.used_bytes
        unmeasured = fs.unmeasured_bytes()
        filesystems.append({
            "filesystem": fs.name,
            "size_bytes": fs.size_bytes,
            "used_bytes": used,
            "unmeasured_bytes": None if unmeasured is None else round(unmeasured),
            "shared_excess_bytes": fs.shared_excess_bytes,
            "unmeasured_share": None if unmeasured is None or not used else round(unmeasured / used, 4),
            "unreadable_dirs": fs.unreadable_dirs,
            "complete": fs.complete,
            "incomplete_reason": None if fs.complete else fs.reason,
            "categories": [_category_summary(c, used, now) for c in fs.categories],
        })
    return {"schema": SUMMARY_SCHEMA, "server": settings.server, "observed_at": now,
            "duration_s": round(duration_s, 3), "tolerance": TOLERANCE, "filesystems": filesystems}


def render_prometheus(document: dict[str, Any]) -> str:
    """The summary as Prometheus textfile exposition; an unknown figure is omitted, never 0."""
    registry = CollectorRegistry()
    fs_labels = ["server", "filesystem"]
    cat_labels = ["server", "filesystem", "category"]

    def gauge(name: str, text: str, labels: list[str]) -> Gauge:
        return Gauge(name, text, labels, registry=registry)

    cat_bytes = gauge("lu_disk_census_category_bytes", "Bytes a category holds (unclassified included).", cat_labels)
    cat_items = gauge("lu_disk_census_category_items", "Items (entries at the category's item depth).", cat_labels)
    cat_age = gauge("lu_disk_census_category_oldest_item_age_seconds",
                    "Age of the category's oldest item by its newest modification time.", cat_labels)
    cat_retention = gauge("lu_disk_census_category_retention_seconds", "The category's retention limit.", cat_labels)
    cat_over = gauge("lu_disk_census_category_over_limit_bytes",
                     "Bytes in items older than the retention limit; omitted without a limit.", cat_labels)
    cat_complete = gauge("lu_disk_census_category_complete", "1 when every walk of the category finished.", cat_labels)
    fs_size = gauge("lu_disk_census_filesystem_size_bytes", "Filesystem size (df).", fs_labels)
    fs_used = gauge("lu_disk_census_filesystem_used_bytes", "Filesystem used bytes (df).", fs_labels)
    fs_unmeasured = gauge("lu_disk_census_filesystem_unmeasured_bytes",
                          "Used bytes no walk could attribute (unreadable, metadata, open deleted files).", fs_labels)
    fs_shared = gauge("lu_disk_census_filesystem_shared_excess_bytes",
                      "Bytes counted more than once in copies that share blocks, at least: categories minus used. "
                      "Omitted where files cannot share blocks.", fs_labels)
    fs_unreadable = gauge("lu_disk_census_filesystem_unreadable_dirs", "Directories the census could not list.",
                          fs_labels)
    fs_complete = gauge("lu_disk_census_filesystem_complete",
                        "1 when categories plus unclassified reach used bytes within the tolerance "
                        "(or pass them where files can share blocks).",
                        [*fs_labels, "reason"])
    duration = gauge("lu_disk_census_run_duration_seconds", "Duration of the last census run.", ["server"])
    last_run = gauge("lu_disk_census_last_run_timestamp_seconds", "Unix time of the last census run.", ["server"])
    server = document["server"]
    duration.labels(server=server).set(document["duration_s"])
    last_run.labels(server=server).set(int(document["observed_at"]))
    for fs in document["filesystems"]:
        fs_key = {"server": server, "filesystem": fs["filesystem"]}
        for metric, field_name in ((fs_size, "size_bytes"), (fs_used, "used_bytes"),
                                   (fs_unmeasured, "unmeasured_bytes"), (fs_shared, "shared_excess_bytes")):
            if fs[field_name] is not None:
                metric.labels(**fs_key).set(fs[field_name])
        fs_unreadable.labels(**fs_key).set(fs["unreadable_dirs"])
        fs_complete.labels(**fs_key, reason=fs["incomplete_reason"] or REASON_NONE).set(1 if fs["complete"] else 0)
        for cat in fs["categories"]:
            key = {**fs_key, "category": cat["category"]}
            cat_complete.labels(**key).set(1 if cat["complete"] else 0)
            if not cat["complete"]:
                continue  # a partial walk's bytes would read as a real drop
            cat_bytes.labels(**key).set(cat["bytes"])
            cat_items.labels(**key).set(cat["items"])
            if cat["oldest_item_age_s"] is not None:
                cat_age.labels(**key).set(cat["oldest_item_age_s"])
            if cat["retention_days"] is not None:
                cat_retention.labels(**key).set(cat["retention_days"] * 86400)
            if cat["over_limit_bytes"] is not None:
                cat_over.labels(**key).set(cat["over_limit_bytes"])
    return generate_latest(registry).decode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure disk use by category on this server and write a Prometheus textfile. Deletes nothing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Settings: --settings, else ${SETTINGS_ENV}, else $XDG_CONFIG_HOME/machinery/{SETTINGS_NAME}\n"
            f"(schema {SETTINGS_SCHEMA}; host configuration, never committed).\n"
            "Examples:\n  <python> -m lu_machinery.hygiene.disk_census\n"
            "  <python> -m lu_machinery.hygiene.disk_census --json --no-write\n"
            "Outputs: the settings' prom_out textfile (atomic); --json prints the path-free summary.\n"
            "Exit codes: 0 census complete, 1 census written but incomplete, 2 settings or output error.\n"
            "Related: GET /api/ops/v1/disk, docs: issue #2302."
        ),
    )
    parser.add_argument("--settings", type=Path, default=None, help="Settings file (default: see below).")
    parser.add_argument("--json", action="store_true", help="Print the path-free JSON summary to stdout.")
    parser.add_argument("--no-write", action="store_true", help="Do not write the Prometheus textfile.")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.settings or default_settings_path())
    except SettingsError as exc:
        print(f"disk-census: settings_invalid: {exc}", file=sys.stderr)
        return 2
    started = time.monotonic()
    now = time.time()
    results = run_census(settings, now=now)
    document = summary(settings, results, now=now, duration_s=time.monotonic() - started)
    if not args.no_write:
        try:
            write_atomic_text(Path(settings.prom_out), render_prometheus(document), mode=0o644)
        except (CliHealthConfigError, OSError) as exc:
            print(f"disk-census: output_failed: {type(exc).__name__}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
    return 0 if all(fs.complete for fs in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
