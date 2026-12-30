"""Shared ``lu.slice`` pool headroom from cgroup v2 counters (#9975).

``lu.slice`` is the capped memory pool that drivers and dispatch workers share
(``packaging/systemd/lu.slice``, #9624; its limits are set per deployment in
a drop-in and read here from the live cgroup). ``lu-dispatch.slice`` lies inside
it, holds every dispatched worker and has a lower limit of its own. Either can be
full while the other has room, so a new worker must fit under both (#2960).

Raw ``memory.current`` counts page cache, which the kernel reclaims before it
throttles at ``memory.high``; on an idle host that overstates use
considerably. Use here is non-reclaimable: ``memory.current`` minus ``active_file`` and
``inactive_file`` from ``memory.stat``. Shared memory (tmpfs, shm) sits on the
anon LRU lists, so it stays counted.

A new worker fits when each group's non-reclaimable use plus a per-worker
reserve stays at or below its ``memory.high`` (``memory.max`` when ``high`` is
the literal ``max``, i.e. unset). Missing, unreadable or malformed files of the
pool (CI, macOS, a host without the pool, a garbled limit) skip the check with a
reason instead of falling back to a looser limit; nothing here raises on a
missing file.

The inner group counts as follows. With both limits ``max``, or without memory
files (systemd removes an idle slice), it sets no limit and the pool alone
decides. Files that exist but cannot be read or parsed refuse the worker: a limit
is there and nothing shows that the worker fits under it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from lu_machinery.common.admission_memory import file_cache_bytes, pool_cgroup
from lu_machinery.orchestration.dispatch_isolation import SLICE_UNIT

CGROUP_ROOT = Path("/sys/fs/cgroup")
POOL_SLICE = "lu.slice"
# Same override name as scripts/ops/lu_slice_apply.sh.
ENV_LU_SLICE_CGROUP = "LU_SLICE_CGROUP"

_GIB = 1024**3


@dataclass(frozen=True)
class SliceMemory:
    """One sample of a slice's cgroup memory counters, in bytes."""

    current: int
    file_cache: int
    high: int | None
    max: int | None

    @property
    def nonreclaimable(self) -> int:
        return max(self.current - self.file_cache, 0)

    @property
    def limit(self) -> int | None:
        """``memory.high``, or ``memory.max`` when ``high`` is unset; ``None`` when uncapped."""
        return self.high if self.high is not None else self.max

    @property
    def limit_name(self) -> str:
        return "MemoryHigh" if self.high is not None else "MemoryMax"


@dataclass(frozen=True)
class PoolCheck:
    """Whether one more worker of ``reserve_bytes`` fits under the limits of the pool and of the workers' own slice."""

    reserve_bytes: int
    memory: SliceMemory | None = None
    skipped: str | None = None
    # ``lu-dispatch.slice`` inside the pool: its sample, or why its files could not be read. Both ``None``: no such group.
    dispatch: SliceMemory | None = None
    dispatch_error: str | None = None

    @property
    def binding(self) -> tuple[str, SliceMemory] | None:
        """The group with the least room and its sample; the pool when neither has a limit, ``None`` when unmeasured.

        Every worker adds the same bytes to both groups, so what fits here fits in the other one too.
        """
        if self.memory is None:
            return None
        groups = [(POOL_SLICE, self.memory)]
        if self.dispatch is not None:
            groups.append((SLICE_UNIT, self.dispatch))
        limited = [(memory.limit - memory.nonreclaimable, name, memory) for name, memory in groups
                   if memory.limit is not None]
        if not limited:
            return groups[0]
        _room, name, memory = min(limited, key=lambda group: group[0])
        return name, memory

    @property
    def headroom_bytes(self) -> int | None:
        memory = self.binding[1] if self.binding is not None else None
        return None if memory is None or memory.limit is None else memory.limit - memory.nonreclaimable

    @property
    def fits(self) -> bool:
        headroom = self.headroom_bytes
        return self.dispatch_error is None and (headroom is None or self.reserve_bytes <= headroom)

    def clause(self) -> str:
        """Measured use of each group against its limit, for an admission line."""
        if self.memory is None:
            return f"{POOL_SLICE} pool check skipped ({self.skipped or 'no sample'})"
        used = self.memory.nonreclaimable / _GIB
        cache = self.memory.file_cache / _GIB
        limit = self.memory.limit
        if limit is None:
            text = f"{POOL_SLICE} {used:.1f} GiB non-cache (+{cache:.1f} GiB file cache, no limit)"
        else:
            text = (
                f"{POOL_SLICE} {used:.1f}/{limit / _GIB:.1f} GiB non-cache "
                f"(+{cache:.1f} GiB file cache; worker reserve {self.reserve_bytes / _GIB:g} GiB)"
            )
        if self.dispatch is not None and self.dispatch.limit is not None:
            text += f", {SLICE_UNIT} {self.dispatch.nonreclaimable / _GIB:.1f}/{self.dispatch.limit / _GIB:.1f} GiB non-cache"
        return text

    def failure(self) -> str:
        """Refusal text with group, value and threshold; meaningful only when not :attr:`fits`."""
        if self.dispatch_error is not None:
            return f"{SLICE_UNIT} memory use and limit cannot be read ({self.dispatch_error})"
        name, memory = self.binding or (POOL_SLICE, None)
        if memory is None or memory.limit is None:
            return f"{POOL_SLICE} pool headroom unknown"
        return (
            f"{name} non-cache use {memory.nonreclaimable / _GIB:.1f} GiB plus a "
            f"{self.reserve_bytes / _GIB:g} GiB worker reserve exceeds {memory.limit_name} "
            f"{memory.limit / _GIB:.1f} GiB"
        )


def default_pool_cgroup(environ: Mapping[str, str] | None = None) -> Path:
    """This user's ``lu.slice`` cgroup directory, or ``$LU_SLICE_CGROUP``."""
    env = os.environ if environ is None else environ
    return pool_cgroup(env, root=CGROUP_ROOT)


def cgroup_dir(control_group: str | None) -> Path | None:
    """Directory for a systemd ``ControlGroup`` value; ``None`` when absent or unsafe."""
    if not control_group or not control_group.startswith("/") or ".." in control_group.split("/"):
        return None
    return CGROUP_ROOT / control_group.lstrip("/")


def _read_limit(path: Path, slice_name: str) -> int | None | str:
    """A ``memory.high``/``memory.max`` value in bytes, ``None`` for the literal ``max``.

    Anything else (missing, unreadable, not a number) is a reason string, so a
    garbled ``memory.high`` skips the check rather than silently falling back
    to the looser ``memory.max`` (#9975 review).
    """
    try:
        raw = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        return f"{slice_name} {path.name} unavailable: {detail}"
    if raw == "max":
        return None
    try:
        value = int(raw)
    except ValueError:
        return f"{slice_name} {path.name} is neither a number nor 'max'"
    if value < 0:
        return f"{slice_name} {path.name} is negative"
    return value


def read_slice_memory(directory: Path) -> SliceMemory | str:
    """Sample a slice's counters, or a reason string when they cannot be read."""
    name = directory.name or str(directory)
    try:
        raw = (directory / "memory.current").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        return f"{name} memory.current unavailable: {type(exc).__name__}"
    try:
        current = int(raw)
    except ValueError:
        return f"{name} memory.current is not a number"
    if current < 0:
        return f"{name} memory.current is negative"
    cache = file_cache_bytes(directory)
    if cache is None:
        return f"{name} memory.stat has no active_file/inactive_file"
    high = _read_limit(directory / "memory.high", name)
    if isinstance(high, str):
        return high
    maximum = _read_limit(directory / "memory.max", name)
    if isinstance(maximum, str):
        return maximum
    return SliceMemory(current=current, file_cache=cache, high=high, max=maximum)


def _read_dispatch_memory(pool: Path) -> SliceMemory | str | None:
    """The workers' own slice inside ``pool``; ``None`` when it has no memory files, also when it just went away."""
    directory = pool / SLICE_UNIT
    sample = read_slice_memory(directory)
    if isinstance(sample, str):
        try:
            (directory / "memory.current").lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            pass
    return sample


def check_pool(reserve_bytes: int, directory: Path | None = None) -> PoolCheck:
    """Whether one more worker of ``reserve_bytes`` fits now under every limit above it. Never raises on missing files."""
    pool = directory if directory is not None else default_pool_cgroup()
    sample = read_slice_memory(pool)
    if isinstance(sample, str):
        return PoolCheck(reserve_bytes=reserve_bytes, skipped=sample)
    inner = _read_dispatch_memory(pool)
    if isinstance(inner, str):
        return PoolCheck(reserve_bytes=reserve_bytes, memory=sample, dispatch_error=inner)
    return PoolCheck(reserve_bytes=reserve_bytes, memory=sample, dispatch=inner)
