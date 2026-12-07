"""Per-test coverage for the test-prune evidence run, including the child processes a test starts.

Two entry points share this file.

The pytest plugin (``-p prune_pytest_plugin``; the evidence workflow copies this file into the
test venv) does nothing unless ``PRUNE_COV_DATA`` names a data-file prefix. Then every process
that runs tests (each xdist worker) starts ``coverage`` with branch measurement over
``PRUNE_COV_SOURCE`` (comma-separated importable package names) and switches the dynamic context
to the test's node id from ``pytest_runtest_logstart`` to ``pytest_runtest_logfinish`` (setup,
call and teardown). Code run during collection or between tests is recorded under the empty
context, which the analysis ignores.

The child hook (``child_startup``) is called by a ``.pth`` file the workflow writes into the test
venv, so it runs at the start of every Python process of that venv, ``python -I`` and ``env -i``
included (``site`` still reads ``.pth`` files; only ``-S`` skips them). Tests start children with
a scrubbed environment, so the test's identity cannot travel in an environment variable (the way
coverage's own ``patch = subprocess`` does). With ``PRUNE_CHILD_DIR`` set, the worker writes its
current node id to ``<dir>/worker/<pid>`` and, for every child it starts, the node id to
``<dir>/spawn/<child pid>``. A new process walks its own pid and then its ancestors through
``/proc``: the first spawn record whose spawner is that process's parent names its test, and the
first worker file names its worker (or the test, when no spawn record placed it). The process is
measured, under that node id as a static context, only while its worker still runs that test.

It saves at exit (``atexit``, ``os._exit`` or before an ``exec``; a failed exec is undone). It
installs no signal handler, which would change the code under test. A process made by
``os.fork`` (a worker's or a child's) drops the inherited measurement and starts its own under
the same node id, as coverage's ``patch = fork`` does. A process that measures itself with
coverage.py is left alone: one already measuring at start-up is not measured, and once another
measurement starts (coverage pauses ours) the hook never touches its coverage again.

Every measuring process writes ``<prefix>.process.<pid>.<random>.json``: its pid, its test (null
for a worker), its interpreter (real path) and the children it started, as ``[node id, child pid
or null, program, image]``. ``image`` is the real path of the program the start runs: the
executable, the absolute interpreter of a ``#!`` script, or the absolute COMMAND of ``env [-i]
[-u NAME] [NAME=VALUE]... COMMAND``; "" when it cannot be told. A child writes its record after
its data is saved; a worker writes it before, so a lost worker save leaves tests without arcs
(unknown) rather than with arcs and no spawn record.

``prune_evidence.py redundancy`` answers a start only with a measured process of the same test,
pid and interpreter as the start's image, so a later Python image cannot answer the start of a
program that ran before it (a shell that runs git, then execs Python). A test whose every start
is answered has complete coverage; any other child (a non-Python program such as git or bash,
another interpreter, a sandbox, a process ended by a signal or otherwise before it saved, one
that outlived its test or ran its own coverage) leaves the test's evidence unknown. Spawns are
seen through ``_posixsubprocess.fork_exec`` (subprocess, asyncio, multiprocessing),
``os.fork``/``forkpty``, ``os.posix_spawn``/``posix_spawnp``, ``os.system`` (no pid: never
answered) and ``os.execv``/``execve``, which every other ``os.exec*`` calls.

Nothing here may raise into the code under test or write to a child's stdout or stderr: a
failure to record or measure only leaves the test unknown.

PYTEST_DONT_REWRITE: the ``.pth`` hook imports this module before pytest can rewrite it (it has
no assertion to rewrite), and pytest would otherwise warn in every worker.
"""

from __future__ import annotations

import contextlib
import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

# Coverage warnings a measured child must never print: its stderr belongs to the test.
_QUIET_WARNINGS = [
    "already-imported",
    "couldnt-parse",
    "include-ignored",
    "module-not-imported",
    "module-not-measured",
    "module-not-python",
    "no-ctracer",
    "no-data-collected",
    "no-source",
    "no-sysmon",
    "no-sysmon-context",
]
# The exec primitives: os.execl, execle, execlp, execlpe, execvp and execvpe call these through the
# os module's globals, so wrapping them too would count one exec twice.
_EXEC_FUNCTIONS = ("execv", "execve")
# Ancestors a child walks before it gives up (pytest worker -> bash -> git -> hook -> python ...).
_MAX_ANCESTORS = 32

_process: list[_Process] = []


def _write_atomic(path: str, text: str) -> None:
    temporary = f"{path}.{os.getpid()}.partial"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def _text(value: Any) -> str:
    return os.fsdecode(value) if isinstance(value, (bytes, str, os.PathLike)) else str(value)


def _program(value: Any) -> str:
    """Base name of the program a spawn call runs (argv[0] or the path), for the report only."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return os.path.basename(_text(value)) or "?"


def _image(path: str) -> str:
    """Real path of the program an exec of ``path`` runs: the file, or the absolute interpreter of
    its ``#!`` line; "" when the interpreter is looked up on PATH (``#!/usr/bin/env name``)."""
    real = os.path.realpath(path)
    try:
        with open(real, "rb") as handle:
            head = handle.read(256)
    except OSError:
        return real
    if not head.startswith(b"#!"):
        return real
    words = head[2:].split(b"\n", 1)[0].split()
    if not words or not words[0].startswith(b"/"):
        return ""
    interpreter = os.path.realpath(os.fsdecode(words[0]))
    return "" if os.path.basename(interpreter) == "env" else interpreter


def _env_command(argv: list[str]) -> str:
    """The absolute COMMAND of ``env [-i] [-u NAME] [NAME=VALUE]... COMMAND [ARG]...``, else ""."""
    index = 1
    while index < len(argv) and argv[index].startswith("-"):
        option = argv[index]
        if option in ("-i", "--ignore-environment") or option.startswith("--unset="):
            index += 1
        elif option == "-u":
            index += 2
        elif option == "--":
            index += 1
            break
        else:
            return ""
    while index < len(argv) and "=" in argv[index]:
        index += 1
    return argv[index] if index < len(argv) and argv[index].startswith("/") else ""


def _started_image(path: str, argv: Any) -> str:
    """Real path of the program a start of ``path`` with ``argv`` runs first, or "" if unknown.

    coreutils ``env`` only replaces itself with COMMAND, so the image is COMMAND's.
    """
    image = _image(path)
    if os.path.basename(image) == "env":
        command = _env_command([_text(word) for word in argv or ()])
        return _image(command) if command else ""
    return image


def _resolve(name: str) -> str:
    """``name`` as ``posix_spawnp`` finds it on this process's PATH ("" when not found)."""
    if "/" in name:
        return name
    for directory in os.environ.get("PATH", os.defpath).split(os.pathsep):
        candidate = os.path.join(directory or ".", name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


class _Process:
    """This process's coverage, its current test and every child process it started."""

    def __init__(self, prefix: str, sources: list[str], directory: str, test: str, child: bool, worker: int) -> None:
        self.prefix = prefix
        self.sources = sources
        self.directory = directory
        self.test = test
        self.child = child
        # The pytest worker whose current test this process runs for (its own pid for a worker).
        self.worker = worker
        self.executable = os.path.realpath(sys.executable)
        self.spawns: list[list[Any]] = []
        self.reported = self._reported_before = 0
        self.finished_pid = 0
        # Set once another coverage.py measurement starts in this process: coverage keeps a stack of
        # collectors and pauses ours, so what we hold is incomplete, and touching ours while another
        # is on top makes coverage print to stdout. Abandoned: this process is not measured.
        self.displaced = False
        self.abandoned = False
        self._start_coverage()

    def _start_coverage(self) -> None:
        import coverage

        if self.child:
            _watch_other_coverage()
        self.cov = cov = coverage.Coverage(
            data_file=self.prefix,
            data_suffix=True,
            branch=True,
            source_pkgs=self.sources,
            config_file=False,
            # A child runs for one test: its node id is the static context of everything it records.
            context=self.test if self.child else None,
        )
        # The sys.monitoring core disables each event after its first hit, so a line run by an
        # earlier test is never recorded for a later one: per-test contexts need the C tracer.
        cov.set_option("run:core", "ctrace")
        cov.set_option("run:disable_warnings", _QUIET_WARNINGS)
        cov.start()

    def _measuring(self) -> bool:
        """Our coverage is ours to stop and save: not displaced, on top, its test still running."""
        import coverage

        if self.abandoned or self.displaced or coverage.Coverage.current() is not self.cov:
            return False
        try:
            with open(os.path.join(self.directory, "worker", str(self.worker)), encoding="utf-8") as handle:
                # A process that outlives its test (a forkserver, a server) would credit it with
                # work done for later tests.
                return handle.read() == self.test
        except OSError:
            return False

    def set_test(self, test: str) -> None:
        """Worker only: the node id now running ("" between tests)."""
        self.test = test
        self.cov.switch_context(test)
        if self.directory:
            path = os.path.join(self.directory, "worker", str(os.getpid()))
            try:
                _write_atomic(path, test)
            except OSError:
                # Children then cannot place themselves (unknown), never under a stale test.
                with contextlib.suppress(OSError):
                    os.unlink(path)

    def spawned(self, pid: int | None, program: str, image: Any, *, exec_: bool = False) -> list[Any] | None:
        """Record one start (never raises: a start that cannot be published stays unanswered)."""
        if not self.test:
            return None
        start = [self.test, pid, program, ""]
        self.spawns.append(start)
        try:
            start[3] = image() if callable(image) else image
            # After an exec the new image finds its test through the record that placed this process.
            if pid and self.directory and not exec_:
                import json

                record = json.dumps({"test": self.test, "spawner": os.getpid()})
                _write_atomic(os.path.join(self.directory, "spawn", str(pid)), record)
        except Exception:
            # The start stays unanswered, which keeps its test unknown.
            return start
        return start

    def restart_in_forked_child(self) -> None:
        """After ``os.fork`` in the child: measure this process on its own, as coverage's
        ``patch = fork`` does. The inherited coverage holds the parent's data and its open data
        file, which a forked process must not write; the parent's spawns are the parent's to report."""
        self.spawns = []
        self.reported = 0
        self.finished_pid = 0
        if not self.test:
            return
        if not self._measuring():
            self.abandoned = True
            return
        self.cov.stop()
        self.child = True
        self._start_coverage()
        _install_exit_hooks(self)

    def finish(self) -> str | None:
        """Save coverage and write the process record, once per process; the record's path."""
        pid = os.getpid()
        if self.finished_pid == pid:
            return None
        self.finished_pid = pid
        if not self.child:
            self._write_record(pid)
            self.cov.stop()
            self.cov.save()
            if self.directory:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.directory, "worker", str(pid)))
            return None
        # A child never raises or prints here (an atexit error would reach its stderr). A process
        # it may not measure, or whose save fails, leaves no record: its test stays unknown.
        try:
            if not self._measuring():
                return None
            self.cov.stop()
            self.cov.save()
            return self._write_record(pid)
        except Exception:
            return None

    def undo_exec(self, start: list[Any] | None, record: str | None) -> None:
        """The exec failed and this image goes on: as if it had not been tried."""
        with contextlib.suppress(Exception):
            if record:
                os.unlink(record)
                self.reported = self._reported_before
                self.finished_pid = 0
                self.cov.start()
            # By identity: an equal start earlier in the list may already be reported.
            for index in range(len(self.spawns) - 1, -1, -1):
                if self.spawns[index] is start:
                    del self.spawns[index]
                    break

    def _write_record(self, pid: int) -> str:
        import json

        spawns = self.spawns[self.reported :]
        record = {
            "pid": pid,
            "test": self.test if self.child else None,
            "executable": self.executable,
            "spawns": spawns,
        }
        stem = f"{self.prefix}.process.{pid}.{os.urandom(6).hex()}"
        temporary = f"{self.prefix}.partial.{pid}.{os.urandom(6).hex()}.json"
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        os.replace(temporary, f"{stem}.json")
        # Each record reports the starts since the previous one (a failed exec keeps the image going).
        self._reported_before, self.reported = self.reported, len(self.spawns)
        return f"{stem}.json"


def _wrap(owner: Any, name: str, after: Any) -> None:
    original = getattr(owner, name, None)
    if original is None or getattr(original, "_prune_wrapped", False):
        return

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return after(original, args, kwargs)

    wrapper._prune_wrapped = True  # type: ignore[attr-defined]
    setattr(owner, name, wrapper)


def _install_spawn_recorder(process: _Process) -> None:
    import _posixsubprocess
    import subprocess

    def fork_exec(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        pid = original(*args, **kwargs)
        argv = args[0] if args else ()

        def image() -> str:
            # The C code execs the first candidate that runs; the same test picks it here.
            for candidate in args[1] if len(args) > 1 and args[1] else ():
                path = os.fsdecode(candidate)
                if os.path.isfile(path) and os.access(path, os.X_OK):
                    return _started_image(path, argv)
            return ""

        process.spawned(pid, _program(argv), image)
        return pid

    def fork(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        result = original(*args, **kwargs)
        pid = result[0] if isinstance(result, tuple) else result
        if pid:
            process.spawned(pid, "fork", process.executable)
        else:
            # A failure leaves the child unmeasured (no record), which keeps its test unknown.
            with contextlib.suppress(Exception):
                process.restart_in_forked_child()
        return result

    def posix_spawn_with(search: bool) -> Any:
        def posix_spawn(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            pid = original(*args, **kwargs)
            path = _text(args[0] if args else kwargs.get("path", ""))
            argv = args[1] if len(args) > 1 else kwargs.get("argv", ())

            def image() -> str:
                found = _resolve(path) if search else path
                return _started_image(found, argv) if found else ""

            process.spawned(pid, _program(path), image)
            return pid

        return posix_spawn

    def system(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # os.system reports no pid: its shell can never be matched to a measurement.
        process.spawned(None, "sh", "")
        return original(*args, **kwargs)

    def exec_(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # The process becomes another program: save what this image measured, and require the
        # new image (same pid) to be measured too.
        path = _text(args[0] if args else "")
        argv = args[1] if len(args) > 1 else ()
        start = process.spawned(os.getpid(), _program(path), lambda: _started_image(path, argv), exec_=True)
        record = process.finish() if process.child else None
        try:
            return original(*args, **kwargs)
        except BaseException:
            process.undo_exec(start, record)
            raise

    _wrap(_posixsubprocess, "fork_exec", fork_exec)
    # subprocess binds the function at import time; rebind its module global too.
    if hasattr(subprocess, "_fork_exec"):
        subprocess._fork_exec = _posixsubprocess.fork_exec  # type: ignore[attr-defined]
    _wrap(os, "fork", fork)
    _wrap(os, "forkpty", fork)
    _wrap(os, "posix_spawn", posix_spawn_with(search=False))
    _wrap(os, "posix_spawnp", posix_spawn_with(search=True))
    _wrap(os, "system", system)
    for name in _EXEC_FUNCTIONS:
        _wrap(os, name, exec_)


def _install_exit_hooks(process: _Process) -> None:
    """Save a measured child at its ways out: normal exit and ``os._exit`` (exec: the spawn recorder).

    No signal handler: a program checks its signal dispositions (pytest_scratch arms its SIGTERM
    cleanup only over SIG_DFL), so a handler here would change the code under test. A child ended
    by a signal leaves no record, and its test stays unknown.
    """
    import atexit

    # Registered after coverage's own handler, so it runs first, while coverage still measures.
    atexit.register(process.finish)

    def exit_(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        for measured in _process:
            measured.finish()
        return original(*args, **kwargs)

    _wrap(os, "_exit", exit_)


def _watch_other_coverage() -> None:
    import coverage

    def start(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        for process in _process:
            if args and args[0] is not process.cov:
                process.displaced = True
        return original(*args, **kwargs)

    _wrap(coverage.Coverage, "start", start)


# --------------------------------------------------------------------------- child processes


def _parent_pid(pid: int) -> int:
    with open(f"/proc/{pid}/stat", "rb") as handle:
        stat = handle.read()
    # The command name can hold spaces and parentheses: fields restart after the last ')'.
    return int(stat[stat.rindex(b")") + 2 :].split()[1])


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _place_this_process(directory: str) -> tuple[str, int] | None:
    """(node id, worker pid) this process runs for, or None when no running test started it."""
    import json

    own = os.getpid()
    pid, test = own, None
    for _ in range(_MAX_ANCESTORS):
        if pid <= 1:
            return None
        parent = _parent_pid(pid)
        if test is None:
            spawn = _read(os.path.join(directory, "spawn", str(pid)))
            # A record left by an earlier process that had this pid names another spawner.
            if spawn is not None and json.loads(spawn)["spawner"] == parent:
                test = str(json.loads(spawn)["test"])
        if pid != own:
            current = _read(os.path.join(directory, "worker", str(pid)))
            if current is not None:
                # Started for a test that has ended already: not measured (its start stays unanswered).
                return (current, pid) if current and test in (None, current) else None
        pid = parent
    return None


def child_startup(directory: str) -> None:
    """Measure this process under its test's node id, if a running test started it.

    Called from the evidence run's ``.pth`` file in every Python process of the test venv. Never
    raises and never prints: a process it cannot place or measure stays unmeasured, which leaves
    its test's evidence unknown.
    """
    try:
        if _process or not os.path.isdir(directory):
            return
        placed = _place_this_process(directory)
        if placed is None:
            return
        import json

        import coverage

        # The process measures itself (coverage's own .pth started it): leave it alone.
        if coverage.Coverage.current() is not None:
            return
        settings = json.loads(_read(os.path.join(directory, "settings.json")) or "{}")
        process = _Process(settings["data"], settings["sources"], directory, placed[0], True, placed[1])
        _process.append(process)
        _install_spawn_recorder(process)
        _install_exit_hooks(process)
    except Exception:
        # A measurement failure must never change the child's behaviour.
        return


# --------------------------------------------------------------------------- pytest plugin


class _Recorder:
    def __init__(self, process: _Process) -> None:
        self.process = process

    def pytest_runtest_logstart(self, nodeid: str, location: Any) -> None:
        self.process.set_test(nodeid)

    def pytest_runtest_logfinish(self, nodeid: str, location: Any) -> None:
        self.process.set_test("")


class _IsolatedWorkers:
    def pytest_xdist_setupnodes(self, config: pytest.Config, specs: list[Any]) -> None:
        # As in tests.yml: workers get the controller's isolated, no-bytecode interpreter flags.
        import shlex

        for spec in specs:
            spec.python = shlex.join([sys.executable, "-I", "-B"])


def pytest_configure(config: pytest.Config) -> None:
    if config.pluginmanager.hasplugin("xdist"):
        config.pluginmanager.register(_IsolatedWorkers(), "prune-isolated-workers")
    prefix = os.environ.get("PRUNE_COV_DATA", "")
    if not prefix:
        return
    sources = [part for part in os.environ.get("PRUNE_COV_SOURCE", "").split(",") if part]
    if not sources:
        import pytest

        raise pytest.UsageError("PRUNE_COV_DATA is set but PRUNE_COV_SOURCE names no package")
    # The xdist controller runs no test; only processes that run tests measure.
    is_controller = getattr(config.option, "numprocesses", None) and not hasattr(config, "workerinput")
    if is_controller:
        return
    directory = os.environ.get("PRUNE_CHILD_DIR", "")
    if directory:
        import json

        for part in ("worker", "spawn"):
            os.makedirs(os.path.join(directory, part), exist_ok=True)
        _write_atomic(os.path.join(directory, "settings.json"), json.dumps({"data": prefix, "sources": sources}))
    process = _Process(prefix, sources, directory, "", False, os.getpid())
    _process.append(process)
    _install_spawn_recorder(process)
    config.pluginmanager.register(_Recorder(process), "prune-recorder")


def pytest_unconfigure(config: pytest.Config) -> None:
    while _process:
        _process.pop().finish()
