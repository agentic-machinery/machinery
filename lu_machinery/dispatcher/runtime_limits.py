"""Live plain-text worker limits block prepended at launch time (AC-02)."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Mapping
from math import inf
from pathlib import Path

from lu_machinery.dispatcher import site_deps

HEADER = "Runtime limits (live at start):"
TOOLS = ("python", "pytest", "ruff", "node", "npm", "docker", "podman", "kubectl", "gh")
DEFAULT_CGROUP_MOUNT, DEFAULT_PROC_CGROUP = Path("/sys/fs/cgroup"), Path("/proc/self/cgroup")
_KIB, _MIB, _GIB = 1024, 1024 * 1024, 1024 * 1024 * 1024  # not-a-parameter: binary units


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


def _cpu_quota(cg: Path, mount: Path) -> float | None:
    """Tightest CPU quota of ``cg`` and every cgroup above it: ``inf`` when none caps it, ``None`` when unknown."""
    quotas: list[float] = []
    for level in (cg, *cg.parents):
        if not level.is_relative_to(mount):
            break
        try:
            parts = (level / "cpu.max").read_text(encoding="ascii").split()
        except FileNotFoundError:
            if level.is_dir():  # no cpu controller at this level: only the quotas above it apply
                continue
            return None
        except (OSError, UnicodeError):
            return None
        if len(parts) != 2 or not parts[1].isdecimal() or int(parts[1]) == 0:
            return None
        if parts[0] != "max" and not (parts[0].isdecimal() and int(parts[0]) > 0):
            return None
        quotas.append(inf if parts[0] == "max" else int(parts[0]) / int(parts[1]))
    return min(quotas, default=None)


def _disk(path: Path | str | None) -> str:
    if not path:
        return "unknown"
    try:
        st = os.statvfs(path)
        avail = st.f_bavail * st.f_frsize
    except (OSError, ValueError, TypeError):
        return "unknown"
    return f"{avail / _GIB:.1f} GiB free" if avail >= _GIB else f"{_fmt_exact(avail)} free"


def _entry_denied(entry: str) -> bool:
    try:
        return stat.S_ISDIR(os.stat(entry).st_mode) and not os.access(entry, os.X_OK)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def format_limits(worktree: Path | str | None = None, env: Mapping[str, str] | None = None, *, probe_tools: bool = True, cgroup_mount: Path | None = None, proc_cgroup: Path | None = None) -> str:
    """Build a 5-line live limits block; never raises."""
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
            quota = _cpu_quota(cg, cgroup_mount or DEFAULT_CGROUP_MOUNT)
            if quota is not None:
                try:
                    aff: int | None = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
                    eff = min(float(aff), quota) if aff else quota
                    if eff != inf:
                        cpus = str(int(eff)) if eff.is_integer() else f"{eff:.{2 if eff >= 0.01 else 6}f}".rstrip("0").rstrip(".")
                except OSError:
                    cpus = "unknown"
        if probe_tools:
            path_str = env["PATH"] if env is not None and "PATH" in env else os.environ.get("PATH", "")
            try:
                abs_entries = [e for e in path_str.split(os.pathsep) if os.path.isabs(e)]
                if not abs_entries:
                    tools = "none"
                elif not any(_entry_denied(e) for e in abs_entries):
                    # A shim is there whether or not the program behind it is installed.
                    abs_path = os.pathsep.join(e for e in abs_entries if not site_deps._is_shim_dir(e))
                    tools = ", ".join(name for name in TOOLS if shutil.which(name, path=abs_path) is not None) or "none"
            except (OSError, ValueError, TypeError):
                tools = "unknown"
        return "\n".join((HEADER, f"- Memory: {mem}", f"- Processors: {cpus}", f"- Worktree disk: {_disk(worktree)}", f"- Tools: {tools}"))
    except (OSError, ValueError, TypeError, RuntimeError, LookupError, ArithmeticError):
        return "\n".join((HEADER, "- Memory: unknown scope limit, unknown free now", "- Processors: unknown", "- Worktree disk: unknown", "- Tools: unknown"))
