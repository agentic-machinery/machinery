"""Subprocess I/O streaming and deadline checks for the agent runtime.

1. **stdout/stderr drainers**: background threads drain both pipes in
   parallel. CRITICAL for any subprocess that writes significant stderr
   volume (e.g. Codex CLI writes hundreds of KB of reasoning trace and tool
   calls to stderr), because otherwise the pipe buffer fills and blocks the
   subprocess forever on its next write. See ``_stderr_streamer`` (#1184).

2. **Deadlines** (``should_kill``): the hard timeout always applies. Callers
   may opt in to an initial-response timeout and a silence timeout. Both key
   off the provider's stdout stream, the same rule the dispatcher watchdog
   applies (#1718, #1726): stderr noise, shared session/config file mtimes and
   process-tree CPU/disk counters never reset them, because each of those kept
   silent live workers alive until their hard timeout. The one extra signal is
   ``model_activity_observer``'s per-task AGY model-request probe.
"""
from __future__ import annotations

import contextlib
import errno
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from lu_machinery.agent_runtime.attempt_safe_read import AttemptReadError, safe_read_attempt_file
from lu_machinery.common import json_depth

# Read chunk size for PTY master reads. 4 KiB matches the typical libc
# line-buffer size; bigger reads are fine but waste no time on partial
# kernel buffers because os.read on a PTY returns whatever is available.
_PTY_READ_CHUNK = 4096

# Strip CSI / SGR escape sequences emitted by TTY-detecting CLIs. PTY-wrapped
# children think their stdout is interactive and may emit ANSI color codes,
# cursor saves, and similar. Stream-json payloads never contain literal
# control bytes (RFC 8259 requires they be escaped), so stripping here is
# safe for the JSON event consumer in the runner.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _strip_ansi(line: str) -> str:
    """Remove ANSI SGR / CSI escape sequences from a line."""
    return _ANSI_ESCAPE_RE.sub("", line)


def is_provider_event(line: str | bytearray) -> bool:
    """Recognize a JSON output envelope across the dispatcher provider streams."""
    try:
        event = json_depth.loads(line.decode("utf-8") if isinstance(line, bytearray) else line,
                                max_depth=json_depth.MAX_DEPTH_CEILING)
    except (ValueError, RecursionError):
        return False
    return isinstance(event, dict) and any(
        isinstance(kind := event.get(key), str) and kind.strip()
        for key in ("type", "event", "payload_type")
    )


@dataclass
class WatchdogState:
    """Shared state between the main thread and the background watchdog threads.

    Mutable by design. Access is not lock-protected because we only write
    monotonic floats to ``last_activity`` and booleans to ``stop`` — both
    are atomic on CPython due to the GIL.

    Fields:
        start_time: monotonic timestamp when the subprocess was spawned.
        last_activity: monotonic timestamp of the most recent deadline
            activity: a stdout line, or a model request the caller's
            ``model_activity_observer`` saw. stderr never updates it.
        last_stdout_activity: monotonic timestamp of the most recent stdout
            line.
        last_output_at: UTC ISO-8601 wall-clock time of the most recent
            stdout line, or None before the first one. Reported with a
            silence or hard-timeout kill.
        observed_io: Whether any deadline activity was observed.
        stop: Set to True by the main thread when the watchdog should exit.
        stdout_lines: Accumulated stdout lines captured by the streamer.
            The runner reads this on normal termination to build the final
            response. (Popen.communicate() would block; we need nonblocking.)
        stderr_lines: Accumulated stderr lines captured by a separate
            streamer thread. Before 2026-04-10 we relied on
            ``proc.stderr.read()`` at completion time, but that ONLY
            works if stderr fits in the OS pipe buffer (16KB on macOS)
            — and Codex CLI writes hundreds of KB of banner + echoed
            prompt + reasoning trace + tool calls to stderr during a
            single long call. When the pipe filled up, Codex's next
            stderr write blocked forever, hanging the entire call at
            0% CPU with STAT=S. Verified empirically via a direct-shell
            experiment that stderr backpressure (not a Codex bug) was
            the cause. Fix: mirror stdout_lines with stderr_lines, and
            add an _stderr_streamer thread that drains stderr in
            parallel with stdout. See #1184.
    """
    start_time: float
    last_activity: float
    last_stdout_activity: float = 0.0
    last_output_at: str | None = None
    stop: bool = False
    observed_io: bool = False
    stdout_lines: list[str] = field(default_factory=list)
    stderr_lines: list[str] = field(default_factory=list)
    track_first_output: bool = False
    first_output_at: str | None = None


def _stdout_streamer(
    proc: subprocess.Popen,
    state: WatchdogState,
    *,
    stdout_line_transform: Callable[[str], str | None] | None = None,
) -> None:
    """Background thread: read stdout line-by-line, bump last_activity.

    Exits when the pipe closes (subprocess terminates) or state.stop is True.
    """
    assert proc.stdout is not None  # Popen was configured with stdout=PIPE
    try:
        for line in iter(proc.stdout.readline, ""):
            if state.stop:
                break
            _emit_line(
                state,
                line,
                is_stderr=False,
                stdout_line_transform=stdout_line_transform,
            )
    except (ValueError, OSError):
        # Pipe closed or subprocess killed. Normal shutdown path.
        pass
    finally:
        # Ensure the pipe is drained/closed so the subprocess's exit
        # doesn't hang waiting for us to consume.
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass


def _stderr_streamer(proc: subprocess.Popen, state: WatchdogState) -> None:
    """Background thread: drain stderr line-by-line; stderr never resets a deadline.

    Exists specifically to prevent stderr pipe backpressure. If the
    runner pipes both stdout and stderr and only drains stdout, stderr
    accumulates in the OS pipe buffer (16KB on macOS). Once full, the
    subprocess's next stderr write blocks indefinitely, hanging the
    entire call at 0% CPU with STAT=S.

    Codex CLI hit this hard: for tool-heavy reviews it writes hundreds
    of KB of events to stderr, exceeds the buffer, and sits forever
    waiting for a reader that never shows up. Verified empirically
    2026-04-10 via a pair of direct-shell vs runtime experiments:
    direct-shell with stderr → regular file exited cleanly in 2min;
    earlier runtime path with stderr → PIPE hung 10+ minutes on the
    same class of task. See #1184.

    Structure mirrors _stdout_streamer for consistency.
    """
    assert proc.stderr is not None  # Popen was configured with stderr=PIPE
    try:
        for line in iter(proc.stderr.readline, ""):
            if state.stop:
                break
            state.stderr_lines.append(line)
    except (ValueError, OSError):
        pass
    finally:
        try:
            if proc.stderr is not None:
                proc.stderr.close()
        except OSError:
            pass


def _pty_line_streamer(
    master_fd: int,
    state: WatchdogState,
    *,
    is_stderr: bool,
    stdout_line_transform: Callable[[str], str | None] | None = None,
) -> None:
    """Background thread: read from a PTY master fd, emit complete lines.

    Unlike the pipe-based streamers above, this path reads raw bytes
    from a master pty fd via ``os.read`` and reassembles them into
    newline-terminated strings. PTY usage means the child's libc
    detects a TTY and switches stdout to line-buffered mode — events
    arrive in real time rather than sitting in a block-buffer for
    minutes. See ``_spawn_pty_subprocess`` in runner.py for the why.

    EOF semantics differ by OS:
      * macOS / *BSD: ``os.read`` returns ``b""`` when the slave side
        closes (child exits or closes the fd).
      * Linux: ``os.read`` raises ``OSError(errno=EIO)`` instead.

    Both cases are treated as a clean shutdown signal — symmetrical
    with how the pipe-based streamer ends on ``iter(..., "")``.

    Issue: #2071.
    """
    buffer = bytearray()
    try:
        while not state.stop:
            try:
                chunk = os.read(master_fd, _PTY_READ_CHUNK)
            except OSError as exc:
                # Linux EIO == PTY slave closed; mac/BSD returns b"" instead.
                if exc.errno == errno.EIO:
                    chunk = b""
                else:
                    raise
            if not chunk:
                break  # EOF — child closed its end of the PTY
            buffer.extend(chunk)
            while True:
                nl_index = buffer.find(b"\n")
                if nl_index == -1:
                    break
                raw_line = bytes(buffer[: nl_index + 1])
                del buffer[: nl_index + 1]
                line = raw_line.decode("utf-8", errors="replace")
                # PTY default output mode adds \r before \n. We disable
                # OPOST on the slave (see runner._spawn_pty_subprocess)
                # but strip \r defensively in case that termios call
                # fails or the platform behaves differently.
                if line.endswith("\r\n"):
                    line = line[:-2] + "\n"
                line = _strip_ansi(line)
                _emit_line(
                    state,
                    line,
                    is_stderr=is_stderr,
                    stdout_line_transform=stdout_line_transform,
                )
    except (ValueError, OSError):
        # Master fd closed underneath us (e.g. cleanup raced ahead);
        # treat as clean shutdown — same semantics as the pipe path.
        pass
    finally:
        # Flush any tail that didn't end in \n — agents sometimes exit
        # mid-line on crash, and we want to capture that final fragment.
        if buffer:
            tail = bytes(buffer).decode("utf-8", errors="replace")
            tail = tail.replace("\r\n", "\n")
            tail = _strip_ansi(tail)
            _emit_line(
                state,
                tail,
                is_stderr=is_stderr,
                stdout_line_transform=stdout_line_transform,
            )


def _emit_line(
    state: WatchdogState,
    line: str,
    *,
    is_stderr: bool,
    stdout_line_transform: Callable[[str], str | None] | None = None,
) -> None:
    """Append a decoded line to its state buffer; only stdout counts as deadline activity."""
    if is_stderr:
        state.stderr_lines.append(line)
        return
    retained_line = (
        stdout_line_transform(line)
        if stdout_line_transform is not None
        else line
    )
    if retained_line is not None:
        state.stdout_lines.append(retained_line)
    now = time.monotonic()
    state.last_output_at = datetime.now(UTC).isoformat()
    if (state.track_first_output and state.first_output_at is None
            and retained_line is not None and is_provider_event(retained_line)):
        state.first_output_at = state.last_output_at
    state.last_stdout_activity = now
    state.last_activity = now
    state.observed_io = True


def model_activity_observer(agent: str, argv: list[str]) -> Callable[[], bool] | None:
    """The one per-invocation deadline signal beyond stdout, or None when stdout alone decides.

    Shared by the dispatcher watchdog and the agent runtime. Every supervised provider streams
    structured output on stdout. AGY also logs outbound ``streamGenerateContent`` model requests
    to its per-task ``--log-file`` before tokens reach stdout; no other adapter has a per-task
    progress signal off stdout (shared session/config files, stderr noise and process-tree I/O
    counters kept silent live workers alive past their silence timeout, #1718, #1726).
    """
    if agent != "agy":
        return None
    from lu_machinery.dispatcher.providers.agy import model_request_observer

    return model_request_observer(list(argv))


def start_watchdog(
    proc: subprocess.Popen,
    *,
    stdout_master_fd: int | None = None,
    stderr_master_fd: int | None = None,
    stdout_line_transform: Callable[[str], str | None] | None = None,
    track_first_output: bool = False,
) -> tuple[WatchdogState, list[threading.Thread]]:
    """Start the stdout and stderr drainer threads for a running subprocess.

    Args:
        proc: A Popen object.
        stdout_master_fd: PTY master fd for the child's stdout. When
            provided, a PTY-mode streamer (``_pty_line_streamer``) reads
            from this fd instead of ``proc.stdout``. Required for
            block-buffer-breaking line-buffered streaming — see
            ``_spawn_pty_subprocess`` in runner.py (#2071).
        stderr_master_fd: PTY master fd for the child's stderr. Same
            semantics as ``stdout_master_fd``.
        stdout_line_transform: Optional runner-owned transform applied before
            retaining a stdout line. Dropped lines still refresh liveness.
        track_first_output: Capture the first valid retained provider event.

    When the fd kwargs are ``None`` the watchdog falls back to the
    legacy pipe-mode streamers — exercised by the ``DELEGATE_DISABLE_PTY``
    opt-out and the regression-pin tests at tests/test_agent_runtime.py.

    Returns:
        (state, threads): The shared state and the list of started threads.
        Callers must call ``stop_watchdog(state, threads, proc=proc, ...)``
        to join them cleanly after the subprocess terminates.
    """
    now = time.monotonic()
    state = WatchdogState(start_time=now, last_activity=now, last_stdout_activity=now,
                          track_first_output=track_first_output)

    threads: list[threading.Thread] = []

    # Layer 1a: stdout streamer.
    if stdout_master_fd is not None:
        t_stdout = threading.Thread(
            target=_pty_line_streamer,
            args=(stdout_master_fd, state),
            kwargs={
                "is_stderr": False,
                "stdout_line_transform": stdout_line_transform,
            },
            name=f"watchdog-stdout-{proc.pid}",
            daemon=True,
        )
        t_stdout.start()
        threads.append(t_stdout)
    elif proc.stdout is not None:
        t_stdout = threading.Thread(
            target=_stdout_streamer,
            args=(proc, state),
            kwargs={"stdout_line_transform": stdout_line_transform},
            name=f"watchdog-stdout-{proc.pid}",
            daemon=True,
        )
        t_stdout.start()
        threads.append(t_stdout)

    # Layer 1b: stderr streamer — CRITICAL for any subprocess that
    # writes significant stderr volume (e.g. Codex CLI, which writes
    # banner + echoed prompt + reasoning trace + tool calls all to
    # stderr). Without this the stderr pipe can fill up the 16KB
    # macOS buffer and block the subprocess forever on its next
    # stderr write. Added 2026-04-10 after reproducing a multi-minute
    # hang on tool-heavy Codex tasks. See _stderr_streamer docstring.
    if stderr_master_fd is not None:
        t_stderr = threading.Thread(
            target=_pty_line_streamer,
            args=(stderr_master_fd, state),
            kwargs={"is_stderr": True},
            name=f"watchdog-stderr-{proc.pid}",
            daemon=True,
        )
        t_stderr.start()
        threads.append(t_stderr)
    elif proc.stderr is not None:
        t_stderr = threading.Thread(
            target=_stderr_streamer,
            args=(proc, state),
            name=f"watchdog-stderr-{proc.pid}",
            daemon=True,
        )
        t_stderr.start()
        threads.append(t_stderr)

    return state, threads


def stop_watchdog(
    state: WatchdogState,
    threads: list[threading.Thread],
    timeout: float = 2.0,
    proc: subprocess.Popen | None = None,
    *,
    stdout_master_fd: int | None = None,
    stderr_master_fd: int | None = None,
) -> None:
    """Signal the watchdog threads to stop and join them.

    Two mechanisms drive shutdown:

    1. ``state.stop = True`` tells the streamers to stop retaining lines.

    2. Closing ``proc.stdout`` (if ``proc`` is provided) — OR closing
       the PTY master fds (when running in PTY mode, see #2071) —
       unblocks the streamer. Without this, the streamer sits on
       ``proc.stdout.readline()`` / ``os.read(master_fd, ...)`` forever
       because the OS read is not interruptible from another thread.
       Setting state.stop has no effect on a blocked read. Closing the
       pipe or master fd from THIS thread causes the read to raise
       ValueError / OSError which the streamer's try/except catches for
       a clean exit.

       Pass ``proc`` (and/or fds) when you want the streamer to drop
       IMMEDIATELY without waiting for the subprocess to exit on its
       own. If you omit them, the streamer will still exit when the
       subprocess terminates and its descriptors naturally close —
       acceptable for the normal path where we've already waited for
       exit.

    Safe to call multiple times. Threads that don't join within
    ``timeout`` are left running as daemons — they'll be cleaned up
    on process exit. Added 2026-04-10 after Gemini review noted the
    streamer was leaking threads on long bridge sessions.
    """
    state.stop = True

    # Close stdout AND stderr to unblock the streamer readlines. Only
    # safe after the subprocess has been killed or has naturally exited
    # — if you close while the subprocess is still writing, the
    # subprocess will get SIGPIPE on its next write. Callers already
    # ensure this ordering: they call proc.kill() + proc.wait() BEFORE
    # stop_watchdog.
    #
    # stderr close is as important as stdout close: the stderr streamer
    # thread (added 2026-04-10) blocks on its own readline the same way
    # the stdout streamer does, and a dangling blocked thread leaks.
    if proc is not None:
        if proc.stdout is not None:
            with contextlib.suppress(OSError, ValueError):
                proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(OSError, ValueError):
                proc.stderr.close()

    # PTY-mode equivalent: closing the master fds yields EIO/EOF in the
    # streamer's os.read, which exits cleanly via the same try/except
    # pattern as the pipe path. Idempotent — if the streamer's finally
    # block already closed the fd, os.close raises EBADF, suppressed.
    for fd in (stdout_master_fd, stderr_master_fd):
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    for t in threads:
        t.join(timeout=timeout)


def should_kill(
    state: WatchdogState,
    stall_timeout: int,
    hard_timeout: float,
    *,
    stdout_silence_timeout: int | None = None,
    initial_response_timeout: int | None = None,
) -> str | None:
    """Check if the subprocess should be killed. Returns the kill reason or None.

    Returns:
        None if the process should continue running.
        "hard_timeout" if total runtime exceeded hard_timeout.
        "initial_response_timeout" if the caller enabled startup probing and
        the subprocess produced no deadline activity (``state.observed_io``)
        within that window (#2071 startup hangs with response_chars=0).
        "stdout_silence_timeout" if the caller explicitly enabled silence
        detection and no deadline activity (``state.last_activity``: stdout,
        or a ``model_activity_observer`` model request) arrived within that
        window.

    ``stall_timeout`` is accepted for backward compatibility with callers but
    is NOT used as a kill condition. Deleting stall detection from the kill
    path on 2026-04-10 after a string of production incidents proved it
    unreliable:

    1. Gemini block-buffers stdout when not a TTY; stdout streamer goes
       silent for 5+ min during reasoning bursts — looks identical to a
       hang but is actually successful work.
    2. Codex 0.118 moved its primary log from ``logs_1.sqlite`` to
       ``state_5.sqlite`` to ``sessions/YYYY/MM/DD/rollout-*.jsonl``.
       Each CLI version bump breaks a different mtime signal.
    3. Directory mtime on ``sessions/YYYY/MM/DD/`` bumps only on child
       creation, not on child content writes — so the signal fires ONCE
       at startup and goes silent during the actual run even though the
       child rollout file is actively growing.
    4. Every CLI (Claude, Codex, Gemini) stores live state in a different
       place with a different convention, and tracking each one
       individually is whack-a-mole with no ground truth.

    The opt-in silence timeout is the backstop for a provider that stopped
    streaming while alive. Mtime, stderr and process-tree signals used to
    suppress it and kept such workers alive until their hard timeout; it now
    reads only stdout and the AGY model-request probe (#1718, #1726).

    See #1184 for the full incident chain.
    """
    _ = stall_timeout  # accepted but unused; kept in signature for compat.
    now = time.monotonic()
    if (now - state.start_time) > hard_timeout:
        return "hard_timeout"
    if (
        initial_response_timeout is not None
        and initial_response_timeout > 0
        and (now - state.start_time) > initial_response_timeout
        and not state.observed_io
    ):
        return "initial_response_timeout"
    if (
        stdout_silence_timeout is not None
        and stdout_silence_timeout > 0
        and (now - state.last_activity) > stdout_silence_timeout
    ):
        return "stdout_silence_timeout"
    return None


# Binary file extensions that MUST NOT be tailed into a UTF-8
# stderr_excerpt on failure. SQLite DBs, shelve DBs, and packed
# state files produce garbage Unicode-replacement chars when
# decoded. Adapters pass state_5.sqlite / logs_1.sqlite as
# liveness paths for mtime-polling purposes, and those can be
# the newest path at failure time.
#
# WAL mode note: SQLite in WAL mode writes to sibling files with
# '-wal' and '-shm' suffixes. These often have the FRESHEST mtime
# during active writes (newer than the main .sqlite file), so
# filtering only the main .sqlite extension isn't enough.
# Gemini 2026-04-10 review finding.
_BINARY_LIVENESS_EXTS = frozenset({
    ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm",
    ".sqlite-journal", ".sqlite3-wal", ".sqlite3-shm",
    ".sqlite3-journal",
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".wal", ".shm",
    ".dbm", ".pack", ".idx",
    ".bin", ".pyc", ".pyo",
})


def _is_tailable_text(path: Path) -> bool:
    """Return True if `path` is a regular file suitable for UTF-8 tailing.

    Excludes:
    * Directories (they're passed as liveness paths for Codex's
      sessions/YYYY/MM/DD/ dir, but you can't tail a directory).
    * Known-binary extensions — SQLite, packed indexes, etc.
    * Symlinks to nonexistent targets.
    """
    try:
        if not path.is_file():  # excludes directories and nonexistent
            return False
    except OSError:
        return False
    return path.suffix.lower() not in _BINARY_LIVENESS_EXTS


def tail_liveness_file_for_debug(
    paths: Iterable[Path],
    max_bytes: int = 4096,
) -> str:
    """Tail the newest text-format liveness file for error diagnostics.

    Called by the runner on failure to capture the agent's "last known
    thoughts" from its session file, since stderr may be empty or useless.
    Returns the concatenated tails or an empty string if nothing found.

    Filters out directories and known-binary files (SQLite, etc.) before
    picking the newest candidate — otherwise we'd write replacement-char
    garbage into stderr_excerpt when Codex's state_5.sqlite happens to be
    the newest liveness path at failure time.

    Safe against all filesystem errors; returns "" on any problem.
    """
    candidates: list[tuple[float, Path]] = []
    for p in paths:
        if not _is_tailable_text(p):
            continue
        try:
            mtime = p.stat().st_mtime
            candidates.append((mtime, p))
        except OSError:
            continue

    if not candidates:
        return ""

    # Pick the most recently modified file
    candidates.sort(reverse=True)
    _, newest = candidates[0]

    try:
        tail_bytes = safe_read_attempt_file(newest, max_bytes=max_bytes, tail=True)
        return tail_bytes.decode("utf-8", errors="replace")
    except (OSError, AttemptReadError):
        return ""
