"""Put detached delegate workers in the user slice ``lu-dispatch.slice`` (#8645 part C).

On 2026-09-24 a dispatch fan-out OOM-killed the driver because every worker
shared the driver's cgroup (``docs/bug-autopsies/2026-09-24-dispatch-fanout-oom.md``).
``systemd-run --user --scope --expand-environment=no`` execs the worker in
place, so the ``Popen`` pid, pipes, return code, and ``cancel`` signal stay
the worker's. The flag keeps ``$NAME`` and ``${NAME}`` in worker arguments
literal: scope mode otherwise expands them before exec (``systemd-run(1)``,
added in 254). A systemd that rejects the option exits
before the worker starts, and that failure uses plain ``Popen``. When the user
manager, cgroup2 memory delegation, the slice limits, or linger is missing,
or ``systemd-run`` exits or is still that program when the startup window
ends, dispatch stops it and uses plain ``Popen``, recording ``popen-fallback``.
If the process image is already the worker, that process is kept. If ``/proc``
cannot show which image it is, or the start marker arrives only as the process
is stopped, the dispatch fails instead of starting a second worker. Isolation
is required inside a driver scope: plain-process fallback there is refused.
A caller may also refuse fallback outright and bound the scope's run time
(``RuntimeMaxSec``, then ``TimeoutStopSec`` before the whole control group is
killed), as an orchestrator turn does. Settlement still stops any transient
service an older task record lists and checks it is gone. A failed or
unreadable check does not retry and does not call ``reset-failed``.

A worker that dispatches workers of its own (a builder that starts writers)
runs under the sanitized agent environment, which has neither
``XDG_RUNTIME_DIR`` nor ``DBUS_SESSION_BUS_ADDRESS``. Every user-manager call
here gets those two from :func:`user_manager_env` when the caller lacks them
(#9514). The worker never receives them through this path: the start wrapper
removes exactly the variables that were added for ``systemd-run`` before it
execs the worker, so the worker's environment is the one the caller passed.
The task records whether those variables were the caller's, derived, or not
derivable and why (``launch_user_bus``, #9534).

The slice limits are set per deployment in a drop-in next to the installed
``lu-dispatch.slice`` (the unit file carries none). The probe reads the
effective ``MemoryMax`` and ``MemorySwapMax`` from the user manager at runtime
and uses the slice only when both are finite byte values; ``infinity`` (no
drop-in, or a slice systemd synthesized) falls back.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import pwd
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.redacted_env import RedactedEnv
from lu_machinery.config_layer.loader import load_packaged_config

SLICE_UNIT = "lu-dispatch.slice"
LIMITS_DROPIN = "lu-dispatch.slice.d/10-limits.conf"

LAUNCH_SCOPE = "scope"
LAUNCH_FALLBACK = "popen-fallback"

# One bound for the readiness probe and for systemd-run's own start.
PROBE_TIMEOUT_S = 2.0

# After a probe is killed, wait at most this long for it to exit. stdout and
# stderr are files, so a grandchild holding those fds cannot stretch the wait.
_REAP_TIMEOUT_S = 0.5

# systemd.unit(5): the unit name including its type suffix must not exceed 255
# characters. ``--scope`` appends ``.scope`` when the name does not end with it.
_UNIT_NAME_MAX = 255
_SCOPE_SUFFIX = ".scope"
_UNIT_TOKEN_BYTES = 4

# New stderr appended after a failed scope start. The log is append-only, so
# the read starts at the saved offset and stops after a few KiB.
_STDERR_EXCERPT_BYTES = 4096

ENV_ISOLATION = "LU_DISPATCH_ISOLATION"
_NO_ADMIN_REPOSITORIES = "no_admin_repositories.json"

_Popen = subprocess.Popen
_UNIT_UNSAFE = re.compile(r"[^A-Za-z0-9:_.-]+")
_GIB = 1024**3

# logind's per-uid runtime directory, which holds the user bus socket.
_USER_RUNTIME_ROOT = Path("/run/user")

# Writes one byte on the inherited fd, removes the comma-separated variables
# in argv 2 (the ones added only so systemd-run reaches the user manager),
# then replaces this process with the worker. The byte is the signal that
# systemd-run already exec'd: a failure before exec never writes it, and a
# worker that then dies is not relaunched.
_MARKER_EXEC = "os.execve(sys.argv[3], sys.argv[3:], env)"
_MARKER_CODE = (
    "import os, sys\n"
    "os.write(int(sys.argv[1]), b'1')\n"
    "os.close(int(sys.argv[1]))\n"
    "drop = {os.fsencode(name) for name in sys.argv[2].split(',') if name}\n"
    "env = {key: value for key, value in os.environb.items() if key not in drop}\n"
    f"{_MARKER_EXEC}\n"
)


class DispatchIsolationError(RuntimeError):
    """A second worker must not be started.

    Raised when fallback was refused, and when a scoped start did not prove
    that the worker never ran: the start marker arrived as the process was
    stopped, ``/proc`` could not be read, or a proven pre-exec ``systemd-run``
    did not exit after it was stopped. The dispatch is failed instead of relaunched.
    """


class NoAdminRefused(ValueError):
    """Safe to show on either host. No provider may start after this refusal."""


def no_admin_required(record: Mapping[str, Any], *, origin: str = "") -> bool:
    """The local record has a fleet key. Older peer uploads have only the registered origin."""
    if "orchestrator" in record:
        return False
    try:
        repos = load_packaged_config(_NO_ADMIN_REPOSITORIES).data
        if not isinstance(repos, dict) or not repos or not all(
            re.fullmatch(r"[a-z0-9._-]+", key) and isinstance(slug, str)
            and re.fullmatch(r"[a-z0-9._-]+/[a-z0-9._-]+", slug) for key, slug in repos.items()
        ):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise NoAdminRefused("Cannot start the worker because the sudo restriction list is unreadable.") from None
    if origin:
        if record.get("no_admin") is True:
            return True
        # Use the peer's registered URL, never a remote read from a worker-writable checkout.
        from lu_machinery.orchestration.worktree_git import _parse_github_origin

        parsed = _parse_github_origin(origin)
        return parsed is not None and "/".join(parsed).lower() in repos.values()
    return record.get("repo") in repos or any(
        str(record.get(field)).lower() in repos.values() for field in ("repository_id", "repository")
    )


def _set_no_new_privs() -> bool:
    # Linux prctl.h. The flag is per-thread, irreversible and inherited across clone, fork and exec.
    set_nnp, get_nnp = 38, 39
    try:
        prctl = ctypes.CDLL(None).prctl
        prctl.argtypes = [ctypes.c_int, *([ctypes.c_ulong] * 4)]
        return bool(prctl(set_nnp, 1, 0, 0, 0) == 0 and prctl(get_nnp, 0, 0, 0, 0) == 1)
    except (AttributeError, OSError):
        return False


def restrict_worker(record: Mapping[str, Any], *, origin: str = "") -> bool:
    """Called only inside a dedicated supervisor or peer unit, never in the dispatching seat."""
    if not no_admin_required(record, origin=origin):
        return False
    if os.geteuid() == 0 or not _set_no_new_privs():
        raise NoAdminRefused("Cannot start the worker because Linux could not block sudo.")
    return True


class LaunchNotStarted(DispatchIsolationError):
    """A refusal raised before any process of the launch was started: no Popen ran for it, so nothing runs.

    Only two refusals are: a refused fallback after a failed readiness probe, and a scope start past its
    deadline. A refusal after ``systemd-run`` was started, even one that exited, is never this (C-6991).
    """


@dataclass(frozen=True)
class ScopeMemoryLimits:
    """Per-worker cgroup v2 memory limits applied to a transient systemd unit (#2960).

    ``memory_high_bytes`` defaults to ``memory_max_bytes`` intentionally so a runaway is cleanly
    OOM-killed rather than silently throttled into system-wide PSI stalls. ``memory_swap_max_bytes``
    defaults to 0 and ``oom_policy`` defaults to ``"continue"`` so the supervisor survives an OOM
    in the scope to record typed OOM attribution instead of receiving SIGTERM.
    """

    memory_max_bytes: int
    memory_high_bytes: int | None = None
    memory_swap_max_bytes: int = 0
    oom_policy: str = "continue"
    # Processes and threads together (``pids.max``). At the limit the kernel refuses a new one to the command that asks;
    # nothing is killed. ``None`` keeps the user manager's default.
    tasks_max: int | None = None

    def __post_init__(self) -> None:
        if self.tasks_max is not None and (type(self.tasks_max) is not int or self.tasks_max <= 0):
            raise ValueError("tasks_max must be a positive integer")
        if type(self.memory_max_bytes) is not int or self.memory_max_bytes <= 0:
            raise ValueError("memory_max_bytes must be a positive integer")
        high = self.memory_max_bytes if self.memory_high_bytes is None else self.memory_high_bytes
        if type(high) is not int or high <= 0 or high > self.memory_max_bytes:
            raise ValueError("memory_high_bytes must be a positive integer <= memory_max_bytes")
        object.__setattr__(self, "memory_high_bytes", high)
        if type(self.memory_swap_max_bytes) is not int or self.memory_swap_max_bytes < 0:
            raise ValueError("memory_swap_max_bytes must be a non-negative integer")
        if self.oom_policy not in {"continue", "stop", "kill"}:
            raise ValueError(f"unsupported oom_policy: {self.oom_policy!r}")

    def systemd_properties(self) -> tuple[str, ...]:
        return (
            f"--property=MemoryHigh={self.memory_high_bytes}",
            f"--property=MemoryMax={self.memory_max_bytes}",
            f"--property=MemorySwapMax={self.memory_swap_max_bytes}",
            f"--property=OOMPolicy={self.oom_policy}",
            *(() if self.tasks_max is None else (f"--property=TasksMax={self.tasks_max}",)),
        )


@dataclass(frozen=True)
class ScopeLimits:
    """Optional runtime and memory limits passed to :func:`admission.spawn_supervisor`."""

    runtime_max_s: int | None = None
    stop_timeout_s: int | None = None
    start_by: float | None = None
    memory: ScopeMemoryLimits | None = None
    allow_fallback: bool | None = None


@dataclass(frozen=True)
class ProbeResult:
    """Whether a scoped launch is safe to try, and the first failed check."""

    ready: bool
    reason: str | None = None


@dataclass(frozen=True)
class WorkerLaunch:
    """What the task record stores next to ``peak_rss_mib``."""

    mode: str
    unit: str | None = None
    fallback_reason: str | None = None
    # How the user-manager calls behind this launch reached the user bus (#9534).
    user_bus: dict[str, Any] | None = None

    def as_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {"launch_mode": self.mode}
        if self.unit is not None:
            state["launch_unit"] = self.unit
        if self.fallback_reason is not None:
            state["launch_fallback_reason"] = self.fallback_reason
        if self.user_bus is not None:
            state["launch_user_bus"] = self.user_bus
        return state


def scope_unit_name(task_id: str, run_nonce: str) -> str:
    """Unit name unique to this launch.

    Every call adds 8 hex characters from ``secrets.token_hex``, so a
    re-dispatch that reuses ``run_nonce`` cannot collide with a unit systemd
    still has registered. systemd appends ``.scope``; the full name stays
    within the 255-character limit from ``systemd.unit(5)``.
    """
    return f"{_unit_prefix(task_id, run_nonce)}{secrets.token_hex(_UNIT_TOKEN_BYTES)}"


def scope_unit_matches(unit: str, *, task_id: str, run_nonce: str) -> bool:
    """Whether ``unit`` is a name :func:`scope_unit_name` gives this launch.

    Only the random token is free; the task and nonce pieces must be exactly
    the ones derived from ``task_id`` and ``run_nonce`` (#8991).
    """
    prefix = _unit_prefix(task_id, run_nonce)
    token = unit.removeprefix(prefix)
    return (
        unit.startswith(prefix)
        and len(token) == 2 * _UNIT_TOKEN_BYTES
        and all(ch in "0123456789abcdef" for ch in token)
    )


def slice_cgroup_path(slice_unit: str = SLICE_UNIT) -> str:
    """The slice's cgroup path below the user manager.

    systemd.slice(5): each ``-`` in a slice name is one level of nesting, so
    ``lu-dispatch.slice`` lives at ``lu.slice/lu-dispatch.slice``.
    """
    parts = slice_unit.removesuffix(".slice").split("-")
    return "/".join("-".join(parts[: depth + 1]) + ".slice" for depth in range(len(parts)))


def scope_cgroup(unit: str, *, uid: int, slice_unit: str = SLICE_UNIT) -> str:
    """The cgroup v2 path a ``systemd-run --user --scope --unit=<unit>`` worker runs in."""
    return f"/user.slice/user-{uid}.slice/user@{uid}.service/{slice_cgroup_path(slice_unit)}/{unit}{_SCOPE_SUFFIX}"


def _unit_prefix(task_id: str, run_nonce: str) -> str:
    nonce = _unit_piece(run_nonce, 32)
    overhead = len("lu-worker-") + 1 + len(nonce) + 1 + 2 * _UNIT_TOKEN_BYTES + len(_SCOPE_SUFFIX)
    task = _unit_piece(task_id, _UNIT_NAME_MAX - overhead)
    return f"lu-worker-{task}-{nonce}-"


def _unit_piece(value: str, limit: int) -> str:
    cleaned = _UNIT_UNSAFE.sub("-", value).strip("-._")
    piece = (cleaned or "x")[:limit]
    return piece or "x"


def _whole_seconds(value: object) -> bool:
    return type(value) is int and value > 0


def build_scope_argv(
    cmd: Sequence[str],
    *,
    unit: str,
    slice_unit: str = SLICE_UNIT,
    runtime_max_s: int | None = None,
    stop_timeout_s: int | None = None,
    memory_limits: ScopeMemoryLimits | None = None,
) -> list[str]:
    """``systemd-run`` argv. ``--scope`` execs ``cmd`` in place after ``--``.

    ``--expand-environment=no`` is required. Without it, systemd 259 expands
    ``$NAME`` and ``${NAME}`` in these arguments before exec, so a ``--cwd``
    path that contains ``$`` would reach the worker changed. Plain ``Popen``
    does not expand them.

    ``runtime_max_s`` and ``stop_timeout_s`` go together (positive whole seconds): the scope is stopped once it
    has run ``RuntimeMaxSec`` (systemd.scope(5), 244+), every process in its control group gets SIGTERM, and
    whatever is left ``TimeoutStopSec`` later gets SIGKILL (systemd.kill(5)). ``memory_limits`` adds per-worker
    cgroup memory controls (``MemoryHigh``, ``MemoryMax``, ``MemorySwapMax``, ``OOMPolicy``).
    """
    limits: list[str] = []
    if runtime_max_s is not None or stop_timeout_s is not None:
        if not (_whole_seconds(runtime_max_s) and _whole_seconds(stop_timeout_s)):
            raise ValueError("scope limits need positive whole seconds for both the run and the stop")
        limits = [
            f"--property=RuntimeMaxSec={runtime_max_s}",
            f"--property=TimeoutStopSec={stop_timeout_s}",
            "--property=KillMode=control-group",
            "--property=SendSIGKILL=yes",
        ]
    if memory_limits is not None:
        limits.extend(memory_limits.systemd_properties())
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--expand-environment=no",
        f"--slice={slice_unit}",
        f"--unit={unit}",
        "--collect",
        "--quiet",
        *limits,
        "--",
        *cmd,
    ]


def own_cgroup_path(
    *,
    cgroup_mount: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
) -> Path | None:
    """Resolve this process's cgroup v2 directory under ``cgroup_mount``, or ``None`` if unavailable."""
    try:
        text = proc_cgroup.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    paths = [line[3:] for line in text.splitlines() if line.startswith("0::")]
    if len(paths) != 1 or not paths[0].startswith("/") or ".." in paths[0].split("/"):
        return None
    return cgroup_mount / paths[0].lstrip("/")


def read_cgroup_memory_stats(cgroup_dir: Path) -> dict[str, int | None]:
    """Read cgroup v2 memory limits, peak usage, and ``oom_kill`` count; missing/unreadable values are ``None``."""
    stats: dict[str, int | None] = {
        "memory_max_bytes": None,
        "memory_swap_max_bytes": None,
        "memory_peak_bytes": None,
        "oom_kill": None,
    }
    for key, filename in (
        ("memory_max_bytes", "memory.max"),
        ("memory_swap_max_bytes", "memory.swap.max"),
        ("memory_peak_bytes", "memory.peak"),
    ):
        try:
            raw = (cgroup_dir / filename).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            continue
        if raw.isdigit():
            stats[key] = int(raw)
    try:
        events_text = (cgroup_dir / "memory.events").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return stats
    for line in events_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill" and parts[1].isdigit():
            stats["oom_kill"] = int(parts[1])
            break
    return stats


def read_cgroup_current_tasks(cgroup_dir: Path) -> int | None:
    """Processes and threads at the instant of a stop, independent of the peak in the settlement seal."""
    with contextlib.suppress(OSError, UnicodeError):
        raw = (cgroup_dir / "pids.current").read_text(encoding="ascii").strip()
        if raw.isdigit():
            return int(raw)
    return None


def read_cgroup_task_stats(cgroup_dir: Path) -> dict[str, int | None]:
    """A cgroup's task limit, its peak, and how often the kernel refused a new task there; ``None`` where unreadable."""
    stats: dict[str, int | None] = {"limit": None, "peak": None, "refused": None}
    for key, filename in (("limit", "pids.max"), ("peak", "pids.peak"), ("refused", "pids.events")):
        with contextlib.suppress(OSError, UnicodeError):
            raw = (cgroup_dir / filename).read_text(encoding="ascii").removeprefix("max ").strip()
            stats[key] = int(raw) if raw.isdigit() else None
    return stats


def verify_cgroup_memory_cap(
    cgroup_dir: Path | None,
    *,
    expected_max_bytes: int,
    expected_swap_max_bytes: int = 0,
) -> str | None:
    """Verify ``memory.max`` and ``memory.swap.max`` in ``cgroup_dir`` match expected byte limits.

    Returns ``None`` on exact match, or a concise refusal detail on any read error or mismatch.
    """
    if cgroup_dir is None:
        return "own cgroup path unavailable"
    try:
        actual_max = (cgroup_dir / "memory.max").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        return f"memory.max unreadable ({type(exc).__name__})"
    if actual_max != str(expected_max_bytes):
        return f"memory.max={actual_max or 'empty'}, expected {expected_max_bytes}"
    try:
        actual_swap = (cgroup_dir / "memory.swap.max").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        return f"memory.swap.max unreadable ({type(exc).__name__})"
    if actual_swap != str(expected_swap_max_bytes):
        return f"memory.swap.max={actual_swap or 'empty'}, expected {expected_swap_max_bytes}"
    return None


_SERVICE_SUFFIX = ".service"
_SERVICE_GONE = frozenset({"inactive", "failed", "unknown"})


def _task_service_tag(task_id: str) -> str:
    """Identity of this exact task id. Truncating the id would make ``scratch-task`` and ``scratch-task-`` one unit."""
    return hashlib.sha256(task_id.encode()).hexdigest()


def _service_stem(unit: str, *, task_id: str) -> str | None:
    """The stem systemd names ``<stem>.service``, or None when ``unit`` is not this task's service.

    One trailing ``.service`` is the systemd suffix, not part of the stem. A second suffix is a
    different name and is refused, so a check cannot pass for a unit that was not stopped.
    """
    if "/" in unit or not unit or unit.endswith(f"{_SERVICE_SUFFIX}{_SERVICE_SUFFIX}"):
        return None
    stem = unit[:-len(_SERVICE_SUFFIX)] if unit.endswith(_SERVICE_SUFFIX) else unit
    prefix = f"lu-task-{_task_service_tag(task_id)}-"
    token = stem.removeprefix(prefix)
    if (
        stem.startswith(prefix)
        and len(token) == 2 * _UNIT_TOKEN_BYTES
        and all(character in "0123456789abcdef" for character in token)
    ):
        return stem
    return None


def _service_list_path(task_id: object) -> Path | None:
    if not isinstance(task_id, str):
        return None
    try:
        from lu_machinery.dispatcher.environment import task_scratch_path

        return task_scratch_path(task_id) / "task-services.txt"
    except (ValueError, ImportError, OSError):
        return None


def _read_service_list(task_id: object) -> list[str] | None:
    """Unit stems in the scratch list. None when the list is there but cannot be read safely."""
    path = _service_list_path(task_id)
    if path is None:
        return []
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        text = os.read(fd, 1_000_000).decode()
    except (OSError, UnicodeError):
        return None
    finally:
        os.close(fd)
    return [line.strip() for line in text.splitlines() if line.strip()]


def listed_task_services(record: Mapping[str, Any]) -> list[str] | None:
    """Unit stems recorded for this task. None when either list is unreadable."""
    listed = record.get("task_services")
    if listed is None:
        names: list[str] = []
    elif isinstance(listed, list) and all(isinstance(item, str) for item in listed):
        names = list(listed)
    else:
        return None
    file_names = _read_service_list(record.get("task_id"))
    if file_names is None:
        return None
    seen: set[str] = set()
    unique: list[str] = []
    for name in [*names, *file_names]:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    return unique


def _systemctl(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return _run(argv, user_manager_env(os.environ), 30)


def scope_runtime_max_expired(unit: str, *, runtime_max_s: int, timeout_s: float = 2.0) -> bool:
    """Whether systemd properties affirmatively prove ``<unit>.scope`` stopped due to ``RuntimeMaxSec`` expiry.

    Requires all of:
    - ``runtime_max_s`` is a positive non-bool integer,
    - ``Result=timeout``,
    - ``RuntimeMaxUSec`` is configured and finite (not ``infinity``),
    - ``SubState=stop-sigterm`` (excluding ``TimeoutStopSec`` escalation to ``stop-sigkill``),
    - monotonic elapsed runtime ``StateChangeTimestampMonotonic - ActiveEnterTimestampMonotonic``
      is at least ``runtime_max_s`` seconds.
    """
    if type(runtime_max_s) is not int or runtime_max_s <= 0:
        return False
    if not isinstance(unit, str) or not unit or unit.startswith("-") or "/" in unit:
        return False
    scope = unit if unit.endswith(_SCOPE_SUFFIX) else f"{unit}{_SCOPE_SUFFIX}"
    try:
        completed = _run(
            [
                "systemctl", "--user", "show",
                "-p", "Result",
                "-p", "RuntimeMaxUSec",
                "-p", "SubState",
                "-p", "ActiveEnterTimestampMonotonic",
                "-p", "StateChangeTimestampMonotonic",
                "--", scope,
            ],
            user_manager_env(os.environ),
            timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    props: dict[str, str] = {}
    for line in (completed.stdout or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key.strip()] = value.strip()
    if props.get("Result") != "timeout":
        return False
    if props.get("SubState") != "stop-sigterm":
        return False
    runtime_max_usec = props.get("RuntimeMaxUSec", "")
    if not runtime_max_usec or runtime_max_usec == "infinity":
        return False
    try:
        active_enter_us = int(props["ActiveEnterTimestampMonotonic"])
        state_change_us = int(props["StateChangeTimestampMonotonic"])
    except (KeyError, ValueError):
        return False
    return active_enter_us > 0 and (state_change_us - active_enter_us) >= runtime_max_s * 1_000_000


def _service_gone(proc: subprocess.CompletedProcess[str]) -> bool:
    """Whether ``systemctl is-active`` proves the service stopped: a terminal state (inactive, failed, or unknown
    with exit 3 or 4). A transitional state such as deactivating, which can still hold processes, or an empty or
    unrecognized reply is not proof, whatever the exit code."""
    state = (proc.stdout or "").strip().splitlines()
    text = state[-1] if state else ""
    if proc.returncode == 0 or text not in _SERVICE_GONE:
        return False
    return text != "unknown" or proc.returncode in {3, 4}


def _publish_task_service_alert(task_id: str, unit: str, reason: str) -> None:
    from lu_machinery.fleet_comms.authority import AuthorityService

    body = f"Task service still running after settlement: {unit or '(unreadable)'} task {task_id}: {reason}"
    with AuthorityService(root=None) as service:
        service.publish_message(
            sender="dispatcher",
            body=body,
            channel="cto",
            recipients=("claude-cto",),
            kind="request",
            correlation_id=f"task-service:{task_id}:{unit}",
            provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "task-service"},
            idempotency_key=f"task-service:{task_id}:{unit}",
        )


def _service_alert(
    record: dict[str, Any], unit: str, reason: str, alert: Callable[[str, str, str], None] | None,
) -> None:
    if isinstance(record.get("task_service_alert"), dict):
        return
    record["task_service_alert"] = {"unit": unit, "reason": reason}
    sender = alert or _publish_task_service_alert
    try:
        sender(str(record.get("task_id") or ""), unit, reason)
    except Exception as exc:
        record["task_service_alert"]["delivery"] = f"undelivered: {type(exc).__name__}"
    else:
        record["task_service_alert"]["delivery"] = "sent"


def _service_attempt(
    attempts: list[dict[str, Any]], *, unit: str, result: str, postcondition: str, error: str | None = None,
    state: str | None = None,
) -> None:
    row: dict[str, Any] = {"unit": unit, "result": result, "postcondition": postcondition}
    if error:
        row["error"] = error[:200]
    if state:
        row["state"] = state[:80]
    attempts.append(row)


def stop_task_services(
    record: dict[str, Any],
    *,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    alert: Callable[[str, str, str], None] | None = None,
) -> None:
    """Stop this task's recorded services and check each one is not running.

    A name that is not this task's service is not stopped. An unreadable list,
    a failed stop, or a unit that is still active or whose state cannot be read
    records the attempt, alerts once, and stops the rest of the automation.
    A verified stop is not repeated.
    """
    attempts = list(record.get("task_service_stops") or [])
    if any(row.get("postcondition") != "true" for row in attempts):
        return
    names = listed_task_services(record)
    if names is None:
        record["task_service_stops"] = attempts
        _service_attempt(attempts, unit="", result="unverified", postcondition="unknown", error="service list unreadable")
        _service_alert(record, "", "service list unreadable", alert)
        return
    if not names:
        return
    record["task_service_stops"] = attempts
    task_id = record.get("task_id")
    runner = run or _systemctl
    for unit in names:
        if any(row.get("unit") == unit and row.get("postcondition") == "true" for row in attempts):
            continue
        stem = _service_stem(unit, task_id=task_id) if isinstance(task_id, str) else None
        if stem is None:
            _service_attempt(
                attempts, unit=unit, result="refused", postcondition="false",
                error="name is not this task's service",
            )
            _service_alert(record, unit, "name is not this task's service", alert)
            return
        systemd_unit = f"{stem}.service"
        try:
            runner(["systemctl", "--user", "stop", systemd_unit])
            active = runner(["systemctl", "--user", "is-active", systemd_unit])
        except (OSError, subprocess.TimeoutExpired) as exc:
            _service_attempt(
                attempts, unit=unit, result="unverified", postcondition="unknown",
                error=type(exc).__name__,
            )
            _service_alert(record, unit, type(exc).__name__, alert)
            return
        state = (active.stdout or "").strip().splitlines()
        if _service_gone(active):
            _service_attempt(
                attempts, unit=unit, result="stopped", postcondition="true",
                state=state[-1] if state else f"exit-{active.returncode}",
            )
            continue
        _service_attempt(
            attempts, unit=unit, result="unverified", postcondition="false",
            state=state[-1] if state else f"exit-{active.returncode}",
        )
        _service_alert(record, unit, "still running or state unknown", alert)
        return


@dataclass(frozen=True)
class UserBus:
    """The environment for user-manager calls, and how it was reached (#9534).

    ``derived`` names the variables added to the caller's environment.
    ``unavailable`` says why nothing was added when the caller lacked
    ``XDG_RUNTIME_DIR``. Neither is set when the caller's own values are used.
    """

    env: dict[str, str]
    derived: tuple[str, ...] = ()
    unavailable: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", RedactedEnv(self.env))

    def as_state(self) -> dict[str, Any]:
        if self.derived:
            return {"source": "derived", "variables": list(self.derived)}
        if self.unavailable is not None:
            return {"source": "unavailable", "reason": self.unavailable}
        return {"source": "caller"}


def resolve_user_bus(env: Mapping[str, str], *, uid: int | None = None) -> UserBus:
    """``env`` plus the user-bus variables it lacks, for user-manager calls only (#9514, #9534).

    sd-bus finds the user manager through ``DBUS_SESSION_BUS_ADDRESS`` or
    ``XDG_RUNTIME_DIR``. When ``XDG_RUNTIME_DIR`` is absent, it is derived as
    logind's ``/run/user/<uid>``, and ``DBUS_SESSION_BUS_ADDRESS`` (if also
    absent) as that directory's ``bus`` socket, only when the directory is a
    real directory owned by ``uid`` and ``bus`` in it is a socket. A variable
    the caller has is kept as is, even when empty. A caller with
    ``XDG_RUNTIME_DIR`` but no bus address is left alone: sd-bus derives
    ``$XDG_RUNTIME_DIR/bus`` itself. The result is never a worker's environment.
    """
    source = dict(env)
    if "XDG_RUNTIME_DIR" in source:
        return UserBus(env=source)
    uid = os.getuid() if uid is None else uid
    runtime = _USER_RUNTIME_ROOT / str(uid)
    bus = runtime / "bus"
    try:
        info = runtime.lstat()
    except OSError as exc:
        return UserBus(env=source, unavailable=f"{runtime}: {exc.strerror or exc}")
    if not stat.S_ISDIR(info.st_mode):
        return UserBus(env=source, unavailable=f"{runtime} is not a directory")
    if info.st_uid != uid:
        return UserBus(env=source, unavailable=f"{runtime} is owned by uid {info.st_uid}, not {uid}")
    try:
        bus_info = bus.lstat()
    except OSError as exc:
        return UserBus(env=source, unavailable=f"{bus}: {exc.strerror or exc}")
    if not stat.S_ISSOCK(bus_info.st_mode):
        return UserBus(env=source, unavailable=f"{bus} is not a socket")
    derived = dict(source)
    derived["XDG_RUNTIME_DIR"] = str(runtime)
    derived.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
    return UserBus(env=derived, derived=tuple(sorted(derived.keys() - source.keys())))


def user_manager_env(env: Mapping[str, str], *, uid: int | None = None) -> dict[str, str]:
    """The environment :func:`resolve_user_bus` gives user-manager calls."""
    return resolve_user_bus(env, uid=uid).env


def probe_isolation(
    env: Mapping[str, str] | None = None,
    *,
    timeout_s: float = PROBE_TIMEOUT_S,
    cgroup_mount: Path = Path("/sys/fs/cgroup"),
    subtree_path: Path | None = None,
) -> ProbeResult:
    """Return whether ``lu-dispatch.slice`` can contain a worker right now.

    The first failed check wins. ``LU_DISPATCH_ISOLATION=fallback`` forces a
    not-ready result without probing. The probe commands run with
    :func:`user_manager_env` of ``env``.
    """
    source = os.environ if env is None else env
    forced = _forced_fallback(source)
    if forced is not None:
        return forced
    return _probe_uncached(
        user_manager_env(source),
        timeout_s=timeout_s,
        cgroup_mount=cgroup_mount,
        subtree_path=subtree_path,
    )


def spawn_detached_worker(
    cmd: Sequence[str],
    *,
    task_id: str,
    run_nonce: str,
    popen: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
    env: Mapping[str, str] | None = None,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    stderr_log: Path | None = None,
    slice_unit: str = SLICE_UNIT,
    check_probe: bool = True,
    allow_fallback: bool = True,
    probe_env: Mapping[str, str] | None = None,
    timeout_s: float = PROBE_TIMEOUT_S,
    cgroup_mount: Path = Path("/sys/fs/cgroup"),
    subtree_path: Path | None = None,
    runtime_max_s: int | None = None,
    stop_timeout_s: int | None = None,
    start_by: float | None = None,
    memory_limits: ScopeMemoryLimits | None = None,
) -> tuple[subprocess.Popen[Any], WorkerLaunch]:
    """Start ``cmd`` in the slice, or plain ``Popen`` when isolation is unavailable.

    ``popen`` is the caller's ``subprocess.Popen`` (so ``delegate`` tests that
    patch ``delegate.subprocess.Popen`` still see the fallback spawn). The
    scope attempt uses a one-byte start marker. Plain ``Popen`` is used when
    that marker is absent and ``systemd-run`` has already exited, and when the
    process is still ``systemd-run`` at the startup timeout (it is stopped
    first). A marker that arrives as that process is stopped, or a ``/proc``
    image that cannot be read, raises :class:`DispatchIsolationError` instead
    of starting a second worker. A process that is already the worker is
    returned as-is. ``start_new_session=True`` matches the historical spawn.
    The launch records how the probe or ``systemd-run`` reached the user bus.
    ``runtime_max_s`` and ``stop_timeout_s`` bound the scope (:func:`build_scope_argv`); a caller that passes
    them also passes ``allow_fallback=False``, since a plain process has no such bound. ``start_by`` (POSIX
    seconds) is the latest time the scope may start: past it, the launch is refused before ``systemd-run`` runs.
    """
    if not cmd:
        raise ValueError("worker command is empty")
    worker_env = dict(os.environ if env is None else env)
    if check_probe:
        probed = probe_isolation(
            probe_env,
            timeout_s=timeout_s,
            cgroup_mount=cgroup_mount,
            subtree_path=subtree_path,
        )
        if not probed.ready:
            return _fallback(
                cmd,
                popen=popen,
                env=worker_env,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                reason=probed.reason or "isolation probe failed",
                allow_fallback=allow_fallback,
                user_bus=resolve_user_bus(os.environ if probe_env is None else probe_env),
                never_started=True,  # nothing of this launch has run yet
            )

    unit = scope_unit_name(task_id, run_nonce)
    scope_bus = resolve_user_bus(worker_env)
    proc, failure = _try_scope(
        cmd,
        popen=popen,
        env=worker_env,
        scope_bus=scope_bus,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        stderr_log=stderr_log,
        slice_unit=slice_unit,
        unit=unit,
        timeout_s=timeout_s,
        runtime_max_s=runtime_max_s,
        stop_timeout_s=stop_timeout_s,
        start_by=start_by,
        memory_limits=memory_limits,
    )
    if proc is not None:
        return proc, WorkerLaunch(mode=LAUNCH_SCOPE, unit=unit, user_bus=scope_bus.as_state())
    return _fallback(
        cmd,
        popen=popen,
        env=worker_env,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        reason=failure or "systemd-run failed before the worker started",
        allow_fallback=allow_fallback,
        user_bus=scope_bus,
    )


def slice_usage_clause(*, timeout_s: float = PROBE_TIMEOUT_S) -> str | None:
    """Admission text for an active slice, or ``None`` when it is not active.

    A missing user manager, a not-found unit, or an inactive slice omits the
    clause. The read is not cached: admission must not repeat a stale sample.
    """
    try:
        completed = _run(
            ["systemctl", "--user", "show", "-p", "ActiveState,ControlGroup", SLICE_UNIT],
            user_manager_env(os.environ),
            timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    props = _properties(completed.stdout)
    cgroup = props.get("ControlGroup", "")
    if props.get("ActiveState") != "active" or not cgroup.startswith("/") or ".." in cgroup.split("/"):
        return None
    root = Path("/sys/fs/cgroup") / cgroup.lstrip("/")
    try:
        counters = {
            key: (root / filename).read_text(encoding="ascii").strip()
            for key, filename in (
                ("MemoryCurrent", "memory.current"),
                ("MemoryMax", "memory.max"),
                ("MemorySwapCurrent", "memory.swap.current"),
                ("MemorySwapMax", "memory.swap.max"),
            )
        }
    except OSError:
        return None
    return format_slice_show("ActiveState=active\n" + "\n".join(f"{key}={value}" for key, value in counters.items()))


def format_slice_show(text: str) -> str | None:
    """Turn ``systemctl show`` text into a slice memory usage clause, or ``None``."""
    props = _properties(text)
    if props.get("ActiveState") != "active":
        return None
    current = _parse_bytes(props.get("MemoryCurrent"))
    if current is None:
        return None
    limit = _parse_bytes(props.get("MemoryMax"))
    current_gib = current / _GIB
    if limit is None:
        clause = f"{SLICE_UNIT} {current_gib:.1f} GiB (MemoryMax infinity)"
    else:
        clause = f"{SLICE_UNIT} {current_gib:.1f}/{limit / _GIB:.1f} GiB"
    swap = _parse_bytes(props.get("MemorySwapCurrent"))
    swap_limit = _parse_bytes(props.get("MemorySwapMax"))
    if swap is not None:
        ceiling = f"{swap_limit / _GIB:.1f}" if swap_limit is not None else "infinity"
        clause += f"; swap {swap / _GIB:.1f}/{ceiling} GiB"
    return clause


def _caller_in_driver_scope() -> bool:
    """Read the real caller cgroup; tests may replace this detection seam."""
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError as exc:
        raise DispatchIsolationError("fallback-refused: caller-cgroup-unavailable") from exc
    except UnicodeError as exc:
        raise DispatchIsolationError("fallback-refused: caller-cgroup-unverifiable") from exc
    # Read the caller, not worker env: sandboxes remove launcher variables.
    # No harness currently has a validated bounded fallback exemption.
    paths = [line[3:] for line in cgroup.splitlines() if line.startswith("0::")]
    if len(paths) != 1 or not paths[0].startswith("/"):
        raise DispatchIsolationError("fallback-refused: caller-cgroup-unverifiable")
    return "lu-driver.slice" in paths[0].split("/")


def _fallback(
    cmd: Sequence[str],
    *,
    popen: Callable[..., subprocess.Popen[Any]],
    env: dict[str, str],
    stdin: Any,
    stdout: Any,
    stderr: Any,
    reason: str,
    allow_fallback: bool,
    user_bus: UserBus,
    never_started: bool = False,
) -> tuple[subprocess.Popen[Any], WorkerLaunch]:
    refused = LaunchNotStarted if never_started else DispatchIsolationError
    if not allow_fallback:
        raise refused(reason)
    try:
        in_driver_scope = _caller_in_driver_scope()
    except DispatchIsolationError as exc:
        if type(exc) is refused:
            raise
        raise refused(str(exc)) from exc
    if in_driver_scope:
        raise refused("fallback-refused: inside-driver-scope; " + reason)
    _warn(reason)
    proc = popen(list(cmd), **_popen_kwargs(env=env, stdin=stdin, stdout=stdout, stderr=stderr))
    return proc, WorkerLaunch(mode=LAUNCH_FALLBACK, fallback_reason=reason, user_bus=user_bus.as_state())


def _try_scope(
    cmd: Sequence[str],
    *,
    popen: Callable[..., subprocess.Popen[Any]],
    env: dict[str, str],
    scope_bus: UserBus,
    stdin: Any,
    stdout: Any,
    stderr: Any,
    stderr_log: Path | None,
    slice_unit: str,
    unit: str,
    timeout_s: float,
    runtime_max_s: int | None = None,
    stop_timeout_s: int | None = None,
    start_by: float | None = None,
    memory_limits: ScopeMemoryLimits | None = None,
) -> tuple[subprocess.Popen[Any] | None, str | None]:
    read_fd, write_fd = os.pipe()
    try:
        os.set_inheritable(write_fd, True)
        # systemd-run passes its own environment on to the worker, so the
        # wrapper removes what was added only for systemd-run (#9514).
        scope_env = scope_bus.env
        wrapped = [cmd[0], "-c", _MARKER_CODE, str(write_fd), ",".join(scope_bus.derived), *cmd]
        argv = build_scope_argv(wrapped, unit=unit, slice_unit=slice_unit, runtime_max_s=runtime_max_s,
                                stop_timeout_s=stop_timeout_s, memory_limits=memory_limits)
        start = _file_size(stderr_log)
        # Last before the scope starts, after every blocking step of the launch (probe, record, log).
        if start_by is not None and (late := time.time() - start_by) > 0:
            raise LaunchNotStarted(
                f"orchestrator_lease_budget_short: the scope's start deadline passed {late:.0f} s ago; nothing started"
            )
        try:
            proc = popen(
                argv,
                pass_fds=(write_fd,),
                **_popen_kwargs(env=scope_env, stdin=stdin, stdout=stdout, stderr=stderr),
            )
        except (OSError, ValueError) as exc:
            return None, f"systemd-run: {type(exc).__name__}: {exc}"
        if _marker_seen(proc, read_fd, timeout_s):
            return proc, None
        # The marker can arrive after the wait returns. An already-exited
        # process with no marker is systemd-run's own failure: the worker
        # never started. A process that is still alive is identified from
        # /proc before it is stopped.
        if proc.poll() is not None:
            if _consume_marker(read_fd):
                return proc, None
            return None, _scope_failure_reason(proc, stderr_log, start)
        image = _resolve_running_image(proc, read_fd)
        if image == "worker":
            # systemd-run --scope execs the worker in place, so this Popen is
            # that worker. Keep it. Killing it would drop a started task, and
            # failing the dispatch would orphan it for a second launch.
            return proc, None
        if image == "exited":
            if _consume_marker(read_fd):
                return proc, None
            return None, _scope_failure_reason(proc, stderr_log, start)
        _kill_if_alive(proc)
        if _consume_marker(read_fd):
            raise DispatchIsolationError(
                "systemd-run: worker start marker arrived after the startup "
                f"timeout ({timeout_s:g}s) for unit {unit}; the scope was stopped "
                "and will not be relaunched"
            )
        if image in {"systemd-run", "marker"}:
            if proc.poll() is None:
                raise DispatchIsolationError(
                    "systemd-run: still alive after stop "
                    f"for unit {unit}; startup is ambiguous and the worker "
                    "will not be relaunched"
                )
            if image == "marker":
                return None, (
                    f"systemd-run: start wrapper did not exec the worker within {timeout_s:g}s for unit {unit}"
                )
            return None, (
                f"systemd-run: still systemd-run after {timeout_s:g}s for unit {unit}; the worker never started"
            )
        raise DispatchIsolationError(
            "systemd-run: did not exec the worker within "
            f"{timeout_s:g}s for unit {unit}; startup is ambiguous and the worker "
            "will not be relaunched"
        )
    finally:
        os.close(write_fd)
        os.close(read_fd)


def _popen_kwargs(*, env: dict[str, str], stdin: Any, stdout: Any, stderr: Any) -> dict[str, Any]:
    return {
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "env": env,
        "start_new_session": True,
        "close_fds": True,
    }


def _readable(descriptor: int, timeout: float) -> bool:
    """Whether ``descriptor`` turns readable (data or end of file) within ``timeout`` seconds; <= 0 polls once.

    poll(2) takes any descriptor number, where select(2) refuses one at or above FD_SETSIZE (1024), which a
    process holding many descriptors reaches (#2303); unlike epoll it opens no descriptor of its own to wait.
    """
    with selectors.PollSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _marker_seen(proc: subprocess.Popen[Any], read_fd: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 0:
            remaining = 0
        if _readable(read_fd, remaining):
            try:
                return bool(os.read(read_fd, 16))
            except OSError:
                return False
        if proc.poll() is not None or remaining == 0:
            return False


def _scope_failure_reason(
    proc: subprocess.Popen[Any],
    stderr_log: Path | None,
    start: int,
) -> str:
    detail = _stderr_delta(stderr_log, start)
    reason = f"systemd-run: exited {proc.returncode} before the worker started"
    if detail:
        reason = f"{reason}: {detail}"
    return reason


def _consume_marker(read_fd: int) -> bool:
    """Read a start marker that arrived after the startup wait returned."""
    if not _readable(read_fd, 0):
        return False
    try:
        return bool(os.read(read_fd, 16))
    except OSError:
        return False


def _stderr_delta(path: Path | None, start: int) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            data = handle.read(_STDERR_EXCERPT_BYTES)
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return text.splitlines()[0][:300]


def _file_size(path: Path | None) -> int:
    if path is None or not path.is_file():
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _resolve_running_image(proc: subprocess.Popen[Any], read_fd: int) -> str:
    """Classify a scope that is still running after the startup timeout.

    ``worker`` means the worker image is already in place, so the caller keeps
    that process. ``systemd-run`` means the worker never exec'd. ``marker`` means
    the start wrapper never reached the worker. Both of those are stopped and
    then replaced with plain ``Popen``. ``exited`` means the process quit during
    the wrapper wait. ``unknown`` means ``/proc`` could not be read on this
    attempt: the kernel exposes an empty ``cmdline`` for a brief window while
    finishing an ``execve()`` (``proc(5)``), after ``exe`` already resolves to
    the new image, so a bare ``unknown`` is retried exactly like ``marker``
    instead of being treated as terminal.
    """
    image = _launch_image(proc.pid)
    if image not in ("marker", "unknown"):
        return image
    if _marker_seen(proc, read_fd, _REAP_TIMEOUT_S):
        return "worker"
    if proc.poll() is not None:
        return "exited"
    return _launch_image(proc.pid)


def _launch_image(pid: int) -> str:
    """Read ``/proc/<pid>``: ``systemd-run``, ``marker``, ``worker``, or ``unknown``.

    ``unknown`` is only a failed or empty read (the process exited, or permission
    denied). A readable image is one of the other three. A shebang ``systemd-run``
    has the interpreter as ``exe`` and the script path as argv 1.
    """
    exe_name: str | None
    try:
        exe_name = Path(os.readlink(f"/proc/{pid}/exe")).name
    except OSError:
        exe_name = None
    args = _cmdline_args(pid)
    if exe_name == "systemd-run":
        return "systemd-run"
    if not args:
        return "unknown"
    names = [Path(args[0]).name]
    if len(args) > 1:
        names.append(Path(args[1]).name)
    if "systemd-run" in names:
        return "systemd-run"
    if len(args) > 2 and args[1] == "-c" and _MARKER_EXEC in args[2]:
        return "marker"
    return "worker"


def _cmdline_args(pid: int) -> list[str] | None:
    try:
        fd = os.open(f"/proc/{pid}/cmdline", os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        raw = os.read(fd, 8192)
    except OSError:
        return None
    finally:
        os.close(fd)
    if not raw:
        return None
    parts = [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]
    return parts or None


def _kill_if_alive(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            return
    try:
        proc.wait(timeout=PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return


def _warn(reason: str) -> None:
    stream = sys.stderr
    if stream is None:
        return
    message = f"⚠️  dispatch isolation: {reason}; launching the worker with plain Popen"
    try:
        print(message, file=stream)
    except UnicodeEncodeError:
        with contextlib.suppress(OSError, ValueError):
            print(message.encode("ascii", "replace").decode("ascii"), file=stream)
    except (OSError, ValueError):
        return


def _forced_fallback(env: Mapping[str, str]) -> ProbeResult | None:
    raw = env.get(ENV_ISOLATION, "").strip().lower()
    if raw == "fallback":
        return ProbeResult(ready=False, reason=f"forced: {ENV_ISOLATION}=fallback")
    return None


def _probe_uncached(
    env: Mapping[str, str],
    *,
    timeout_s: float,
    cgroup_mount: Path,
    subtree_path: Path | None,
) -> ProbeResult:
    manager = _slice_properties(env, timeout_s)
    if isinstance(manager, str):
        return ProbeResult(ready=False, reason=manager)
    load_state = manager.get("LoadState")
    if load_state != "loaded":
        return ProbeResult(ready=False, reason=f"load-state: LoadState={load_state or 'missing'}")
    cgroup_type = _cgroup_fs_type(env, cgroup_mount, timeout_s)
    if isinstance(cgroup_type, str) and cgroup_type.startswith("cgroup2:"):
        return ProbeResult(ready=False, reason=cgroup_type)
    if cgroup_type != "cgroup2fs":
        shown = cgroup_type or "missing"
        return ProbeResult(ready=False, reason=f"cgroup2: /sys/fs/cgroup is {shown}, expected cgroup2fs")
    subtree = _subtree_memory(subtree_path)
    if subtree is not None:
        return ProbeResult(ready=False, reason=subtree)
    memory = _memory_limits(manager)
    if memory is not None:
        return ProbeResult(ready=False, reason=memory)
    linger = _linger(env, timeout_s)
    if linger is not None:
        return ProbeResult(ready=False, reason=linger)
    return ProbeResult(ready=True)


def _slice_properties(env: Mapping[str, str], timeout_s: float) -> dict[str, str] | str:
    try:
        completed = _run(
            ["systemctl", "--user", "show", "-p", "LoadState,MemoryMax,MemorySwapMax", SLICE_UNIT],
            env,
            timeout_s,
        )
    except subprocess.TimeoutExpired:
        return "user-manager: systemctl --user show timed out"
    except OSError as exc:
        return f"user-manager: {type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        line = detail[-1] if detail else f"exit {completed.returncode}"
        return f"user-manager: {line}"
    return _properties(completed.stdout)


def _cgroup_fs_type(env: Mapping[str, str], mount: Path, timeout_s: float) -> str | None:
    """``stat -f -c %T`` name. cgroup v2 reports ``cgroup2fs``."""
    try:
        completed = _run(["stat", "-f", "-c", "%T", str(mount)], env, timeout_s)
    except subprocess.TimeoutExpired:
        return "cgroup2: stat timed out"
    except OSError as exc:
        return f"cgroup2: {type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        line = detail[-1] if detail else f"exit {completed.returncode}"
        return f"cgroup2: {line}"
    return (completed.stdout or "").strip() or None


def _subtree_memory(path: Path | None) -> str | None:
    subtree = path if path is not None else _user_manager_subtree()
    try:
        text = subtree.read_text(encoding="ascii", errors="replace")
    except OSError as exc:
        return f"subtree-control: cannot read {subtree}: {exc.strerror or exc}"
    controllers = text.split()
    if "memory" not in controllers:
        shown = " ".join(controllers) or "(empty)"
        return f"subtree-control: memory is not delegated ({shown})"
    return None


def _user_manager_subtree() -> Path:
    uid = os.getuid()
    return Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.subtree_control")


def _finite_bytes(value: str | None, *, allow_zero: bool) -> bool:
    if value is None or not value.isdigit():
        return False
    return allow_zero or int(value) > 0


def _memory_limits(props: Mapping[str, str]) -> str | None:
    """Require finite effective limits; the values themselves are per deployment."""
    memory_max = props.get("MemoryMax")
    memory_swap = props.get("MemorySwapMax")
    if not _finite_bytes(memory_max, allow_zero=False):
        return f"memory-max: MemoryMax={memory_max or 'missing'}, expected a finite limit from {LIMITS_DROPIN}"
    if not _finite_bytes(memory_swap, allow_zero=True):
        return (
            f"memory-swap-max: MemorySwapMax={memory_swap or 'missing'}, expected a finite limit from {LIMITS_DROPIN}"
        )
    return None


def _linger(env: Mapping[str, str], timeout_s: float) -> str | None:
    user = env.get("USER") or pwd.getpwuid(os.getuid()).pw_name
    try:
        completed = _run(["loginctl", "show-user", user, "-p", "Linger"], env, timeout_s)
    except subprocess.TimeoutExpired:
        return "linger: loginctl show-user timed out"
    except OSError as exc:
        return f"linger: {type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        line = detail[-1] if detail else f"exit {completed.returncode}"
        return f"linger: {line}"
    linger = _properties(completed.stdout).get("Linger")
    if linger != "yes":
        return f"linger: Linger={linger or 'missing'}, expected yes"
    return None


def _properties(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key.strip()] = value.strip()
    return props


def _parse_bytes(value: str | None) -> int | None:
    if value is None or value in {"", "infinity", "[not set]", "[not set] "} or value.startswith("["):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _run(argv: Sequence[str], env: Mapping[str, str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    """Run a short probe without ``subprocess.run``.

    ``subprocess.run`` enters ``Popen`` as a context manager. Dispatch tests
    replace ``subprocess.Popen`` with a fake that is not one, so the probe
    keeps the ``Popen`` class captured at import. stdout and stderr are files
    so a grandchild cannot inherit a pipe and hold ``communicate`` open.
    """
    command = list(argv)
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        proc = _Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            env=dict(env),
        )
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_REAP_TIMEOUT_S)
            raise subprocess.TimeoutExpired(command, timeout_s) from None
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read().decode("utf-8", errors="replace")
        stderr = stderr_file.read().decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(command, int(proc.returncode or 0), stdout, stderr)
