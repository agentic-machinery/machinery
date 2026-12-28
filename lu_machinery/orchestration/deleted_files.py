import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

_GIB = 1024**3  # not-a-parameter: bytes per GiB


def _references(pid: Path) -> Iterator[tuple[Path, bytes | None]]:
    yield from ((fd, None) for fd in (pid / "fd").iterdir())
    for line in (pid / "maps").read_bytes().splitlines():
        if line.endswith(b" (deleted)"):
            yield pid / "map_files" / line.split(maxsplit=1)[0].decode("ascii"), line


def _task(pid: Path) -> str:
    try:
        env = (pid / "environ").read_bytes()
    except OSError:
        return "unknown"
    match = re.search(rb"(?:^|\0)LEARN_UKRAINIAN_DISPATCH_TASK_ID=([A-Za-z0-9_.-]{1,128})\0", env)
    return match[1].decode("ascii") if match else "unknown"


def _mapped_bytes(ranges: set[tuple[int, int]]) -> int:
    # Count distinct file offsets, including when several processes map the same pages.
    total = end = 0
    for start, stop in sorted(ranges):
        total += max(0, stop - max(start, end))
        end = max(stop, end)
    return total


def scan(device: int, proc: Path) -> str:
    uptime = float((proc / "uptime").read_text().split()[0])
    files: dict[int, int] = {}
    mapped: dict[int, set[tuple[int, int]]] = {}
    holders, unknown = [], set()
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        held: set[int] = set()
        age = 0
        try:
            fields = (pid / "stat").read_bytes().rsplit(b")", 1)[1].split()
            age = max(0, int(uptime - int(fields[19]) / os.sysconf("SC_CLK_TCK")))
            for ref, line in _references(pid):
                try:
                    info = ref.stat()
                except OSError:
                    unknown.add(pid)
                    if line is None:
                        continue
                    bounds, _, offset, dev, inode = line.split(maxsplit=5)[:5]
                    if os.makedev(*(int(part, 16) for part in dev.split(b":"))) != device or not int(inode):
                        continue
                    start, stop = (int(part, 16) for part in bounds.split(b"-"))
                    pos = int(offset, 16)
                    held.add(int(inode))
                    mapped.setdefault(int(inode), set()).add((pos, pos + stop - start))
                    continue
                if info.st_dev == device and not info.st_nlink:
                    held.add(info.st_ino)
                    files[info.st_ino] = info.st_blocks * 512
        except (OSError, ValueError, IndexError):
            unknown.add(pid)
        holders.append((held, pid, age))
    sizes = {**{ino: _mapped_bytes(ranges) for ino, ranges in mapped.items()}, **files}
    ranked = sorted(((sum(sizes[i] for i in held), pid, age) for held, pid, age in holders), reverse=True)
    total = f"{sum(sizes.values()) / _GIB:.1f} GiB total" if sizes or not unknown else "total unknown"
    rows = [f"Deleted files: {total} (allocated or mapped bytes, shared files counted once), unknown processes: {len(unknown)}"]
    for size, pid, age in ranked[:3]:
        if size >= 1_000_000_000:  # not-a-parameter: AC-2 reports holders from one decimal GB
            rows.append(f"- PID {pid.name} holds {size / _GIB:.1f} GiB, age {age}s, task {_task(pid)}")
    return "\n".join(rows)


def report(disk: Callable[[], Path]) -> str:
    try:
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [sys.executable, "-I", "-B", __file__, str(disk())], capture_output=True, check=True,
            timeout=18,  # not-a-parameter: AC-4 reserves two seconds for startup and cleanup
        )
        return result.stdout.decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "Deleted files: unknown (scan unavailable or timed out)"


if __name__ == "__main__":
    print(scan(os.stat(sys.argv[1]).st_dev, Path("/proc")))
