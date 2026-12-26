"""Hard, initial-response, and stdout-silence deadlines over the dispatcher's file-backed child output."""

import math
import os
import signal
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

from lu_machinery.agent_runtime.watchdog import WatchdogState, is_provider_event, model_activity_observer, should_kill
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.secret_redactor import redact_text

DEFAULT_HARD_TIMEOUT_S = 7200
DEFAULT_SILENCE_TIMEOUT_S = 3600
DEFAULT_INITIAL_RESPONSE_TIMEOUT_S = 600
# How long a provider may stay alive after its terminal result before the supervisor ends it.
TERMINAL_EXIT_GRACE_S = 30
_STOPPED_COMMAND_GRACE_S = 60
_STOPPED_COMMAND_SCAN_S = 5
_PROC_ROOT = "/proc"
# Linux pidfd_send_signal(2) group scope, available since Linux 6.9.
_PIDFD_SIGNAL_PROCESS_GROUP = 1 << 2
_TERMINAL_STOP_SIGNALS = frozenset({getattr(signal, "SIGTTIN", 0), getattr(signal, "SIGTTOU", 0)}) - {0}


class StoppedCommand(TypedDict):
    kind: Literal["terminal_stopped_command_killed"]
    process_group: int
    argv_head: str
    stopped_seconds: float


@dataclass(frozen=True, slots=True)
class _ProcessStat:
    state: bytes
    parent: int
    group: int
    terminal: int
    foreground_group: int
    start_time: int
    stop_signal: int

    @property
    def terminal_stopped(self) -> bool:
        return (
            self.state == b"T" and self.stop_signal in _TERMINAL_STOP_SIGNALS
            and self.terminal != 0 and self.foreground_group > 0 and self.group != self.foreground_group
        )


def _process_stat(pid: str | int) -> _ProcessStat:
    with open(f"{_PROC_ROOT}/{pid}/stat", "rb", buffering=0) as stream:
        raw = stream.read()
    # comm can contain whitespace and closing parentheses. Linux exposes the
    # group stop signal in field 52 of /proc/<pid>/stat when the state is T.
    fields = raw.rsplit(b")", 1)[1].split()
    return _ProcessStat(
        fields[0], int(fields[1]), int(fields[2]), int(fields[4]), int(fields[5]),
        int(fields[19]), int(fields[49]),
    )


def _descends_from(process: _ProcessStat, root: int, snapshot: dict[int, _ProcessStat]) -> bool:
    seen: set[int] = set()
    while process.parent != root:
        parent = snapshot.get(process.parent)
        if parent is None or parent.start_time > process.start_time or process.parent in seen:
            return False
        seen.add(process.parent)
        process = parent
    return True


def _argv_head(pid: int) -> str:
    try:
        with Path(f"{_PROC_ROOT}/{pid}/cmdline").open("rb") as stream:
            head, separator, _ = stream.read(4096).partition(b"\0")
    except OSError:
        return "<unavailable>"
    name = Path(os.fsdecode(head)).name
    if not separator or not name.isprintable():
        return "<unavailable>"
    return (redact_text(name) or "<unavailable>")[:128]


def _kill_stopped_group(group: int, members: dict[int, _ProcessStat]) -> str | None:
    try:
        fd = os.pidfd_open(group)
        try:
            argv_head = _argv_head(group)
            # Recheck the process identities and states just before using the
            # pinned lead PID. A reused PID or a resumed job must be left alone.
            if any(_process_stat(pid) != stat for pid, stat in members.items()):
                return None
            signal.pidfd_send_signal(fd, signal.SIGKILL, None, _PIDFD_SIGNAL_PROCESS_GROUP)
            return argv_head
        finally:
            os.close(fd)
    except (OSError, ValueError, IndexError):
        return None


def _recover_stopped_groups(
    root: int, now: float, stopped_since: dict[frozenset[tuple[int, int]], float],
    on_stopped_command: Callable[[StoppedCommand], None],
) -> None:
    snapshot: dict[int, _ProcessStat] = {}
    groups: dict[int, dict[int, _ProcessStat]] = defaultdict(dict)
    try:
        # Snapshot all names before reading stats, without constructing a Path per process.
        for name in os.listdir(_PROC_ROOT):
            if not name.isdecimal():
                continue
            pid = int(name)
            try:
                stat = _process_stat(name)
            except (FileNotFoundError, ProcessLookupError):
                continue
            snapshot[pid] = stat
            if stat.state not in {b"Z", b"X"}:
                groups[stat.group][pid] = stat
    except (OSError, ValueError, IndexError):
        stopped_since.clear()
        return

    previous = stopped_since.copy()
    stopped_since.clear()
    if (provider := snapshot.get(root)) is None:
        return
    for group, members in groups.items():
        leader = members.get(group)
        if group <= 1 or group in (root, provider.group) or leader is None or not leader.terminal_stopped:
            continue
        if not all(stat.terminal_stopped and _descends_from(stat, root, snapshot) for stat in members.values()):
            continue
        key = frozenset((pid, stat.start_time) for pid, stat in members.items())
        started = previous.get(key, now)
        duration = now - started
        if duration >= _STOPPED_COMMAND_GRACE_S and (argv_head := _kill_stopped_group(group, members)) is not None:
            on_stopped_command({
                "kind": "terminal_stopped_command_killed",
                "process_group": group,
                "argv_head": argv_head,
                "stopped_seconds": round(duration, 3),
            })
        else:
            stopped_since[key] = started


class DeadlineExpired(subprocess.TimeoutExpired):
    def __init__(
        self,
        argv,
        kind,
        seconds,
        *,
        activity_sources: str | None = None,
        last_output_at: str | None = None,
        diagnostic: str | None = None,
    ):
        super().__init__(argv, seconds)
        self.kind = kind
        self.last_output_at = last_output_at
        if diagnostic is not None:
            self.diagnostic = diagnostic
            return
        sources = activity_sources or "stdout output"
        if kind == "initial_response_timeout":
            self.diagnostic = (
                f"initial_response_timeout fired after {seconds:g}s with no first observable startup activity "
                f"({sources}) "
                f"— raise it with --initial-response-timeout (current default {DEFAULT_INITIAL_RESPONSE_TIMEOUT_S}s)"
            )
        elif kind == "stdout_silence_timeout":
            last = f" (last output at {last_output_at})" if last_output_at else " (no stdout output observed)"
            self.diagnostic = (
                f"stdout_silence_timeout fired after {seconds:g}s without {sources}{last} "
                f"— raise it with --silence-timeout (current default {DEFAULT_SILENCE_TIMEOUT_S}s)"
            )
        else:
            self.diagnostic = "process deadline exceeded"


def deadlines(options):
    values = tuple(float(options.get(key, default)) for key, default in (
        ("hard_timeout", DEFAULT_HARD_TIMEOUT_S),
        ("silence_timeout", DEFAULT_SILENCE_TIMEOUT_S),
        ("initial_response_timeout", DEFAULT_INITIAL_RESPONSE_TIMEOUT_S),
    ))
    if any(value < 0 for value in values):
        raise ValueError("invalid process deadline or conflicting existing-worktree options")
    return values


def activity_observer(spec, invocation) -> Callable[[], bool] | None:
    """This invocation's model-activity probe beyond stdout (``model_activity_observer``), or None."""
    return model_activity_observer(spec.agent, invocation.argv)


def communicate(
    child,
    invocation,
    stdout_path,
    hard_timeout,
    silence_timeout,
    initial_response_timeout,
    activity=None,
    stdout_offset=0,
    terminal_result=None,
    checkpoint=None,
    *,
    on_output=None,
    on_first_output: Callable[[str], None] | None = None,
    on_stopped_command: Callable[[StoppedCommand], None] | None = None,
    on_context_check: Callable[[], None] | None = None,
    context_check_interval_s: float = 15.0,
    initial_last_output_at=None,
):
    """Wait for a file-fed child while enforcing hard, initial-response, and stdout-silence deadlines.

    ``activity`` is an optional per-invocation probe (AGY model RPCs) beyond ``stdout_path``.
    ``stderr``, shared session files, and process-tree counters never reset silence.
    ``on_output`` receives the UTC ISO-8601 timestamp each time ``stdout_path`` grows.
    ``on_first_output`` receives the observation time of the first valid stdout event.
    ``on_stopped_command`` receives a recovery note when a stopped provider command is killed.
    ``on_context_check`` runs periodically (every ``context_check_interval_s`` seconds) while the
    provider runs; raising ``DeadlineExpired`` ends the wait so the supervisor terminates cleanly.

    ``checkpoint`` runs between waits; whatever it raises ends the wait with the child still running.
    Returns True when the child was still alive ``TERMINAL_EXIT_GRACE_S`` after its terminal result, so
    the caller ends it and settles on that result; None when the child exited by itself.
    """
    started = time.monotonic()
    state = WatchdogState(start_time=started, last_activity=started, last_stdout_activity=started)
    stdout_size = stdout_offset
    event_offset = stdout_offset
    pending_event = bytearray()
    last_output_at = initial_last_output_at
    terminal_at = None
    next_stop_scan = started + _STOPPED_COMMAND_SCAN_S
    check_interval = max(0.05, float(context_check_interval_s))
    next_context_check = started + check_interval
    stopped_since: dict[frozenset[tuple[int, int]], float] = {}

    def observe_stdout(now, *, exited=False):
        nonlocal stdout_size, last_output_at, event_offset, on_first_output
        try:
            size = stdout_path.stat().st_size
        except OSError:
            return
        grew = size > stdout_size
        if grew:
            stdout_size = size
            last_output_at = datetime.now(UTC).isoformat()
            if terminal_at is None:
                state.last_stdout_activity = now
                state.last_activity = now
                state.observed_io = True
            if on_output is not None:
                on_output(last_output_at)
        elif size < stdout_size:
            stdout_size = size
            event_offset = size
            pending_event.clear()
        if (on_first_output is None or last_output_at is None or not (grew or exited)
                or (size <= event_offset and not pending_event)):
            return
        try:
            dir_fd = os.open(stdout_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fd = safe_open_below(dir_fd, stdout_path.name, os.O_RDONLY)
            finally:
                os.close(dir_fd)
            with os.fdopen(fd, "rb") as stream:
                stream.seek(event_offset)
                while event_offset < size and (line := stream.readline(size - event_offset)):
                    event_offset = stream.tell()
                    pending_event.extend(line)
                    if line.endswith(b"\n"):
                        if is_provider_event(pending_event):
                            break
                        pending_event.clear()
                else:
                    if not (exited and pending_event and is_provider_event(pending_event)):
                        return
        except OSError:
            return
        pending_event.clear()
        on_first_output(last_output_at)
        on_first_output = None

    while True:
        now = time.monotonic()
        waits = [0.1]
        # After a terminal result only the exit grace bounds the wait; the run is already settled by it.
        if terminal_at is None:
            if hard_timeout > 0:
                waits.append(hard_timeout - (now - started))
            if initial_response_timeout > 0 and not state.observed_io:
                waits.append(initial_response_timeout - (now - started))
            if silence_timeout > 0:
                waits.append(silence_timeout - (now - state.last_activity))
        try:
            child.wait(timeout=max(0, min(waits)))
            observe_stdout(time.monotonic(), exited=True)
            return
        except subprocess.TimeoutExpired:
            pass
        observe_stdout(time.monotonic())
        if checkpoint:
            checkpoint()
        now = time.monotonic()
        if terminal_at is None and terminal_result and terminal_result():
            terminal_at = now
            state.last_activity, state.observed_io = now, True
        elif terminal_at is not None and now - terminal_at >= TERMINAL_EXIT_GRACE_S:
            return True
        # A terminal envelope ends provider work. Housekeeping cannot extend its exit deadline;
        # normal exit and parsing still decide success, otherwise the configured timeout settles it.
        if terminal_at is None and activity is not None and activity():
            state.last_activity, state.observed_io = now, True
        if terminal_at is None and (reason := should_kill(
            state, stall_timeout=0, hard_timeout=hard_timeout or math.inf,
            stdout_silence_timeout=silence_timeout, initial_response_timeout=initial_response_timeout,
        )):
            seconds = {"hard_timeout": hard_timeout, "stdout_silence_timeout": silence_timeout,
                       "initial_response_timeout": initial_response_timeout}[reason]
            raise DeadlineExpired(
                invocation.argv, reason, seconds,
                activity_sources="AGY conversation stream or model request" if activity is not None else None,
                last_output_at=last_output_at,
            )
        if terminal_at is None and on_context_check is not None and now >= next_context_check:
            next_context_check = now + check_interval
            on_context_check()
        if terminal_at is None and on_stopped_command is not None and sys.platform == "linux" and now >= next_stop_scan:
            next_stop_scan = now + _STOPPED_COMMAND_SCAN_S
            _recover_stopped_groups(child.pid, now, stopped_since, on_stopped_command)
