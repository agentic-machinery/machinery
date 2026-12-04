"""Hard, initial-response, and stdout-silence deadlines over the dispatcher's file-backed child output."""

import math
import os
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime

from lu_machinery.agent_runtime.watchdog import WatchdogState, is_provider_event, model_activity_observer, should_kill
from lu_machinery.common.safe_open import safe_open_below

DEFAULT_HARD_TIMEOUT_S = 7200
DEFAULT_SILENCE_TIMEOUT_S = 3600
DEFAULT_INITIAL_RESPONSE_TIMEOUT_S = 600
# How long a provider may stay alive after its terminal result before the supervisor ends it.
TERMINAL_EXIT_GRACE_S = 30


class DeadlineExpired(subprocess.TimeoutExpired):
    def __init__(
        self,
        argv,
        kind,
        seconds,
        *,
        activity_sources: str | None = None,
        last_output_at: str | None = None,
    ):
        super().__init__(argv, seconds)
        self.kind = kind
        self.last_output_at = last_output_at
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
    initial_last_output_at=None,
):
    """Wait for a file-fed child while enforcing hard, initial-response, and stdout-silence deadlines.

    ``activity`` is an optional per-invocation probe (AGY model RPCs) beyond ``stdout_path``.
    ``stderr``, shared session files, and process-tree counters never reset silence.
    ``on_output`` receives the UTC ISO-8601 timestamp each time ``stdout_path`` grows.
    ``on_first_output`` receives the observation time of the first valid stdout event.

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
