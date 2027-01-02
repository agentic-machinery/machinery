"""Regression coverage for intentional background-session detachment."""

from __future__ import annotations

import contextlib
import os
import selectors
import shlex
import signal
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from lu_machinery.orchestration.worker_leftovers import live_pidfd_ops
from lu_machinery.tools import detach_session_task


@contextlib.contextmanager
def _ready_channel(path: Path) -> Iterator[int]:
    os.mkfifo(path, 0o600)
    # Keep both ends open so PollSelector blocks for real data instead of
    # observing immediate POLLHUP before the detached service opens the FIFO.
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        yield fd
    finally:
        os.close(fd)


def _wait_for_ready(
    ready_fd: int,
    pid: int,
    *,
    expected: str = "ready",
    timeout: float = 10.0,
) -> None:
    pidfd_ops = live_pidfd_ops()
    assert pidfd_ops.open is not None, "pidfd_open is required to watch detached process readiness"
    try:
        pidfd = pidfd_ops.open(pid)
    except ProcessLookupError:
        pytest.fail(f"detached process {pid} exited before signaling {expected!r}")
    deadline = time.monotonic() + timeout
    buf = bytearray()
    try:
        with selectors.PollSelector() as selector:
            selector.register(ready_fd, selectors.EVENT_READ, data="ready")
            selector.register(pidfd, selectors.EVENT_READ, data="exit")
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    pytest.fail(
                        f"detached process {pid} did not signal {expected!r} within {timeout}s "
                        f"(read {bytes(buf)!r})"
                    )
                events = selector.select(remaining)
                if not events:
                    pytest.fail(
                        f"detached process {pid} did not signal {expected!r} within {timeout}s "
                        f"(read {bytes(buf)!r})"
                    )
                tags = {key.data for key, _ in events}
                if "ready" in tags:
                    while True:
                        try:
                            chunk = os.read(ready_fd, 64)
                        except BlockingIOError:
                            break
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if b"\n" in buf:
                            line = buf.split(b"\n", 1)[0].decode("utf-8")
                            assert line == expected, f"unexpected readiness signal: {line!r} != {expected!r}"
                            return
                if "exit" in tags:
                    pytest.fail(
                        f"detached process {pid} exited before signaling {expected!r} (read {bytes(buf)!r})"
                    )
    finally:
        pidfd_ops.close(pidfd)


def _stop_process(pid: int, *, term_timeout: float = 5.0, kill_timeout: float = 5.0) -> None:
    pidfd_ops = live_pidfd_ops()
    assert pidfd_ops.open is not None and pidfd_ops.send is not None, (
        "pidfd support is required to wait for detached process exit"
    )
    try:
        pidfd = pidfd_ops.open(pid)
    except ProcessLookupError:
        return
    try:
        with selectors.PollSelector() as selector:
            selector.register(pidfd, selectors.EVENT_READ)
            try:
                pidfd_ops.send(pidfd, signal.SIGTERM)
            except ProcessLookupError:
                return
            if selector.select(term_timeout):
                return
            try:
                pidfd_ops.send(pidfd, signal.SIGKILL)
            except ProcessLookupError:
                return
            if not selector.select(kill_timeout):
                pytest.fail(f"detached process {pid} did not exit after SIGKILL within {kill_timeout}s")
    finally:
        pidfd_ops.close(pidfd)


def test_detach_creates_independent_session_and_redirects_logs(tmp_path: Path, capsys) -> None:
    log_file = tmp_path / "service.log"
    pid_file = tmp_path / "service.pid"
    ready_fifo = tmp_path / "ready.fifo"

    with _ready_channel(ready_fifo) as ready_fd:
        result = detach_session_task.main(
            [
                "--workdir",
                str(tmp_path),
                "--log-file",
                str(log_file),
                "--pid-file",
                str(pid_file),
                "--",
                "/bin/sh",
                "-c",
                f"printf stdout; printf stderr >&2; printf 'ready\\n' > {shlex.quote(str(ready_fifo))}; exec sleep 60",
            ]
        )

        assert result == 0
        pid = int(capsys.readouterr().out.strip())
        try:
            assert int(pid_file.read_text(encoding="ascii").strip()) == pid
            assert os.getsid(pid) != os.getsid(0)
            assert os.getpgid(pid) != os.getpgid(0)
            _wait_for_ready(ready_fd, pid)
            log_text = log_file.read_text(encoding="utf-8")
            assert "stdout" in log_text
            assert "stderr" in log_text
        finally:
            _stop_process(pid)


def test_detach_strips_task_scoped_tmpdir(tmp_path: Path, capsys, monkeypatch) -> None:
    log_file = tmp_path / "service.log"
    pid_file = tmp_path / "service.pid"
    observed = tmp_path / "tmpdir.txt"
    ready_fifo = tmp_path / "ready.fifo"
    task_tmp = tmp_path / "task-tmp"
    task_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(task_tmp))
    monkeypatch.setenv("LU_RUNTIME_TMP_ROOT", str(task_tmp))

    with _ready_channel(ready_fifo) as ready_fd:
        result = detach_session_task.main(
            [
                "--workdir",
                str(tmp_path),
                "--log-file",
                str(log_file),
                "--pid-file",
                str(pid_file),
                "--",
                "/bin/sh",
                "-c",
                (
                    f"printf '%s' \"${{TMPDIR-unset}}\" > {shlex.quote(str(observed))}; "
                    f"printf 'ready\\n' > {shlex.quote(str(ready_fifo))}; "
                    "exec sleep 60"
                ),
            ]
        )

        assert result == 0
        pid = int(capsys.readouterr().out.strip())
        try:
            _wait_for_ready(ready_fd, pid)
            assert observed.read_text(encoding="utf-8") == "unset"
        finally:
            _stop_process(pid)


def test_detach_resolves_a_relative_command_before_chdir(tmp_path: Path, capsys, monkeypatch) -> None:
    command_dir = tmp_path / "command"
    command_dir.mkdir()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    observed = tmp_path / "observed"
    ready_fifo = tmp_path / "ready.fifo"
    command = command_dir / "service"
    command.write_text(
        (
            "#!/bin/sh\n"
            f"printf '%s' \"$PWD\" > {shlex.quote(str(observed))}\n"
            f"printf 'ready\\n' > {shlex.quote(str(ready_fifo))}\n"
            "exec sleep 60\n"
        ),
        encoding="utf-8",
    )
    command.chmod(0o700)
    monkeypatch.chdir(command_dir)

    with _ready_channel(ready_fifo) as ready_fd:
        result = detach_session_task.main(
            [
                "--workdir",
                str(workdir),
                "--log-file",
                str(tmp_path / "service.log"),
                "--pid-file",
                str(tmp_path / "service.pid"),
                "--",
                "./service",
            ]
        )

        assert result == 0
        pid = int(capsys.readouterr().out.strip())
        try:
            _wait_for_ready(ready_fd, pid)
            assert observed.read_text(encoding="utf-8") == str(workdir)
        finally:
            _stop_process(pid)


def test_detach_does_not_report_a_pid_when_exec_fails(tmp_path: Path, capsys) -> None:
    log_file = tmp_path / "service.log"
    pid_file = tmp_path / "service.pid"
    broken_command = tmp_path / "broken-command"
    broken_command.write_text("#!/not/a/real/interpreter\n", encoding="utf-8")
    broken_command.chmod(0o700)

    with pytest.raises(SystemExit, match="detach failed: FileNotFoundError"):
        detach_session_task.main(
            [
                "--workdir",
                str(tmp_path),
                "--log-file",
                str(log_file),
                "--pid-file",
                str(pid_file),
                "--",
                str(broken_command),
            ]
        )

    assert capsys.readouterr().out == ""
    assert not pid_file.exists()


def test_detach_refuses_to_replace_a_live_service_pid_file(tmp_path: Path) -> None:
    log_file = tmp_path / "service.log"
    pid_file = tmp_path / "service.pid"
    pid_file.write_text(f"{os.getpid()}\n", encoding="ascii")

    with pytest.raises(SystemExit, match="refusing to replace live service PID file"):
        detach_session_task.main(
            [
                "--workdir",
                str(tmp_path),
                "--log-file",
                str(log_file),
                "--pid-file",
                str(pid_file),
                "--",
                "/bin/sh",
                "-c",
                "exec sleep 60",
            ]
        )
