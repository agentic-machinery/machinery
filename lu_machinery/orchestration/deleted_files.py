"""Read-only local deleted-file accounting for a disk watermark crossing."""

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

_GIB = 1024**3


def _references(pid: Path) -> Iterator[Path]:
    yield from (pid / "fd").iterdir()
    with (pid / "maps").open("rb") as maps:
        for line in maps:
            if line.endswith(b" (deleted)\n"):
                yield pid / "map_files" / line.split(maxsplit=1)[0].decode("ascii")


def _task(pid: Path) -> str:
    try:
        env = (pid / "environ").read_bytes()
    except OSError:
        return "unknown"
    match = re.search(rb"(?:^|\0)LEARN_UKRAINIAN_DISPATCH_TASK_ID=([A-Za-z0-9_.-]{1,128})\0", env)
    return match[1].decode("ascii") if match else "unknown"


def scan(device: int, proc: Path) -> str:
    uptime = float((proc / "uptime").read_text().split()[0])
    ticks = os.sysconf("SC_CLK_TCK")
    files: dict[int, int] = {}
    holders = []
    unknown = set()
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        held: dict[int, int] = {}
        try:
            fields = (pid / "stat").read_bytes().rsplit(b")", 1)[1].split()
            age = max(0, int(uptime - int(fields[19]) / ticks))
            for ref in _references(pid):
                try:
                    info = ref.stat()
                except FileNotFoundError:
                    continue  # closed or unmapped during the walk
                except OSError:
                    unknown.add(pid)
                    continue
                if info.st_dev == device and not info.st_nlink:
                    held[info.st_ino] = info.st_blocks * 512
        except (OSError, ValueError, IndexError):
            unknown.add(pid)
        files.update(held)
        if (size := sum(held.values())) >= 1_000_000_000:
            holders.append((size, pid, age))
    total = f"{sum(files.values()) / _GIB:.1f} GiB total" if files or not unknown else "total unknown"
    rows = [f"Deleted files: {total} (shared files counted once), unknown processes: {len(unknown)}"]
    for size, pid, age in sorted(holders, reverse=True)[:3]:
        rows.append(f"- PID {pid.name} holds {size / _GIB:.1f} GiB, age {age}s, task {_task(pid)}")
    return "\n".join(rows)


def report(disk: Path) -> str:
    # A blocked procfs read must never hold up delivery. Only the private scanner has a timeout.
    try:
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [sys.executable, "-I", "-B", __file__, str(disk)], capture_output=True, timeout=18, check=True
        )
        return result.stdout.decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "Deleted files: unknown (scan unavailable or timed out)"


if __name__ == "__main__":
    print(scan(os.stat(sys.argv[1]).st_dev, Path("/proc")))
