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

A placed child writes a ``started`` record before any of its program's code runs, then measures
itself and saves at exit (``atexit``, ``os._exit`` or before an ``exec``), and writes a ``finished``
record for the same image instance. Nothing is undone or resumed: after a failed exec the image
goes on unmeasured. It installs no signal handler, which would change the code under test. A
process made by ``os.fork`` (a worker's or a child's, ``subprocess``'s ``preexec_fn`` child
included) is a new image: an ``os.register_at_fork`` callback, registered before the program's
code runs and so before any of the program's callbacks, drops the inherited measurement and
starts its own under the same node id, as coverage's ``patch = fork`` does. The at-exit save is
registered then too, so the program's ``atexit`` handlers, inherited ones included, run before
it. A process that measures itself with coverage.py is left alone: one already measuring at
start-up is not measured, and once another measurement starts (coverage pauses ours) the hook
never touches its coverage again. A child never finishes while another thread is alive, while a
Python signal handler is set, after an audit hook was added, or at an ``os._exit`` or ``exec``
whose arguments the native call would convert by running program code: that code could run
after the save. Such an image still saves (its arcs are attributed) but its finished record
says it is not complete, so it answers no start. A child whose program adds an
audit hook does no more recorder file I/O (the hook would see it), and no process restarts a
fork child after an audit hook exists or before ``preexec_fn`` runs: those starts are recorded
unanswered.

Every record is ``<prefix>.process.<pid>.<random>.json``. A ``finished`` record gives the image
instance, its pid, its test (null for a worker), its binary (``/proc/self/exe``), a digest of its
``sys.orig_argv`` and the children it started, as ``[node id, child pid or null, program, image,
argv]``. ``image`` and ``argv`` name the first program image the start runs and a digest of the
argv it receives: the executable, the absolute interpreter of a ``#!`` script (with the argv the
kernel builds), or the absolute COMMAND of ``env [-i] [-u NAME] [NAME=VALUE]... COMMAND``; ""
when it cannot be told. Every image writes it after its data is saved. A worker also writes a ``started`` record
when it starts, so a worker that crashed or failed to save or record (its tests' starts and
in-process arcs lost, its tests' children still measured) stops the analysis. A
start in progress on another thread when a child finishes, or begun after, cannot be listed: the
first stops the finished record, the second writes a started record that is never finished.

``prune_evidence.py redundancy`` answers a start only with a finished image of the same test,
pid, image and argv, so a later Python image cannot answer the start of a program that ran before
it (a shell that runs git, or a Python started with -S, then an exec of Python), and a test with
any image started but not finished is unknown, so no image that ran unmeasured can be followed by
one that answers for it. A test whose every start is answered and every image finished has
complete coverage; any other child (a non-Python program such as git or bash, another
interpreter, a sandbox, a process ended by a signal or otherwise before it saved, one that outlived
its test or ran its own coverage) leaves the test's evidence unknown. Spawns are seen through
``_posixsubprocess.fork_exec`` (subprocess, asyncio, multiprocessing), ``os.fork``/``forkpty``,
``os.posix_spawn``/``posix_spawnp``, ``os.system`` (no pid: never answered) and
``os.execv``/``execve``, which every other ``os.exec*`` calls. Arguments are inspected only when
their type is exactly ``str``, ``bytes``, a standard ``pathlib`` path class or a ``list``/``tuple``
of them (any subclass could run code on conversion); any other start is never answered.

Nothing here may raise into the code under test or write to a child's stdout or stderr: a
failure to record or measure only leaves the test unknown.

PYTEST_DONT_REWRITE: the ``.pth`` hook imports this module before pytest can rewrite it (it has
no assertion to rewrite), and pytest would otherwise warn in every worker.
"""

from __future__ import annotations

import contextlib
import os
import sys
from typing import TYPE_CHECKING, Any, cast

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
# Processes whose start-up hook already ran (site can process one directory's .pth files twice).
_hooked: list[int] = []
# Set once per interpreter by _install_process_hooks; and once any audit hook is added after it.
_installed: list[bool] = []
_audit_hooks: list[bool] = []
# Threads inside a fork_exec that runs preexec_fn (Python in the forked child before its exec).
_python_exec_forks: list[int] = []


def _write_atomic(path: str, text: str) -> None:
    temporary = f"{path}.{os.getpid()}.partial"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def _bytes(value: Any) -> bytes | None:
    """``value`` as bytes when its type is exactly ``bytes``, ``str`` or a standard ``pathlib``
    path class; else None.

    Exact types only: any subclass may override what conversion calls (``encode``, ``__str__``,
    ``__fspath__``), and running a caller's code again could change what it sees.
    """
    kind = type(value)
    if kind is bytes:
        return bytes(value)
    if kind is str:
        return os.fsencode(value)
    pathlib = sys.modules.get("pathlib")
    if pathlib is not None and _one_of(kind, pathlib.PurePath, pathlib.PurePosixPath, pathlib.Path, pathlib.PosixPath):
        return os.fsencode(str(value))
    return None


def _one_of(kind: type, *classes: type) -> bool:
    """``kind`` is one of ``classes`` by identity: ``in`` and ``==`` would run a metaclass's ``__eq__``."""
    return any(kind is cls for cls in classes)


def _words(argv: Any) -> list[bytes] | None:
    """``argv`` as bytes when it is exactly a ``list`` or ``tuple`` of such values; else None."""
    if not _one_of(type(argv), list, tuple):
        return None
    words = [_bytes(word) for word in argv]
    return None if any(word is None for word in words) else words  # type: ignore[return-value]


def _program(value: Any) -> str:
    """Base name of the program a spawn call runs (argv[0] or the path), for the report only."""
    if _one_of(type(value), list, tuple):
        value = value[0] if value else None
    name = _bytes(value)
    return os.fsdecode(os.path.basename(name)) if name else "?"


def _argv_digest(argv: list[bytes]) -> str:
    import hashlib

    digest = hashlib.sha256()
    for word in argv:
        digest.update(len(word).to_bytes(8, "big") + word)
    return digest.hexdigest()


def _env_command(argv: list[bytes]) -> int | None:
    """Index of the absolute COMMAND in ``env [-i] [-u NAME] [NAME=VALUE]... COMMAND [ARG]...``."""
    index = 1
    while index < len(argv) and argv[index].startswith(b"-"):
        option = argv[index]
        if option in (b"-i", b"--ignore-environment") or option.startswith(b"--unset="):
            index += 1
        elif option == b"-u":
            index += 2
        elif option == b"--":
            index += 1
            break
        else:
            return None
    while index < len(argv) and b"=" in argv[index]:
        index += 1
    return index if index < len(argv) and argv[index].startswith(b"/") else None


def _launch(path: Any, argv: Any, cwd: Any = None, depth: int = 0) -> tuple[str, str]:
    """(real path, argv digest) of the first program image an exec of ``path`` with ``argv`` runs.

    The image is the file itself; for a ``#!`` script, its absolute interpreter, with the argv the
    kernel builds (interpreter, optional argument, script path, the script's arguments); for
    coreutils ``env``, its absolute COMMAND with the tail of argv. ("", "") when it cannot be told,
    which a measurement never answers. Only regular files are read, without blocking.
    """
    import stat

    name, words_ = _bytes(path), _words(argv)
    if name is None or not words_ or depth > 2:
        return "", ""
    if not os.path.isabs(name):
        base = os.getcwdb() if cwd is None else _bytes(cwd)
        if base is None:
            return "", ""
        name_at = os.path.join(base, name)
    else:
        name_at = name
    real = os.path.realpath(name_at)
    if not stat.S_ISREG(os.stat(real).st_mode):
        return "", ""
    handle = os.open(real, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        head = os.read(handle, 256)
    finally:
        os.close(handle)
    if head.startswith(b"#!"):
        # As the kernel reads it: the interpreter, then the rest of the line as one optional argument.
        parts = head[2:].split(b"\n", 1)[0].strip().split(None, 1)
        if not parts or not parts[0].startswith(b"/"):
            return "", ""
        script = [parts[0], *parts[1:], name, *words_[1:]]
        return _launch(parts[0], script, cwd, depth + 1)
    if os.path.basename(real) == b"env":
        index = _env_command(words_)
        return ("", "") if index is None else _launch(words_[index], words_[index:], cwd, depth + 1)
    return os.fsdecode(real), _argv_digest(words_)


def _resolve(name: bytes) -> bytes | None:
    """``name`` as ``posix_spawnp`` finds it on this process's PATH (None when not found)."""
    if b"/" in name:
        return name
    for directory in os.environb.get(b"PATH", os.fsencode(os.defpath)).split(b":"):
        candidate = os.path.join(directory or b".", name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _other_threads() -> bool:
    """Another ``threading`` thread is alive (threading forgets the parent's threads after a fork)."""
    threading = sys.modules.get("threading")
    return threading is not None and threading.active_count() > 1


def _signal_handlers() -> bool:
    """A Python signal handler is set: it could run between a save and the exit or exec."""
    signal = sys.modules.get("signal")
    if signal is None:
        return False
    for number in signal.valid_signals():
        handler = signal.getsignal(number)
        # By identity: a handler object's __eq__ is program code.
        if not any(handler is plain for plain in (None, signal.SIG_DFL, signal.SIG_IGN, signal.default_int_handler)):
            return True
    return False


def _plain_exec_args(args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    """``os.execv(path, argv)`` / ``os.execve(path, argv, env)`` arguments whose conversion runs no
    program code: an exact path (or fd), an exact argv, and an exact ``dict`` of exact strings or
    ``os.environ``/``os.environb`` themselves."""
    if kwargs or len(args) not in (2, 3):
        return False
    path, argv = args[0], args[1]
    if (_bytes(path) is None and type(path) is not int) or _words(argv) is None:
        return False
    if len(args) == 2:
        return True
    env = args[2]
    if env is os.environ or env is os.environb:
        return True
    return type(env) is dict and all(
        _one_of(type(key), str, bytes) and _one_of(type(value), str, bytes) for key, value in env.items()
    )


def _write_record(prefix: str, pid: int, record: dict[str, Any]) -> str:
    """Write one process record, ``<prefix>.process.<pid>.<random>.json``, whole or not at all."""
    import json

    stem = f"{prefix}.process.{pid}.{os.urandom(6).hex()}"
    temporary = f"{prefix}.partial.{pid}.{os.urandom(6).hex()}.json"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    os.replace(temporary, f"{stem}.json")
    return f"{stem}.json"


class _Process:
    """This process's coverage, its current test and every child process it started.

    A child (a process image placed under a test) writes a ``started`` record before any of its
    program's code runs and a ``finished`` record, with the same ``instance``, after its coverage
    is saved. A started image with no finished record (it was killed, displaced by another
    coverage, outlived its test, failed to save, re-executed after declining to measure, or
    started a child it could not publish) leaves its test unknown, whatever image answers the
    start that placed it.
    """

    def __init__(self, prefix: str, sources: list[str], directory: str, test: str, child: bool, worker: int) -> None:
        self.prefix = prefix
        self.sources = sources
        self.directory = directory
        self.test = test
        self.child = child
        # The pytest worker whose current test this process runs for (its own pid for a worker).
        self.worker = worker
        # This image as a start would name it: the binary the kernel runs and the argv it was given.
        self.executable = os.path.realpath("/proc/self/exe")
        self.argv = _argv_digest([os.fsencode(word) for word in sys.orig_argv])
        self.instance = os.urandom(8).hex()
        self.spawns: list[list[Any]] = []
        # One token per start in progress on any thread (list append and remove are atomic).
        self.launches: list[object] = []
        self.finished_pid = 0
        # A start after this image's finished record was written: one started record marks it.
        self.late = False
        # Set once another coverage.py measurement starts in this process: coverage keeps a stack of
        # collectors and pauses ours, so what we hold is incomplete, and touching ours while another
        # is on top makes coverage print to stdout. Abandoned: this image is no longer measured.
        self.displaced = False
        self.abandoned = False

    def write_started(self, instance: str | None = None) -> None:
        """This image's started record, before it measures (raises when it cannot). A worker's
        (test null) lets the analysis refuse a run that lost a worker's finished record."""
        record = {
            "state": "started",
            "instance": instance or self.instance,
            "pid": os.getpid(),
            "test": self.test if self.child else None,
            "executable": self.executable,
            "argv": self.argv,
        }
        _write_record(self.prefix, os.getpid(), record)

    def start_coverage(self) -> None:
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
        # Coverage registers its instance's _atexit (a stop) when it starts. Ours would run before
        # _finish_all (registered earlier) and stop the collector it must save while current. An
        # instance attribute replaces it before start: atexit.unregister would compare every
        # registered callback with ==, which runs the program's own __eq__.
        cov._atexit = _no_exit_stop  # type: ignore[method-assign]
        cov.start()

    def _measuring(self) -> bool:
        """Our coverage is ours to save: not displaced, on top, its test still running."""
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

    def launching(self) -> object:
        """Claim a start before it happens (never raises); ``launched`` releases the claim.

        A child's finished record lists the starts made before it. A start on another thread that
        is still in progress when the record is written, or that begins after it, cannot be listed:
        the first keeps the record from being written, the second writes a started record that is
        never finished (before the start), so either way the test stays unknown.
        """
        token = object()
        self.launches.append(token)
        if self.child and self.finished_pid == os.getpid() and not self.late and not _audit_hooks:
            with contextlib.suppress(Exception):
                self.write_started(os.urandom(8).hex())
                self.late = True
        return token

    def launched(self, token: object) -> None:
        with contextlib.suppress(ValueError):
            self.launches.remove(token)

    def spawned(self, pid: int | None, program: Any, launch: Any, *, exec_: bool = False) -> None:
        """Record one start (never raises: a start that cannot be published stays unanswered).

        ``program`` returns the program's name for the report; ``launch`` the (image, argv
        digest) of the first program image the start runs. Both inspect the caller's arguments,
        so they run only here, inside the guard.
        """
        if not self.test:
            return
        start = [self.test, pid, "?", "", ""]
        self.spawns.append(start)
        try:
            start[2] = program()
            # In a child whose program added an audit hook, the hook would see the inspection's and
            # the record's file events: the start stays unanswered and nothing is read or written.
            # (Such a child never finishes, so its test is unknown anyway.)
            if _audit_hooks and self.child:
                return
            start[3], start[4] = launch()
            # After an exec the new image finds its test through the record that placed this process.
            if pid and self.directory and not exec_:
                import json

                record = json.dumps({"test": self.test, "spawner": os.getpid()})
                _write_atomic(os.path.join(self.directory, "spawn", str(pid)), record)
        except Exception:
            # The start stays unanswered, which keeps its test unknown.
            return

    def restart_in_forked_child(self) -> None:
        """After ``os.fork`` in the child: measure this process on its own, as coverage's
        ``patch = fork`` does. The inherited coverage holds the parent's data and its open data
        file, which a forked process must not write; the parent's spawns are the parent's to report.
        This is a new image of the test: a started record first, and on any failure it stays
        abandoned (started, never finished)."""
        self.spawns = []
        self.launches = []
        self.finished_pid = 0
        self.late = False
        if not self.test:
            return
        import coverage

        # In memory only (finish reads the worker's current test again before it saves).
        measuring = not self.abandoned and not self.displaced and coverage.Coverage.current() is self.cov
        self.abandoned = True
        # A child image of the test from here on (a worker's fork child included), never a worker.
        self.child = True
        self.instance = os.urandom(8).hex()
        self.write_started()
        if not measuring:
            return
        self.cov.stop()
        self.start_coverage()
        _install_exit_hooks(self)
        self.abandoned = False

    def finish(self, plain: bool = True) -> None:
        """Save coverage and write the process record, once per image. ``plain``: the way out runs
        no program code after the save (an exact exit status or exec arguments)."""
        pid = os.getpid()
        if self.finished_pid == pid:
            return
        if not self.child and pid != self.worker:
            # A worker's fork child that is not a new image (forked between tests): not a worker.
            return
        self.finished_pid = pid
        if not self.child:
            # Saved first: a worker whose save or record fails has no finished record, and the
            # analysis refuses the run (its tests' starts, or their in-process arcs, are lost). Not
            # stopped: a stop while a test's own coverage is on top prints and raises.
            self.cov.save()
            self._write_finished(pid, True)
            if self.directory:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.directory, "worker", str(pid)))
            return
        # A child never raises or prints here (an atexit error would reach its stderr). One it may
        # not measure (displaced, abandoned, outlived its test) or whose save fails writes no
        # finished record. Otherwise it saves (its arcs are attributed to its test) and records
        # whether it is complete: not when a start is in progress, an audit hook was added, another
        # thread is alive, a Python signal handler is set or the way out converts arguments by
        # running program code, since code run after the snapshot is not measured. Only a complete
        # image answers a start or finishes its started record. Coverage is saved without being
        # stopped: a stop would race another thread's Coverage.start (coverage prints to stdout).
        try:
            if not self._measuring():
                return
            complete = plain and not (self.launches or _audit_hooks or _other_threads() or _signal_handlers())
            self.cov.save()
            self._write_finished(pid, complete)
        except Exception:
            return

    def _write_finished(self, pid: int, complete: bool) -> None:
        record = {
            "state": "finished",
            "complete": complete,
            "instance": self.instance,
            "pid": pid,
            "test": self.test if self.child else None,
            "executable": self.executable,
            "argv": self.argv,
            "spawns": list(self.spawns),
        }
        _write_record(self.prefix, pid, record)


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

    # Every wrapper claims the start, calls the native function, and inspects its arguments only
    # inside spawned()'s guard, exact types only: recording must not change the launch.
    def fork_exec(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        import _thread

        token = process.launching()
        # preexec_fn (the last of 22 arguments) runs Python in the child before its exec, outside
        # any measurement: such a start is never answered, and the child is not restarted.
        python_child = kwargs or len(args) != 22 or args[21] is not None
        ident = _thread.get_ident()
        if python_child:
            _python_exec_forks.append(ident)
        try:
            pid = original(*args, **kwargs)

            def launch() -> tuple[str, str]:
                # The C code execs the first candidate that runs, resolved from the child's cwd.
                cwd = args[4] if len(args) > 4 else None
                candidates = args[1] if len(args) > 1 else None
                base = os.getcwdb() if cwd is None else _bytes(cwd)
                if not _one_of(type(candidates), list, tuple) or base is None:
                    return "", ""
                for candidate in cast("list[Any]", candidates):
                    name = _bytes(candidate)
                    if name is None:
                        return "", ""
                    at = os.path.join(base, name)
                    if os.path.isfile(at) and os.access(at, os.X_OK):
                        return _launch(name, args[0], cwd)
                return "", ""

            process.spawned(
                pid, lambda: _program(args[0] if args else None), (lambda: ("", "")) if python_child else launch
            )
            return pid
        finally:
            if python_child:
                with contextlib.suppress(ValueError):
                    _python_exec_forks.remove(ident)
            process.launched(token)

    def fork(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        token = process.launching()
        try:
            result = original(*args, **kwargs)
            pid = result[0] if type(result) is tuple else result
            # The child restarted itself in the at-fork callback (_after_fork_in_child).
            if pid:
                # A child of a process with audit hooks is not restarted (_after_fork_in_child).
                process.spawned(
                    pid, lambda: "fork", lambda: ("", "") if _audit_hooks else (process.executable, process.argv)
                )
            return result
        finally:
            process.launched(token)

    def posix_spawn_with(search: bool) -> Any:
        def posix_spawn(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            token = process.launching()
            try:
                pid = original(*args, **kwargs)
                path = args[0] if args else kwargs.get("path")
                argv = args[1] if len(args) > 1 else kwargs.get("argv")

                def launch() -> tuple[str, str]:
                    name = _bytes(path)
                    found = (_resolve(name) if search else name) if name is not None else None
                    return _launch(found, argv) if found is not None else ("", "")

                process.spawned(pid, lambda: _program(path), launch)
                return pid
            finally:
                process.launched(token)

        return posix_spawn

    def system(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # os.system reports no pid: its shell can never be matched to a measurement.
        token = process.launching()
        try:
            process.spawned(None, lambda: "sh", lambda: ("", ""))
            return original(*args, **kwargs)
        finally:
            process.launched(token)

    def exec_(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # The process becomes another program: save what this image measured, and require the
        # new image (same pid) to be measured too.
        path = args[0] if args else kwargs.get("path")
        argv = args[1] if len(args) > 1 else kwargs.get("argv")
        token = process.launching()
        try:
            process.spawned(os.getpid(), lambda: _program(path), lambda: _launch(path, argv), exec_=True)
        finally:
            process.launched(token)
        # The native call converts path, argv and env after the save: only exact standard types
        # run no program code there (os.environ's mapping is the standard library's). Otherwise
        # the image is not complete.
        if process.child:
            process.finish(_plain_exec_args(args, kwargs))
        try:
            return original(*args, **kwargs)
        except BaseException:
            # Nothing is undone: the finished record lists this exec, which no image answers, so
            # the test stays unknown; this image goes on unmeasured (os.execvp tries each PATH entry).
            process.abandoned = True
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


def _finish_all() -> None:
    for process in list(_process):
        process.finish()


def _after_fork_in_child() -> None:
    """``os.register_at_fork`` callback: a forked child of a measuring process is a new image.

    Registered before the program's code runs, so it runs before any callback the program
    registers; it also runs in a ``subprocess`` child before ``preexec_fn``, whose image then
    execs without finishing (unknown). It never raises (the interpreter would print the error).
    """
    import _thread

    for process in list(_process):
        with contextlib.suppress(Exception):
            if _audit_hooks or _thread.get_ident() in _python_exec_forks:
                # No restart and no file event the program could see (its audit hooks, or code in
                # preexec_fn): the parent recorded this start unanswerable, so the test is unknown.
                process.abandoned = True
            else:
                process.restart_in_forked_child()


def _add_audit_hook(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # An audit hook runs during and after a child's save (the save's own file events, os.exec):
    # code it runs then is not measured, so no child image of this process can finish.
    _audit_hooks.append(True)
    return original(*args, **kwargs)


def _no_exit_stop(event: str = "atexit") -> None:
    """Stands in for coverage's per-instance at-exit stop on our own instance (start_coverage)."""


def _install_process_hooks() -> None:
    """Once per interpreter, before the program's code runs (the ``.pth`` hook in every process
    of the evidence run; ``pytest_configure`` without it): the at-exit save, the at-fork restart
    and the audit-hook watch.
    Each is first in its order, so the program's own callbacks run while a measurement is current:
    at-fork children run callbacks in registration order, ``atexit`` in reverse."""
    if _installed:
        return
    _installed.append(True)
    import atexit

    atexit.register(_finish_all)
    os.register_at_fork(after_in_child=_after_fork_in_child)
    _wrap(sys, "addaudithook", _add_audit_hook)


def _install_exit_hooks(process: _Process) -> None:
    """Save a measured child at ``os._exit`` too (normal exit: ``_finish_all``; exec: the spawn
    recorder).

    No signal handler: a program checks its signal dispositions (pytest_scratch arms its SIGTERM
    cleanup only over SIG_DFL), so a handler here would change the code under test. A child ended
    by a signal leaves no record, and its test stays unknown.
    """

    def exit_(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # Any other status runs Python in the native call (__index__) after a save, or fails (not a
        # C int) and the program goes on: no save here. If it exits, the image never finishes; if
        # it goes on, it finishes at its real way out.
        if len(args) == 1 and not kwargs and type(args[0]) is int and -(2**31) <= args[0] < 2**31:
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
        if _process or os.getpid() in _hooked or not os.path.isdir(directory):
            return
        _hooked.append(os.getpid())
        _install_process_hooks()
        placed = _place_this_process(directory)
        if placed is None:
            return
        import json

        import coverage

        settings = json.loads(_read(os.path.join(directory, "settings.json")) or "{}")
        process = _Process(settings["data"], settings["sources"], directory, placed[0], True, placed[1])
        # Placed: from here on this image must finish, or its test stays unknown.
        process.write_started()
        # The process measures itself (coverage's own .pth started it): leave it alone, unfinished.
        if coverage.Coverage.current() is not None:
            return
        process.start_coverage()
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
    _install_process_hooks()
    process = _Process(prefix, sources, directory, "", False, os.getpid())
    process.write_started()
    process.start_coverage()
    _process.append(process)
    _install_spawn_recorder(process)
    config.pluginmanager.register(_Recorder(process), "prune-recorder")


def pytest_unconfigure(config: pytest.Config) -> None:
    while _process:
        _process.pop().finish()
