"""Numeric host-to-slot contract. Stdlib only, also loaded by path under -I.

The dispatcher is the only publisher. Readers and publisher hold the same
pool.lock through publication of their respective claims. A bound reader
sees this one inode read-only, so updates must never replace it. A torn
write cannot authorize growth. The debit persists for this boot and pair
of kernel objects. Every growth decision requires fresh live counters.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import stat
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

NAME = "memory.v1"
RESIDENT = 2
MAX_SLOTS = 8
UNLIMITED = (1 << 63) - 1  # both cgroup limits explicitly set to max
MAX_AGE_NS = 60 * 1_000_000_000
CGROUP_ROOT = Path("/sys/fs/cgroup")
# Outside the masked host binding. No environment override or worker-writable parent.
DRAIN_PROOF = Path("/etc/machinery-test-slots.v1")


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


def published(pool: Path) -> bool:
    """Distinguish a legacy skipped check from loss of an established budget."""
    try:
        with authority(pool) as fd:
            return bool(os.fstat(fd).st_size)
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def authority(pool: Path, *, create: bool = False, publish: bool = False) -> Iterator[int]:
    flags = os.O_RDWR | os.O_CREAT if create or publish else os.O_RDONLY
    fd = os.open(pool / NAME, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError("unsafe test memory authority")
        # Launcher validation and advisory probes run outside pool.lock.
        # This leaf lock only protects the in-place read/write, never a
        # capacity decision. No caller takes pool.lock while holding it.
        mode = fcntl.LOCK_EX if publish else fcntl.LOCK_SH
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(remaining, 0.01))
        yield fd
    finally:
        os.close(fd)


class Capacity(NamedTuple):
    sampled_ns: int
    published_ns: int
    boot: int
    mutex_dev: int
    mutex_ino: int
    slice_dev: int
    slice_ino: int
    size: int
    charge: int
    workers: int
    ceiling: int
    headroom: int


def _boot() -> int:
    """Opaque generation tag. Do not copy a host identifier into the pool."""
    raw = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if len(raw) != 36 or len(bytes.fromhex(raw.replace("-", ""))) != 16:
        raise ValueError("invalid boot generation")
    return int.from_bytes(hashlib.sha256(raw.encode("ascii")).digest()[:8])


def drain_challenge(pool: Path, directory: Path, size: int) -> bytes:
    """Bind to the exact accounting code, including byte-identical copies, and one host generation."""
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256(f"test-slots.v1 {_boot()} {size}".encode("ascii"))
    for path in (pool / "pool.lock", directory):
        info = path.stat()
        digest.update(f" {info.st_dev}:{info.st_ino}".encode("ascii"))
    for relative in ("common/admission_memory.py", "common/test_slots.py",
                     "dispatcher/host_admission.py", "orchestration/dispatch_admission.py"):
        digest.update(hashlib.sha256((root / relative).read_bytes()).digest())
    return digest.hexdigest().encode("ascii")


def admission_id(lock: Path) -> bytes:
    """Only the dispatcher checks this digest. A test never needs access to the store."""
    info = lock.stat()
    return hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode("ascii")).hexdigest().encode("ascii")


def generation(pool: Path, directory: Path, size: int, *, expected: bytes | None = None,
               admission_lock: Path | None = None) -> int | None:
    """The opaque boot field also fences pre-transition debits and earlier activations.

    The fixed system directory and its file have the same owner even when a
    launcher maps the host's root to the overflow uid. No access means no growth.
    """
    try:
        fd = os.open(DRAIN_PROOF, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            parent = DRAIN_PROOF.parent.lstat()
            if (not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o022
                    or not stat.S_ISREG(info.st_mode) or info.st_uid != parent.st_uid
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o444):
                return None
            data = os.pread(fd, 164, 0)
        finally:
            os.close(fd)
        if (not re.fullmatch(rb"[0-9a-f]{64} [0-9a-f]{64} [0-9a-f]{32}\n", data)
                or (expected is not None and data != expected)):
            return None
    except (OSError, ValueError):
        return None
    try:
        matches = data[:64] == drain_challenge(pool, directory, size)
    except (OSError, ValueError):
        matches = False
    if admission_lock is not None and published(pool):
        # Only the owning store and pool size may retire a stale generation.
        if data.split()[1] != admission_id(admission_lock):
            raise RuntimeError("test slot transition changed during admission")
        if not matches:
            try:
                read(pool, size)  # validate the published size under the pool mutex
            except ValueError as exc:
                raise RuntimeError("test slot transition changed during admission") from exc
    if not matches:
        return None
    # Restoring either file from a previous rollout must not resurrect its debit.
    # A missing established debit is a read error, not a legacy pool.
    debit = (pool / NAME).lstat()
    identity = f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns} {debit.st_dev}:{debit.st_ino}".encode("ascii")
    return int.from_bytes(hashlib.sha256(data + identity).digest()[:8])


def withdraw(pool: Path) -> None:
    """Invalidate even pre-gate projections without replacing a mounted inode."""
    if published(pool):
        with authority(pool, publish=True) as fd:
            os.ftruncate(fd, 0)


def read(pool: Path, size: int) -> Capacity:
    with authority(pool) as fd:
        return _decode(pool, size, os.pread(fd, 513, 0))


def _decode(pool: Path, size: int, data: bytes) -> Capacity:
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


def current(pool: Path, directory: Path, size: int, *, admission_lock: Path | None = None) -> Capacity | None:
    """Require both the live attestation and its first locked publication."""
    epoch = generation(pool, directory, size, admission_lock=admission_lock)
    if epoch is None:
        return None
    with authority(pool) as fd:
        data = os.pread(fd, 513, 0)
        if not data:
            return None
    value = _decode(pool, size, data)
    group = directory.stat()
    if value.boot != epoch or (value.slice_dev, value.slice_ino) != (group.st_dev, group.st_ino):
        return None
    return value


def publish(pool: Path, directory: Path, *, sampled_ns: int, size: int, charge: int, workers: int, ceiling: int,
            headroom: int = 0, expected: bytes | None = None) -> None:
    with authority(pool, publish=True) as fd:
        epoch = generation(pool, directory, size, expected=expected)
        if epoch is None or (expected is None and _decode(pool, size, os.pread(fd, 513, 0)).boot != epoch):
            raise ValueError("unverified test slot transition")
        mutex = (pool / "pool.lock").stat(follow_symlinks=False)
        group = directory.stat()
        value = Capacity(sampled_ns, time.monotonic_ns(), epoch, mutex.st_dev, mutex.st_ino, group.st_dev, group.st_ino,
                         size, charge, workers, max(0, ceiling), headroom)
        data = (" ".join(map(str, value)) + "\n").encode("ascii")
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
        directory = pool_cgroup(env)
        value = current(pool, directory, size)
        if value is None:
            return False
        # A stale sample at publication cannot establish a debit. An older
        # valid publication remains an upper bound because every new local
        # start must pre-debit here before its hold is visible.
        if (value.published_ns > time.monotonic_ns()
                or not 0 <= value.published_ns - value.sampled_ns <= MAX_AGE_NS):
            return False
        high = (directory / "memory.high").read_text(encoding="ascii").strip()
        if high == "max":
            high = (directory / "memory.max").read_text(encoding="ascii").strip()
        raw = (directory / "memory.current").read_text(encoding="ascii").strip()
        cache = file_cache_bytes(directory)
        if cache is None or not raw.isdigit() or cache > int(raw) or not (high.isdigit() or high == "max"):
            return False
        committed = int(raw) - cache + value.workers + total * value.charge + value.headroom
        return committed <= (value.ceiling if high == "max" else min(value.ceiling, int(high)))
    except (ValueError, OSError):
        return False
