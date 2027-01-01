"""Live worker resource and tool summary prepended at launch time (AC-02).

Reads only local kernel/filesystem metadata (cgroup v2 files, ``os.statvfs``,
``/proc/self/mountinfo``, ``shutil.which``) with no subprocesses and no model
calls. Any unreadable source degrades to ``unknown``; no failure stops a start.
"""

from __future__ import annotations

import os
import re
import shutil
import stat as stat_mod
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

HEADER = "Runtime limits (live at start):"
MAX_LINES = 8  # not-a-parameter: brief cap of at most eight plain-text lines

DEFAULT_CGROUP_MOUNT = Path("/sys/fs/cgroup")
DEFAULT_PROC_CGROUP = Path("/proc/self/cgroup")
DEFAULT_MEMINFO = Path("/proc/meminfo")
DEFAULT_MOUNTINFO = Path("/proc/self/mountinfo")

_KIB = 1024  # not-a-parameter: binary unit conversion
_MIB = 1024 * 1024  # not-a-parameter: binary unit conversion
_GIB = 1024 * 1024 * 1024  # not-a-parameter: binary unit conversion

_TEST_RUNNERS = ("pytest", "uv", "npm", "vitest", "jest", "cargo", "go")
_FORMATTERS = ("ruff", "black", "shfmt", "prettier", "biome", "gofmt", "rustfmt")
_CONTAINERS = ("docker", "podman", "nerdctl")

_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")

_FALLBACK_BLOCK = "\n".join((
    HEADER,
    "- Memory: unknown scope limit, unknown free now",
    "- Processors: unknown",
    "- Worktree disk: unknown",
    "- Temp disk: unknown",
    "- Tools: test=unknown; formatter=unknown; container=unknown",
))


def own_cgroup_path(
    *,
    cgroup_mount: Path | None = None,
    proc_cgroup: Path | None = None,
) -> Path | None:
    """Resolve this process's cgroup v2 directory under ``cgroup_mount``, or ``None`` if unavailable."""
    mount = DEFAULT_CGROUP_MOUNT if cgroup_mount is None else cgroup_mount
    proc = DEFAULT_PROC_CGROUP if proc_cgroup is None else proc_cgroup
    try:
        text = proc.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    paths = [line[3:] for line in text.splitlines() if line.startswith("0::")]
    if len(paths) != 1 or not paths[0].startswith("/") or ".." in paths[0].split("/"):
        return None
    rel = paths[0].lstrip("/")
    return mount / rel if rel else mount


def _read_cgroup_file(path: Path) -> tuple[str, str | None]:
    """Read an ASCII cgroup control file, distinguishing missing from unreadable."""
    try:
        return "ok", path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return "missing", None
    except (OSError, UnicodeError):
        return "unreadable", None


def _read_ascii(path: Path) -> str | None:
    status, value = _read_cgroup_file(path)
    return value if status == "ok" else None


def _parse_uint(raw: str | None) -> int | None:
    if raw is not None and raw.isdecimal():
        return int(raw)
    return None


def _cgroup_chain(cgroup_dir: Path, cgroup_mount: Path) -> list[Path]:
    """Return ``cgroup_dir`` and its enclosing cgroup directories below ``cgroup_mount``."""
    try:
        rel = cgroup_dir.relative_to(cgroup_mount)
    except ValueError:
        return [cgroup_dir]
    if not rel.parts:
        return [cgroup_mount]
    chain: list[Path] = []
    current = cgroup_dir
    while current != cgroup_mount:
        chain.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    return chain


def _format_memory_bytes(num_bytes: int) -> str:
    if num_bytes == 0 or num_bytes >= _MIB:
        return f"{num_bytes // _MIB} MiB"
    if num_bytes >= _KIB:
        return f"{num_bytes // _KIB} KiB"
    return f"{num_bytes} B"


def _format_disk_bytes(num_bytes: int) -> str:
    if num_bytes >= _GIB:
        return f"{num_bytes / _GIB:.1f} GiB"
    if num_bytes >= _MIB:
        return f"{num_bytes // _MIB} MiB"
    if num_bytes >= _KIB:
        return f"{num_bytes // _KIB} KiB"
    return f"{num_bytes} B"


def _read_meminfo_available(meminfo: Path) -> int | None:
    try:
        text = meminfo.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdecimal():
                return int(parts[1]) * _KIB
    return None


def _memory_summary(cgroup_dir: Path | None, cgroup_mount: Path, meminfo: Path) -> str:
    if cgroup_dir is None:
        return "unknown scope limit, unknown free now"
    status, raw_max = _read_cgroup_file(cgroup_dir / "memory.max")
    if status != "ok" or raw_max is None:
        return "unknown scope limit, unknown free now"
    if raw_max.isdecimal():
        limit_bytes = int(raw_max)
        current_bytes = _parse_uint(_read_ascii(cgroup_dir / "memory.current"))
        free_str = _format_memory_bytes(max(0, limit_bytes - current_bytes)) if current_bytes is not None else "unknown"
        return f"{_format_memory_bytes(limit_bytes)} scope limit, {free_str} free now"
    if raw_max == "max":
        tightest: tuple[int, Path] | None = None
        for ancestor in _cgroup_chain(cgroup_dir, cgroup_mount)[1:]:
            anc_status, anc_raw = _read_cgroup_file(ancestor / "memory.max")
            if anc_status != "ok" or anc_raw is None:
                return "unknown scope limit, unknown free now"
            if anc_raw == "max":
                continue
            if not anc_raw.isdecimal():
                return "unknown scope limit, unknown free now"
            anc_limit = int(anc_raw)
            if tightest is None or anc_limit < tightest[0]:
                tightest = (anc_limit, ancestor)
        if tightest is not None:
            anc_limit, anc_dir = tightest
            anc_current = _parse_uint(_read_ascii(anc_dir / "memory.current"))
            free_str = (
                _format_memory_bytes(max(0, anc_limit - anc_current)) if anc_current is not None else "unknown"
            )
            return f"{_format_memory_bytes(anc_limit)} scope limit, {free_str} free now"
        avail = _read_meminfo_available(meminfo)
        free_str = _format_memory_bytes(avail) if avail is not None else "unknown"
        return f"unlimited, {free_str} free now"
    return "unknown scope limit, unknown free now"


def _read_cpu_quota(cgroup_dir: Path | None, cgroup_mount: Path) -> tuple[str, float | None]:
    if cgroup_dir is None:
        return "unreadable", None
    tightest: float | None = None
    seen_controller = False
    for directory in _cgroup_chain(cgroup_dir, cgroup_mount):
        status, raw = _read_cgroup_file(directory / "cpu.max")
        if status == "missing":
            if seen_controller:
                return "unreadable", None
            continue
        if status != "ok" or raw is None:
            return "unreadable", None
        seen_controller = True
        parts = raw.split()
        if len(parts) != 2 or not parts[1].isdecimal():
            return "unreadable", None
        period = int(parts[1])
        if period <= 0:
            return "unreadable", None
        if parts[0] == "max":
            continue
        if not parts[0].isdecimal():
            return "unreadable", None
        quota = int(parts[0])
        if quota <= 0:
            return "unreadable", None
        cpus = quota / period
        if tightest is None or cpus < tightest:
            tightest = cpus
    return "ok", tightest


def _read_affinity_cpus() -> int | None:
    getaffinity = getattr(os, "sched_getaffinity", None)
    if callable(getaffinity):
        try:
            cpus = getaffinity(0)
            if cpus:
                return len(cpus)
        except OSError:
            pass
    count = os.cpu_count()
    return count if isinstance(count, int) and count > 0 else None


def _processors_summary(cgroup_dir: Path | None, cgroup_mount: Path) -> str:
    quota_status, quota = _read_cpu_quota(cgroup_dir, cgroup_mount)
    if quota_status != "ok":
        return "unknown"
    affinity = _read_affinity_cpus()
    if quota is not None and affinity is not None:
        effective = min(float(affinity), quota)
    elif quota is not None:
        effective = quota
    elif affinity is not None:
        effective = float(affinity)
    else:
        return "unknown"
    if effective.is_integer():
        return str(int(effective))
    return f"{effective:.2f}".rstrip("0").rstrip(".")


def _unescape_mount_path(raw: str) -> str:
    return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), raw)


def _mount_fstype(target: Path, mountinfo: Path) -> str:
    try:
        text = mountinfo.read_text(encoding="utf-8")
        resolved = os.path.realpath(target)
    except (OSError, UnicodeError):
        return "unknown"
    best_len = -1
    best_fs = ""
    for line in text.splitlines():
        head, sep, tail = line.partition(" - ")
        if not sep:
            continue
        head_parts = head.split()
        tail_parts = tail.split()
        if len(head_parts) < 6 or len(tail_parts) < 3:
            continue
        mount_point = _unescape_mount_path(head_parts[4])
        mp_norm = "/" if mount_point == "/" else mount_point.rstrip("/")
        matches = mp_norm == "/" or resolved == mp_norm or resolved.startswith(mp_norm + "/")
        if matches and len(mp_norm) >= best_len:
            best_len = len(mp_norm)
            best_fs = tail_parts[0]
    return best_fs or "unknown"


def _disk_summary(path: Path | str | None, mountinfo: Path) -> str:
    if path is None or str(path) == "":
        return "unknown"
    try:
        stat = os.statvfs(path)
    except (OSError, ValueError, TypeError):
        return "unknown"
    avail = stat.f_bavail * stat.f_frsize
    fstype = _mount_fstype(Path(path), mountinfo)
    return f"{_format_disk_bytes(avail)} free ({fstype})"


def _resolve_tmp_dir(env: Mapping[str, str] | None) -> Path | None:
    if env is not None:
        for key in ("TMPDIR", "LU_TASK_SCRATCH"):
            value = env.get(key)
            if value:
                return Path(value)
    for key in ("TMPDIR", "LU_TASK_SCRATCH"):
        value = os.environ.get(key)
        if value:
            return Path(value)
    try:
        return Path(tempfile.gettempdir())
    except OSError:
        return None


def _dir_access(path: Path) -> str:
    """Classify directory usability: 'ok', 'missing' (absent or non-dir), or 'unreadable'."""
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    if not stat_mod.S_ISDIR(info.st_mode):
        return "missing"
    return "ok" if os.access(path, os.X_OK) else "unreadable"


def _find_tools(
    names: tuple[str, ...],
    search_path: str,
    *,
    extra_found: Iterable[str] = (),
    unreadable: bool = False,
) -> str:
    path_unreadable = unreadable
    for entry in search_path.split(os.pathsep):
        if entry and _dir_access(Path(entry)) == "unreadable":
            path_unreadable = True
            break
    if path_unreadable:
        return "unknown"
    extra = set(extra_found)
    try:
        found = [
            name for name in names
            if name in extra or shutil.which(name, path=search_path) is not None
        ]
    except (OSError, ValueError, TypeError):
        return "unknown"
    return ", ".join(found) if found else "none"


def _tools_summary(
    worktree: Path | str | None,
    env: Mapping[str, str] | None,
    *,
    extra_venv_bin: Path | str | None = None,
    extra_tools: Iterable[str] = (),
) -> str:
    base_path = env["PATH"] if env is not None and "PATH" in env else os.environ.get("PATH", "")
    project_path = base_path
    project_unreadable = False
    used_worktree_venv = False
    if worktree is not None and str(worktree) != "":
        venv_root = Path(worktree) / ".venv"
        venv_root_state = _dir_access(venv_root)
        if venv_root_state == "unreadable":
            project_unreadable = True
        elif venv_root_state == "ok":
            venv_bin = venv_root / "bin"
            venv_bin_state = _dir_access(venv_bin)
            if venv_bin_state == "unreadable":
                project_unreadable = True
            elif venv_bin_state == "ok":
                project_path = f"{venv_bin}{os.pathsep}{base_path}" if base_path else str(venv_bin)
                used_worktree_venv = True
    if not used_worktree_venv and not project_unreadable and extra_venv_bin is not None and str(extra_venv_bin) != "":
        extra_state = _dir_access(Path(extra_venv_bin))
        if extra_state == "unreadable":
            project_unreadable = True
        elif extra_state == "ok":
            project_path = f"{extra_venv_bin}{os.pathsep}{base_path}" if base_path else str(extra_venv_bin)
    tests = _find_tools(_TEST_RUNNERS, project_path, extra_found=extra_tools, unreadable=project_unreadable)
    formatters = _find_tools(_FORMATTERS, project_path, extra_found=extra_tools, unreadable=project_unreadable)
    containers = _find_tools(_CONTAINERS, base_path)
    return f"test={tests}; formatter={formatters}; container={containers}"


def format_limits(
    worktree: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    *,
    tmp_dir: Path | str | None = None,
    extra_venv_bin: Path | str | None = None,
    extra_tools: Iterable[str] = (),
    cgroup_mount: Path | None = None,
    proc_cgroup: Path | None = None,
    meminfo: Path | None = None,
    mountinfo: Path | None = None,
) -> str:
    """Build a plain-text worker limits block (at most 8 lines); never raises."""
    try:
        mount = DEFAULT_CGROUP_MOUNT if cgroup_mount is None else cgroup_mount
        proc = DEFAULT_PROC_CGROUP if proc_cgroup is None else proc_cgroup
        meminfo_path = DEFAULT_MEMINFO if meminfo is None else meminfo
        mountinfo_path = DEFAULT_MOUNTINFO if mountinfo is None else mountinfo
        cgroup_dir = own_cgroup_path(cgroup_mount=mount, proc_cgroup=proc)
        resolved_tmp = tmp_dir if tmp_dir is not None else _resolve_tmp_dir(env)
        lines = (
            HEADER,
            f"- Memory: {_memory_summary(cgroup_dir, mount, meminfo_path)}",
            f"- Processors: {_processors_summary(cgroup_dir, mount)}",
            f"- Worktree disk: {_disk_summary(worktree, mountinfo_path)}",
            f"- Temp disk: {_disk_summary(resolved_tmp, mountinfo_path)}",
            f"- Tools: {_tools_summary(worktree, env, extra_venv_bin=extra_venv_bin, extra_tools=extra_tools)}",
        )
        return "\n".join(lines[:MAX_LINES])
    except (OSError, ValueError, TypeError, RuntimeError, LookupError, ArithmeticError):
        return _FALLBACK_BLOCK
