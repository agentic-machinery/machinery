"""Live plain-text worker limits block prepended at launch time (AC-02)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path

HEADER = "Runtime limits (live at start):"
TOOLS = ("python", "pytest", "ruff", "node", "npm", "docker", "podman", "kubectl", "gh")
DEFAULT_CGROUP_MOUNT, DEFAULT_PROC_CGROUP, DEFAULT_MOUNTINFO = Path("/sys/fs/cgroup"), Path("/proc/self/cgroup"), Path("/proc/self/mountinfo")
_KIB, _MIB, _GIB = 1024, 1024 * 1024, 1024 * 1024 * 1024  # not-a-parameter: binary units
_OCTAL = re.compile(r"\\([0-7]{3})")


def _fmt_exact(n: int) -> str:
    return f"{n // _MIB} MiB" if n == 0 or n % _MIB == 0 else (f"{n // _KIB} KiB" if n % _KIB == 0 else f"{n} B")


def own_cgroup_path(*, cgroup_mount: Path | None = None, proc_cgroup: Path | None = None) -> Path | None:
    mount, proc = cgroup_mount or DEFAULT_CGROUP_MOUNT, proc_cgroup or DEFAULT_PROC_CGROUP
    try:
        paths = [ln[3:] for ln in proc.read_text(encoding="utf-8").splitlines() if ln.startswith("0::")]
    except (OSError, UnicodeError):
        return None
    if len(paths) != 1 or not paths[0].startswith("/") or ".." in paths[0].split("/"):
        return None
    return mount / paths[0].lstrip("/") if paths[0] != "/" else mount


def _disk(path: Path | str | None, mountinfo: Path) -> str:
    if not path:
        return "unknown"
    try:
        st = os.statvfs(path)
        avail = st.f_bavail * st.f_frsize
    except (OSError, ValueError, TypeError):
        return "unknown"
    fs, best = "unknown", -1
    try:
        target = os.path.realpath(path)
        for line in mountinfo.read_text(encoding="utf-8").splitlines():
            head, sep, tail = line.partition(" - ")
            hp, tp = head.split(), tail.split()
            if sep and len(hp) >= 6 and len(tp) >= 3:
                mp = _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), hp[4]).rstrip("/") or "/"
                if (mp == "/" or target == mp or target.startswith(mp + "/")) and len(mp) >= best:
                    best, fs = len(mp), tp[0]
    except (OSError, UnicodeError):
        fs = "unknown"
    return f"{avail / _GIB:.1f} GiB free ({fs})" if avail >= _GIB else f"{_fmt_exact(avail)} free ({fs})"


def _entry_denied(entry: str) -> bool:
    try:
        return stat.S_ISDIR(os.stat(entry).st_mode) and not os.access(entry, os.X_OK)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def format_limits(worktree: Path | str | None = None, env: Mapping[str, str] | None = None, *, tmp_dir: Path | str | None = None, cgroup_mount: Path | None = None, proc_cgroup: Path | None = None, mountinfo: Path | None = None) -> str:
    """Build a 6-line live limits block; never raises."""
    mem, cpus, tools = "unknown scope limit, unknown free now", "unknown", "unknown"
    try:
        cg = own_cgroup_path(cgroup_mount=cgroup_mount, proc_cgroup=proc_cgroup)
        if cg is not None:
            try:
                raw_max = (cg / "memory.max").read_text(encoding="ascii").strip()
                if raw_max.isdecimal():
                    cap = int(raw_max)
                    try:
                        raw_cur = (cg / "memory.current").read_text(encoding="ascii").strip()
                        free = _fmt_exact(max(0, cap - int(raw_cur))) if raw_cur.isdecimal() else "unknown"
                    except (OSError, UnicodeError):
                        free = "unknown"
                    mem = f"{_fmt_exact(cap)} scope limit, {free} free now"
            except (OSError, UnicodeError):
                pass
            try:
                parts = (cg / "cpu.max").read_text(encoding="ascii").strip().split()
                valid = len(parts) == 2 and parts[1].isdecimal() and int(parts[1]) > 0
                cpu_ok = valid and (parts[0] == "max" or (parts[0].isdecimal() and int(parts[0]) > 0))
                quota = int(parts[0]) / int(parts[1]) if cpu_ok and parts[0] != "max" else None
            except FileNotFoundError:
                cpu_ok, quota = True, None
            except (OSError, UnicodeError):
                cpu_ok, quota = False, None
            if cpu_ok:
                try:
                    aff: int | None = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
                    eff = min(float(aff), quota) if aff and quota else (quota or (float(aff) if aff else None))
                    if eff:
                        cpus = str(int(eff)) if eff.is_integer() else f"{eff:.2f}".rstrip("0").rstrip(".")
                except OSError:
                    cpus = "unknown"
        path_str = env["PATH"] if env is not None and "PATH" in env else os.environ.get("PATH", "")
        try:
            if not any(_entry_denied(e) for e in path_str.split(os.pathsep) if e):
                tools = ", ".join(name for name in TOOLS if shutil.which(name, path=path_str) is not None) or "none"
        except (OSError, ValueError, TypeError):
            tools = "unknown"
        mi, src = mountinfo or DEFAULT_MOUNTINFO, env or {}
        tmp = tmp_dir or src.get("TMPDIR") or src.get("LU_TASK_SCRATCH") or os.environ.get("TMPDIR") or os.environ.get("LU_TASK_SCRATCH") or tempfile.gettempdir()
        return "\n".join((HEADER, f"- Memory: {mem}", f"- Processors: {cpus}", f"- Worktree disk: {_disk(worktree, mi)}", f"- Temp disk: {_disk(tmp, mi)}", f"- Tools: {tools}"))
    except (OSError, ValueError, TypeError, RuntimeError, LookupError, ArithmeticError):
        return "\n".join((HEADER, "- Memory: unknown scope limit, unknown free now", "- Processors: unknown", "- Worktree disk: unknown", "- Temp disk: unknown", "- Tools: unknown"))
