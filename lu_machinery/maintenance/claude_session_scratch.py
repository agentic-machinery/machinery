"""Reap Claude session scratch that no session owns (#8783, #3080).

A folder named after its session ID goes once that session is proven ended; age
never authorizes it. Newer Claude versions name the folder ``s/<12 digits>``,
which nothing ties to a session. Such a folder goes only when nothing was written
to it for a week, no process names or holds it, and every running Claude started
after its last write, so none of them can have been the one that filled it.
Until then, or while some process cannot be checked, each report lists it with its size.
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import re
import shutil
import stat
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from lu_machinery.common import json_depth
from lu_machinery.hygiene.tmp_sweep import HolderProbe, liveness_snapshot

# Deepest JSON this module reads (json_depth): Claude session registry and rollover lease records.
_JSON_MAX_DEPTH = 128


def _machinery_top() -> str:
    # Unresolved package directory (design-v1 amendment 1). Never __package__.
    return Path(os.path.abspath(__file__)).parents[1].name


def _mp(relative: str) -> str:
    return f"{_machinery_top()}/{relative}"


def _mod(*parts: str) -> str:
    return ".".join((_machinery_top(), *parts))


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SESSION_RE = re.compile(r"(?<![a-zA-Z0-9-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![a-zA-Z0-9-])", re.I)
_NUMBERED_RE = re.compile(r"\d{12}")
_NUMBERED_PATH_RE = re.compile(r"/claude-\d+/s/(\d{12})(?!\d)")
NUMBERED_IDLE_S = 7 * 86400


# (pid, path) of every file or folder a process holds, whether all processes could be read, and the probe's outcome.
Holders = Callable[[Path], tuple[list[tuple[int, Path]], bool, HolderProbe]]


@dataclass(frozen=True)
class ProcessEvidence:
    live_sessions: frozenset[str] = frozenset()
    complete: bool = False
    # Numbered folders some process names, and when the oldest running Claude started (0: unknown, inf: none runs).
    live_folders: frozenset[str] = field(default=frozenset(), compare=False)
    oldest_claude: float = field(default=0.0, compare=False)


def _pid_domain() -> str:
    """Match Claude Code's Linux machine/namespace identity, kept private."""
    machine = Path("/etc/machine-id").read_text().strip()
    namespace = os.readlink("/proc/self/ns/pid")
    if not re.fullmatch(r"[0-9a-f]{32}", machine) or not re.fullmatch(r"pid:\[\d+\]", namespace):
        raise ValueError("unknown PID domain")
    return f"linux:{machine}:{namespace}"


def _kernel_start(pid: int) -> str:
    """Read field 22 as ticks, without psutil's wall-clock conversion.

    The parenthesized comm field may itself contain spaces and parentheses.
    """
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    start = fields[19]
    if not start.isdecimal():
        raise ValueError("unknown kernel start time")
    return start


def _registry_evidence(root: Path) -> tuple[set[str], set[int], bool]:
    """Validate registry identities directly, independently of process enumeration.

    An empty or unreadable registry cannot establish its PID domain. Every
    record must be readable and share our domain before absence is provable.
    """
    sessions: set[str] = set()
    registered: set[int] = set()
    complete = True
    seen = False
    try:
        domain = _pid_domain()
        root_fd = _open_path(root)
    except (OSError, ValueError):
        return sessions, registered, False
    try:
        for name in os.listdir(root_fd):
            if not name.endswith(".json"):
                continue
            seen = True
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
                with os.fdopen(fd, "rb") as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                        raise ValueError("invalid registry file")
                    try:
                        record = json_depth.loads(source.read(), max_depth=_JSON_MAX_DEPTH)
                    except Exception as exc:
                        # Confine broad handling to decoding untrusted JSON;
                        # depth and resource failures also invalidate absence.
                        raise ValueError("unreadable registry record") from exc
                if not isinstance(record, dict):
                    raise ValueError("invalid registry record")
                pid = record.get("pid")
                session = record.get("sessionId")
                start = record.get("procStart")
                if (
                    type(pid) is not int
                    or pid <= 0
                    or name != f"{pid}.json"
                    or not isinstance(session, str)
                    or not _SESSION_RE.fullmatch(session)
                    or not isinstance(start, str)
                    or not start.isdecimal()
                    or record.get("pidDomain") != domain
                ):
                    raise ValueError("unverified registry identity")
                try:
                    current_start = _kernel_start(pid)
                except FileNotFoundError:
                    continue
                if current_start == start:
                    sessions.add(session.lower())
                    registered.add(pid)
            except (OSError, ValueError, UnicodeError, IndexError):
                complete = False
    except OSError:
        complete = False
    finally:
        os.close(root_fd)
    return sessions, registered, complete and seen


def _is_claude_process(executable: str, args: list[str]) -> bool:
    """Recognize native executables and Node's Claude Code entrypoint.

    psutil.exe() supplies the kernel-resolved executable. Native installs use
    regular version-named files under claude/versions, behind a claude symlink.
    Do not follow argv paths or mistake later data arguments for executables.
    """
    executables = [Path(value) for value in [executable, *args[:1]] if value]
    if any(
        path.name in {"claude", "claude-code"} or path.parent.parts[-2:] == ("claude", "versions")
        for path in executables
    ):
        return True
    return (
        any(path.name in {"node", "nodejs"} for path in executables)
        and len(args) > 1
        and Path(args[1]).parts[-2:] == ("claude-code", "cli.js")
    )


def process_evidence() -> ProcessEvidence:
    """Combine Claude's registry with positive process session-ID matches.

    Claude executables, native versions and Node CLI entrypoints without a
    verified registry identity make enumeration incomplete; unrelated
    access-denied processes do not.
    Arguments and environment are never published.
    """
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))
    sessions, registered, complete = _registry_evidence(config / "sessions")
    folders: set[str] = set()
    oldest = math.inf
    for pid in registered:  # proven live even when the scan below misses or does not recognize it
        try:
            oldest = min(oldest, psutil.Process(pid).create_time())
        except (psutil.Error, OSError):
            oldest = 0.0
    try:
        for process in psutil.process_iter():
            args: list[str] = []
            executable = ""
            with suppress(psutil.Error, OSError):
                args = process.cmdline()
            with suppress(psutil.Error, OSError):
                executable = process.exe()
            is_claude = _is_claude_process(executable, args)
            try:
                if process.uids().real != os.getuid() or process.status() == psutil.STATUS_ZOMBIE:
                    continue
            except psutil.NoSuchProcess:
                continue
            except (psutil.Error, OSError):
                if not is_claude:
                    continue
            if is_claude:
                if process.pid not in registered:
                    complete = False
                try:
                    oldest = min(oldest, process.create_time())
                except (psutil.Error, OSError):
                    oldest = 0.0
            sessions.update(match.lower() for value in args for match in _SESSION_RE.findall(value))
            folders.update(match for value in args for match in _NUMBERED_PATH_RE.findall(value))
            # Optional positive matches cannot invalidate unrelated processes.
            for read in (
                lambda process=process: process.environ().values(),
                lambda process=process: [process.cwd()],
                lambda process=process: [item.path for item in process.open_files()],
            ):
                with suppress(psutil.Error, OSError):
                    for value in read():
                        sessions.update(match.lower() for match in _SESSION_RE.findall(value))
                        folders.update(_NUMBERED_PATH_RE.findall(value))
    except (psutil.Error, OSError):
        complete = False
        oldest = 0.0
    return ProcessEvidence(frozenset(sessions), complete, frozenset(folders), oldest)


def _open_path(path: Path) -> int:
    """Open every ancestor without following symlinks, including the root."""
    absolute = Path(os.path.abspath(path))
    fd = os.open(absolute.anchor, _DIR_FLAGS)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def _confirmed_record(record: object) -> str | None:
    """Read the predecessor identity from a confirmed thread-handoff v2 lease."""
    if not isinstance(record, dict) or record.get("schema_version") != 2 or record.get("agent") != "claude":
        return None
    active = record.get("active") or {}
    replacement = record.get("replacement") or {}
    cleanup = record.get("cleanup") or {}
    if not all(isinstance(value, dict) for value in (active, replacement, cleanup)):
        return None
    identity = replacement.get("identity") or {}
    if not isinstance(identity, dict):
        return None
    session = active.get("thread_id")
    if (
        isinstance(session, str)
        and _SESSION_RE.fullmatch(session)
        and replacement.get("status") == "started"
        and replacement.get("confirmed_at")
        and isinstance(replacement.get("thread_id"), str)
        and _SESSION_RE.fullmatch(replacement["thread_id"])
        and replacement.get("thread_id") != session
        and identity.get("predecessor_task_id") == session
        and identity.get("replacement_task_id") == replacement.get("thread_id")
        and identity.get("lifecycle_state") == "confirmed"
        and cleanup.get("old_automation_ready_to_delete") is True
        and cleanup.get("confirmed_at")
    ):
        return session.lower()
    return None


def confirmed_sessions(roots: Iterable[Path], *, errors: list[dict] | None = None) -> set[str]:
    """Read canonical leases; record parse failures without trusting their identity."""
    sessions: set[str] = set()
    for root in roots:
        try:
            root_fd = _open_path(root)
        except OSError:
            continue
        try:
            try:
                lineages = os.listdir(root_fd)
            except OSError:
                continue
            for lineage in lineages:
                try:
                    lineage_fd = os.open(lineage, _DIR_FLAGS, dir_fd=root_fd)
                    try:
                        fd = os.open("lease.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=lineage_fd)
                        with os.fdopen(fd, "rb") as source:
                            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                                continue
                            try:
                                record = json_depth.loads(source.read(), max_depth=_JSON_MAX_DEPTH)
                            except Exception as exc:
                                if errors is not None:
                                    errors.append(
                                        {
                                            "entry": ".",
                                            "bytes": 0,
                                            "action": "error",
                                            "reason": f"unreadable_lease_{type(exc).__name__}",
                                        }
                                    )
                                continue
                            session = _confirmed_record(record)
                            if session:
                                sessions.add(session)
                    finally:
                        os.close(lineage_fd)
                except (OSError, ValueError, UnicodeError):
                    continue
        finally:
            os.close(root_fd)
    return sessions


def _grant_owner_write(fd: int, depth: int = 0) -> None:
    """Let the owner unlink a tree that was extracted mode 0555/0444.

    ``shutil.rmtree`` cannot remove a directory we own when that directory
    itself is not owner-writable. Claude session scratch has shipped that
    mode. The descriptor is the directory already opened with ``O_DIRECTORY``
    and ``O_NOFOLLOW``. ``fchmod`` changes that directory, never a path that
    could have been replaced by a file or a symlink.
    """
    if depth >= 128:
        raise OSError(errno.ELOOP, "scratch tree exceeds traversal depth")
    info = os.fstat(fd)
    if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & stat.S_IWUSR:
        os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_IWUSR)
    for name in os.listdir(fd):
        try:
            child = os.open(name, _DIR_FLAGS, dir_fd=fd)
        except OSError:
            continue
        try:
            _grant_owner_write(child, depth + 1)
        finally:
            os.close(child)


def _tree_facts(fd: int, depth: int = 0) -> tuple[int, float]:
    """Bytes of regular files, and when anything below was last written.

    Reads do not count: a scanner that reads every file moves every atime. A
    directory counts by its mtime alone, as the system temp cleaner moves its ctime.
    """
    if depth >= 128:
        raise OSError(errno.ELOOP, "scratch tree exceeds traversal depth")
    total, used = 0, os.fstat(fd).st_mtime
    for name in os.listdir(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            try:
                size, newest = _tree_facts(child, depth + 1)
            finally:
                os.close(child)
            total, used = total + size, max(used, newest)
            continue
        used = max(used, info.st_mtime, info.st_ctime)
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total, used


def _reason(session: str, evidence: ProcessEvidence, confirmed: set[str]) -> str:
    if session in evidence.live_sessions:
        return "live_session"
    if not evidence.complete:
        return "unknown_session"
    if session in confirmed:
        return "confirmed_rollover"
    return "process_gone"


def _numbered_reason(folder: Path, used: float, evidence: ProcessEvidence, holders: Holders) -> str:
    if folder.name in evidence.live_folders:
        return "live_session"
    if time.time() - used < NUMBERED_IDLE_S:
        return "too_recent"
    if used >= evidence.oldest_claude:
        return "unknown_session"
    # psutil lists no directory descriptors, so the temp sweep's own scan has the last word.
    # This process holds the folder open itself while it looks.
    references, complete, _probe = holders(folder)
    if any(pid != os.getpid() and (ref == folder or folder in ref.parents) for pid, ref in references):
        return "live_session"
    return "idle_unowned" if complete else "holders_unknown"


def sweep_sessions(
    root: Path | None = None,
    *,
    rollover_roots: Iterable[Path] = (),
    apply: bool = False,
    probe: Callable[[], ProcessEvidence] = process_evidence,
    holders: Holders = liveness_snapshot,
) -> dict:
    """Sweep root/session, root/project/session and root/s/<12 digits>; keep unknown entries.

    Reports use relative entries locally and counts/bytes in the public summary.
    Missing roots are empty; all other per-entry errors are recorded, never fatal.
    Recheck ownership immediately before apply. Never create roots or lock files.
    """
    root = Path(os.path.abspath(root or f"/tmp/claude-{os.getuid()}"))
    report: dict = {"mode": "apply" if apply else "dry-run", "entries": [], "summary": {}}
    rows = report["entries"]
    evidence = probe()
    confirmed = confirmed_sessions(rollover_roots, errors=rows)
    if rows:
        # A failed parse cannot identify the predecessor safely. Keep every
        # session lacking positive liveness proof rather than guessing it.
        evidence = ProcessEvidence(evidence.live_sessions, complete=False)

    def visit(parent_fd: int, name: str, relative: str, *, project: bool = False) -> None:
        row = {"entry": relative, "bytes": 0, "action": "kept", "reason": "unknown_entry"}
        numbered = relative == f"s/{name}" and _NUMBERED_RE.fullmatch(name) is not None
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                row["reason"] = "symlink"
            elif stat.S_ISDIR(info.st_mode):
                fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
                try:
                    held = os.fstat(fd)
                    if (info.st_dev, info.st_ino) != (held.st_dev, held.st_ino):
                        raise OSError(errno.ESTALE, "entry changed during open")
                    if info.st_uid != os.getuid():
                        row["reason"] = "foreign_owner"
                    elif not _SESSION_RE.fullmatch(name) and not project:
                        for child in sorted(os.listdir(fd)):
                            visit(fd, child, f"{relative}/{child}", project=True)
                        return
                    elif numbered or _SESSION_RE.fullmatch(name):
                        row["bytes"], used = _tree_facts(fd)
                        removable = {"idle_unowned"} if numbered else {"confirmed_rollover", "process_gone"}
                        reason = (_numbered_reason(root / relative, used, evidence, holders) if numbered
                                  else _reason(name.lower(), evidence, confirmed))
                        if apply and reason in removable:
                            fresh = probe()
                            reason = (_numbered_reason(root / relative, _tree_facts(fd)[1], fresh, holders) if numbered
                                      else _reason(name.lower(), fresh, confirmed))
                            if numbered and reason in removable and _tree_facts(fd)[1] != used:
                                reason = "too_recent"  # written and closed while the holder scan ran
                            current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                            held = os.fstat(fd)
                            if (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
                                reason = "entry_changed"
                            elif not shutil.rmtree.avoids_symlink_attacks:
                                reason = "unsafe_platform"
                        row["reason"] = reason
                        if reason in removable:
                            row["action"] = "would_remove"
                            if apply:
                                _grant_owner_write(fd)
                                shutil.rmtree(name, dir_fd=parent_fd)
                                row["action"] = "removed"
                finally:
                    os.close(fd)
        except OSError as exc:
            row.update(action="error", reason=errno.errorcode.get(exc.errno or 0, "OSError"))
        except RecursionError:
            row.update(action="error", reason="RecursionError")
        rows.append(row)

    try:
        root_fd = _open_path(root)
        try:
            if root.name != f"claude-{os.getuid()}" or os.fstat(root_fd).st_uid != os.getuid():
                raise OSError(errno.EPERM, "unexpected scratch root")
            for name in sorted(os.listdir(root_fd)):
                visit(root_fd, name, name)
        finally:
            os.close(root_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        rows.append(
            {"entry": ".", "bytes": 0, "action": "error", "reason": errno.errorcode.get(exc.errno or 0, "OSError")}
        )
    counts = Counter(row["action"] for row in rows)
    report["summary"] = {
        "entries": len(rows),
        "kept": counts["kept"],
        "would_remove": counts["would_remove"],
        "removed": counts["removed"],
        "errors": counts["error"],
        "bytes": sum(row["bytes"] for row in rows),
        "reclaimable_bytes": sum(row["bytes"] for row in rows if row["action"] in {"would_remove", "removed"}),
        "bytes_freed": sum(row["bytes"] for row in rows if row["action"] == "removed"),
        "kept_by_reason": dict(Counter(row["reason"] for row in rows if row["action"] == "kept")),
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report and remove proven-ended Claude session scratch.\nUse at hygiene time. A numbered folder (s/<12 digits>) names no session: it goes after 7 days without a write,\nwhen no process names it and every running Claude started after its last write.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples:
  .venv/bin/python -m {_mod('maintenance', 'claude_session_scratch')}
  .venv/bin/python -m {_mod('maintenance', 'claude_session_scratch')} --apply
Outputs:
  JSON counts/bytes on stdout; --apply deletes only proven-ended or idle, unowned session directories.
  Live, unknown and symlink entries are kept. No report files are written.
Exit codes:
  0 report complete; 1 per-entry errors (remaining entries still processed).
Related:
  #8783, #3080; {_mp('orchestration/scheduled_worktree_cleanup.py')}; thread_handoff.py
""",
    )
    parser.add_argument(
        "--temp-root",
        type=Path,
        default=None,
        help="Per-user scratch root; default /tmp/claude-<uid>. Example: /tmp/claude-1000",
    )
    parser.add_argument(
        "--rollover-root",
        type=Path,
        action="append",
        default=[],
        help="Claude thread-handoff lineage root; repeatable. Default: no rollover evidence. Example: .agent/thread-rollovers/claude",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Remove proven-ended scratch. Default: dry-run, no changes."
    )
    args = parser.parse_args(argv)
    report = sweep_sessions(args.temp_root, rollover_roots=args.rollover_root, apply=args.apply)
    print(json.dumps({"mode": report["mode"], **report["summary"]}, sort_keys=True))
    return int(report["summary"]["errors"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
