"""Numeric host-to-slot contract. Stdlib only, also loaded by path under -I.

The dispatcher is the only publisher. Readers and publisher hold the same
pool.lock through publication of their respective claims. A bound reader
sees this one inode read-only, so updates must never replace it. A torn
write cannot authorize growth. Age limits new claims, never live locks.
"""

from __future__ import annotations

import contextlib
import os
import stat
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

NAME = "memory.v1"
RESIDENT = 2
MAX_SLOTS = 8
MAX_AGE_NS = 60 * 1_000_000_000
CGROUP_ROOT = Path("/sys/fs/cgroup")


def pool_cgroup(env: Mapping[str, str], *, root: Path = CGROUP_ROOT) -> Path:
    override = env.get("LU_SLICE_CGROUP", "").strip()
    uid = os.getuid()
    return Path(override) if override else root / f"user.slice/user-{uid}.slice/user@{uid}.service/lu.slice"


def managed(pool: Path, env: Mapping[str, str]) -> bool:
    """Standalone pools without a shared slice keep the CPU-only governor."""
    if env.get("LU_SLICE_CGROUP", "").strip():
        return True  # a configured slice that disappeared is not standalone
    for path in (pool / NAME, pool_cgroup(env)):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return True
    return False


@contextlib.contextmanager
def authority(pool: Path, *, publish: bool = False) -> Iterator[int]:
    flags = os.O_RDWR | os.O_CREAT if publish else os.O_RDONLY
    fd = os.open(pool / NAME, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError("unsafe test memory authority")
        yield fd
    finally:
        os.close(fd)


class Capacity(NamedTuple):
    sampled_ns: int
    mutex_dev: int
    mutex_ino: int
    slice_dev: int
    slice_ino: int
    size: int
    charge: int
    workers: int
    ceiling: int
    headroom: int


def read(pool: Path, size: int) -> Capacity:
    with authority(pool) as fd:
        data = os.pread(fd, 513, 0)
    fields = data.removesuffix(b"\n").split(b" ")
    if (len(data) > 512 or not data.endswith(b"\n") or len(fields) != len(Capacity._fields)
            or not all(field.isdigit() and len(field) <= 20 for field in fields)):
        raise ValueError("invalid test memory authority")
    value = Capacity(*map(int, fields))
    mutex = (pool / "pool.lock").stat(follow_symlinks=False)
    if ((value.mutex_dev, value.mutex_ino) != (mutex.st_dev, mutex.st_ino)
            or value.size != size or not 1 <= size <= MAX_SLOTS or value.charge <= 0):
        raise ValueError("mismatched test memory authority")
    return value


def publish(pool: Path, directory: Path, *, sampled_ns: int, size: int, charge: int, workers: int, ceiling: int, headroom: int = 0) -> None:
    mutex = (pool / "pool.lock").stat(follow_symlinks=False)
    group = directory.stat()
    value = Capacity(sampled_ns, mutex.st_dev, mutex.st_ino, group.st_dev, group.st_ino,
                     size, charge, workers, max(0, ceiling), headroom)
    data = (" ".join(map(str, value)) + "\n").encode("ascii")
    with authority(pool, publish=True) as fd:
        os.ftruncate(fd, 0)
        if os.pwrite(fd, data, 0) != len(data):
            raise OSError("short test memory publication")


def file_cache_bytes(directory: Path) -> int | None:
    """The two reclaimable LRU counters, each exactly once."""
    try:
        lines = (directory / "memory.stat").read_text(encoding="ascii").splitlines()
        stats: dict[str, int] = {}
        for line in lines:
            fields = line.split()
            if fields and fields[0] in {"active_file", "inactive_file"}:
                if len(fields) != 2 or not fields[1].isdigit() or fields[0] in stats:
                    return None
                stats[fields[0]] = int(fields[1])
    except (OSError, ValueError):
        return None
    return sum(stats.values()) if len(stats) == 2 else None


def fits(pool: Path, env: Mapping[str, str], size: int, total: int) -> bool:
    """The resident slots are already paid for. Extra claims take no worker-use credit."""
    if total <= RESIDENT:
        return True
    try:
        value = read(pool, size)
        directory = pool_cgroup(env)
        group = directory.stat()
        if (value.slice_dev, value.slice_ino) != (group.st_dev, group.st_ino):
            return False
        high = (directory / "memory.high").read_text(encoding="ascii").strip()
        if high == "max":
            high = (directory / "memory.max").read_text(encoding="ascii").strip()
        raw = (directory / "memory.current").read_text(encoding="ascii").strip()
        cache = file_cache_bytes(directory)
        if cache is None or not raw.isdigit() or cache > int(raw) or not high.isdigit():
            return False
        return (
            0 <= time.monotonic_ns() - value.sampled_ns <= MAX_AGE_NS
            and int(raw) - cache + value.workers + total * value.charge + value.headroom <= min(value.ceiling, int(high))
        )
    except (ValueError, OSError):
        return False
