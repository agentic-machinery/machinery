"""One T3 Code seat as a named service of our user manager, joined by pipes.

Each start has a number in the seat's private record. The first program in the
service is our starter. It enters only with the valid number and then becomes
Claude, so a start that arrives late never runs Claude. A seat has ended when
its door is closed and both the service manager and the kernel find nothing
left. Every other answer, or none, means not ended.
"""

from __future__ import annotations

import fcntl
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.orchestration.task_family.storage import atomic_write_json

SLICE = "lu-t3-seats.slice"
STOP_SIGNALS = frozenset({signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
# The user manager may add its own. Only what T3 Code passed on may choose the account.
SIGN_IN_VARIABLES = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
)  # fmt: skip
# Set by systemd for the caller's own service, or by the shell. They say nothing about the seat.
_CALLER_ONLY = re.compile(
    r"_|SHLVL|PWD|OLDPWD|INVOCATION_ID|JOURNAL_STREAM|NOTIFY_SOCKET|MAINPID|MANAGERPID.*|SYSTEMD_.*|LISTEN_.*"
    r"|WATCHDOG_.*|MEMORY_PRESSURE_.*|(RUNTIME|STATE|CACHE|LOGS|CONFIGURATION|CREDENTIALS)_DIRECTORY"
    r"|DBUS_SESSION_BUS_ADDRESS|XDG_RUNTIME_DIR"
)


class UnitError(RuntimeError):
    """The end of a seat's service is not proved, or a start is not allowed."""


class SeatBusy(UnitError):
    """A launcher is alive for this seat."""


def manager_environment(source: Mapping[str, str] = os.environ) -> dict[str, str]:
    """T3's service has no session variables. Our user manager is always at this address."""
    runtime = f"/run/user/{os.getuid()}"  # not-a-parameter: fixed by systemd-logind for every user
    env = {key: value for key, value in source.items() if key != "DBUS_SESSION_BUS_ADDRESS"}
    return {**env, "XDG_RUNTIME_DIR": runtime}


def systemctl(timeout: float, *args: str) -> str:
    try:
        return subprocess.run(
            ["systemctl", "--user", *args],
            env=manager_environment(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise UnitError("no answer from the user manager") from exc


def show(timeout: float, unit: str, *properties: str) -> dict[str, str]:
    answer = systemctl(timeout, "show", unit, "--property=" + ",".join(properties))
    facts = dict(line.partition("=")[::2] for line in answer.splitlines())
    if facts.keys() != set(properties):
        raise UnitError("incomplete answer from the user manager")
    return facts


def _boot() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


@dataclass(frozen=True)
class Start:
    """The newest start of a seat. Only ``reserved`` can become ``started``. ``closed`` admits nothing."""

    number: int = 0
    state: str = "closed"
    invocation: str = ""
    boot: str = ""
    group: str = ""


def _pause() -> None:
    """One step of a wait that its caller bounds with a deadline."""
    # nosemgrep: python.lang.best-practice.arbitrary-sleep
    time.sleep(0.05)  # not-a-parameter: step of a bounded poll, no policy depends on it


@contextmanager
def _lock(path: Path, wait: float, allowed: Callable[[], None] = lambda: None) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            allowed()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SeatBusy("seat already has a launcher") from None
                _pause()  # flock has no timed wait
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class SeatUnit:
    seat: str
    folder: Path
    timeout: float
    stop_seconds: int
    slice: str = SLICE

    @classmethod
    def of(cls, stream: str, database: Path, timeout: float, stop_seconds: int, slice: str = SLICE) -> SeatUnit:
        match = re.fullmatch(r"epic:([1-9][0-9]*)", stream)
        if not match:
            raise UnitError("no service name for this seat")
        folder = database.parent / f"t3-seat-{match[1]}"
        folder.mkdir(mode=0o700, exist_ok=True)
        return cls(match[1], folder, timeout, stop_seconds, slice)

    @property
    def name(self) -> str:
        return f"lu-t3-seat-{self.seat}.service"

    @contextmanager
    def admission(self, wait: float, allowed: Callable[[], None] = lambda: None) -> Iterator[None]:
        """Held by a launcher for its whole life. Only its holder may start, stop or judge this seat.

        ``allowed`` raises when waiting has become pointless.
        """
        with _lock(self.folder / "launcher.lock", wait, allowed):
            yield

    def bar(self) -> None:
        """No launcher starts Claude from now on, also after a reboot. One already past its check is stopped."""
        (self.folder / "ended").touch(mode=0o600)

    def unbar(self) -> None:
        (self.folder / "ended").unlink(missing_ok=True)

    def refuse_barred(self) -> None:
        try:
            (self.folder / "ended").lstat()
        except FileNotFoundError:
            return
        raise UnitError("this seat was ended by hand and must be opened first")

    @contextmanager
    def _record(self) -> Iterator[Start]:
        path = self.folder / "start.json"
        with _lock(self.folder / "start.lock", self.timeout):
            try:
                data = json_depth.loads(path.read_text(), max_depth=1)
            except FileNotFoundError:
                data = asdict(Start())
            except (OSError, ValueError) as exc:
                raise UnitError("unreadable start record") from exc
            # A field that is missing must not fall back to the state of a seat that never started.
            if not isinstance(data, dict) or data.keys() != asdict(Start()).keys():
                raise UnitError("unreadable start record")
            start = Start(**data)
            if type(start.number) is not int or start.state not in ("reserved", "started", "closed"):
                raise UnitError("unreadable start record")
            yield start

    def _write(self, start: Start) -> None:
        atomic_write_json(self.folder / "start.json", asdict(start))

    def _reserve(self) -> int:
        with self._record() as start:
            if start.state != "closed":
                raise UnitError("the last start is not settled")
            self._write(Start(start.number + 1, "reserved"))
            return start.number + 1

    def enter(self, number: int) -> None:
        """Called by the starter inside the service, in one step with every other use of the record."""
        invocation = os.environ["INVOCATION_ID"]
        # A value handed down by a caller would name the caller's service, not this one.
        if show(self.timeout, self.name, "InvocationID")["InvocationID"] != invocation:
            raise UnitError("systemd names another start")
        with self._record() as start:
            if (start.number, start.state) != (number, "reserved"):
                raise UnitError("this start came too late")
            (group,) = [
                line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")
            ]
            if not group.endswith("/" + self.name):
                raise UnitError("not inside the service of this seat")
            self._write(replace(start, state="started", invocation=invocation, boot=_boot(), group=group))

    def _empty(self, start: Start) -> bool:
        facts = show(self.timeout, self.name, "ActiveState", "Job")
        if facts["ActiveState"] not in ("inactive", "failed") or facts["Job"] not in ("", "0"):
            return False
        # A manager that lost its table would also answer inactive, so the kernel must agree.
        # A closed start that never entered has run nothing of ours. Another boot has ended all.
        if not start.group or start.boot != _boot():
            return True
        group = Path("/sys/fs/cgroup") / start.group.lstrip("/")
        try:
            Path("/sys/fs/cgroup/cgroup.controllers").read_text()
            events = (group / "cgroup.events").read_text()
        except FileNotFoundError:
            return Path("/sys/fs/cgroup/cgroup.controllers").exists() and not group.exists()
        return "populated 0" in events.splitlines()

    def end(self) -> str:
        """Close the door, stop what is left and return systemd's result only with proof. Needs admission."""
        with self._record() as start:
            closed = replace(start, state="closed")
            if closed != start:
                self._write(closed)
        deadline = time.monotonic() + self.stop_seconds + self.timeout
        while True:
            try:
                if self._empty(closed):
                    facts = show(self.timeout, self.name, "ActiveState", "Result")
                    if facts["ActiveState"] == "failed":
                        systemctl(self.timeout, "reset-failed", self.name)
                    return facts["Result"]
                systemctl(self.stop_seconds + self.timeout, "stop", self.name)
            except UnitError, OSError:
                pass  # unknown is never gone
            if time.monotonic() >= deadline:
                raise UnitError("the service of this seat has not ended")
            _pause()  # the kernel empties a process group a moment after systemd's answer

    def run(self, command: list[str], env: Mapping[str, str], *, sign_in: str, memory: int) -> int:
        """Run once after end(). The caller blocks STOP_SIGNALS and SIGCHLD, and calls end() afterwards.

        A late starter of a dead launcher can hold the name for a moment, and ours is then refused
        before it enters. Claude has read nothing in that case, so one more try follows the proof.
        """
        status, stopped = self._run(command, env, sign_in, memory)
        with self._record() as start:
            entered = start.state != "reserved"
        if entered or stopped:
            return status
        self.end()
        return self._run(command, env, sign_in, memory)[0]

    def _run(self, command: list[str], env: Mapping[str, str], sign_in: str, memory: int) -> tuple[int, bool]:
        if not show(self.timeout, self.slice, "MemoryMax")["MemoryMax"].isdigit():
            raise UnitError("the seats have no common memory limit")
        names = [
            name for name in env if re.fullmatch(r"[A-Za-z_]\w*", name, re.ASCII) and not _CALLER_ONLY.fullmatch(name)
        ]
        properties = {
            "ExitType": "main",
            "KillMode": "control-group",
            "TimeoutStopSec": self.stop_seconds,
            "MemoryMax": f"{memory}M",
            "OOMPolicy": "kill",
            "UnsetEnvironment": " ".join(name for name in SIGN_IN_VARIABLES if name not in names),
        }
        argv = [
            "systemd-run", "--user", "--pipe", "--wait", "--quiet", "--same-dir", "--expand-environment=no",
            f"--unit={self.name}", f"--slice={self.slice}", f"--description=T3 Code seat {self.seat}",
            *(f"--property={key}={value}" for key, value in properties.items()),
            # Values travel in our environment. Command lines are visible to every user.
            *(f"--setenv={name}" for name in names),
            "--", sys.executable, "-I", "-m", "lu_machinery.session_streams.t3_start",
            str(self.folder), str(self._reserve()), sign_in, *command,
        ]  # fmt: skip
        # No shell. Every word before the Claude command is ours, and T3 Code chose that command already.
        child = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            argv, env=manager_environment(env)
        )
        while (status := child.poll()) is None:
            received = signal.sigwait(STOP_SIGNALS | {signal.SIGCHLD})
            if received in STOP_SIGNALS:
                return 128 + received, True
        return status, False
