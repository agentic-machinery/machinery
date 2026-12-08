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
measured, under that node id as a static context, and saved only while its worker still runs
that test, so a process that outlives its test (a forkserver, a server) credits no later test.

This is attribution only: a child's arcs are added to the test that started it, and a test that
starts a child (or has a child's arcs) stays ``unknown`` evidence, because code can run outside
any snapshot (exit-time handlers, audit hooks, children that are not Python). The one exception
is decided by the analysis from a flag recorded here: a start that certainly runs the system git
binary (the ``git`` a pytest worker finds on its PATH before its first test, matched by device and
inode, so a stand-in script named ``git`` never counts) runs none of the project's code. A child
saves at its ways out: ``atexit`` (registered before the program's code runs, so the program's
handlers run first), ``os._exit`` and before an ``exec``. A process made by ``os.fork`` starts its
own measurement under the same node id in an ``os.register_at_fork`` callback (registered before
the program's own callbacks), as coverage's ``patch = fork`` does; a ``subprocess`` child that
runs ``preexec_fn`` is left alone (no recorder file event before ``preexec_fn``). A process that
measures itself with coverage.py is left alone: one already measuring at start-up is not
measured, and once another measurement starts (coverage pauses ours) the hook never touches its
coverage again. No signal handler is installed (code under test checks its signal dispositions).

Every saving process writes ``<prefix>.process.<pid>.<random>.json``: its pid, its test (null for a
worker) and the children it started, as ``[node id, program, system git]``. A worker writes it
before its save, so a lost worker save leaves its tests without arcs (unknown) rather than with
arcs and no recorded start; a child writes it after its save. Starts are seen through
``_posixsubprocess.fork_exec`` (subprocess, asyncio, multiprocessing), ``os.fork``/``forkpty``,
``os.posix_spawn``/``posix_spawnp``, ``os.system`` and ``os.execv``/``execve``, which every other
``os.exec*`` calls. Inside the recorder's guard, the program name is read only from exact
``str``, ``bytes`` or standard ``pathlib`` values (a subclass could run code on conversion), and
the paths a start tries only from exact ``str`` or ``bytes``. Only ``fork_exec`` (its executable
list, and only without ``preexec_fn``, which runs Python in the child before its exec, or a change
of user or groups), ``posix_spawn`` and the exec primitives (their path) can be the system git,
through an absolute path with no symbolic link on it; ``os.fork``, ``os.system`` and
``posix_spawnp`` (the C library searches its own PATH) never are. The ``os``, ``json`` and
``stat`` functions the start recorder calls are bound when this module loads, so a test that
replaces them can neither raise through the recorder nor steer it.

Nothing here may raise into the code under test or write to a child's stdout or stderr: a
failure to record or measure only loses attribution.

PYTEST_DONT_REWRITE: the ``.pth`` hook imports this module before pytest can rewrite it (it has
no assertion to rewrite), and pytest would otherwise warn in every worker.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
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
# Processes whose start-up hook already ran (site can process one directory's .pth files twice).
_hooked: list[int] = []
# Set once per interpreter by _install_process_hooks.
_installed: list[bool] = []
# Threads inside a fork_exec that runs preexec_fn (Python in the forked child before its exec).
_python_exec_forks: list[int] = []
# Bound when this module loads, before the program's code runs. The start recorder runs inside
# the code under test, whose replacements (a test's monkeypatch) must neither raise through it nor
# decide whether a start runs the system git: C functions and plain str or bytes operations only.
_open = open
_dumps = json.dumps
_getpid = os.getpid
_replace = os.replace
_lstat = os.lstat
_access = os.access
_X_OK = os.X_OK
_S_ISREG = stat.S_ISREG
_S_ISLNK = stat.S_ISLNK
_FS_ENCODING = sys.getfilesystemencoding()
_FS_ERRORS = sys.getfilesystemencodeerrors()


def _write_atomic(path: str, text: str) -> None:
    temporary = f"{path}.{_getpid()}.partial"
    with _open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    _replace(temporary, path)


def _one_of(kind: type, *classes: type) -> bool:
    """``kind`` is one of ``classes`` by identity: ``in`` and ``==`` would run a metaclass's ``__eq__``."""
    return any(kind is cls for cls in classes)


def _program(value: Any) -> str:
    """Base name of the program a start runs (argv[0] or the path), for the report only.

    Exact ``str``, ``bytes`` and standard ``pathlib`` types only: a subclass may override what
    conversion calls (``encode``, ``__str__``, ``__fspath__``)."""
    if _one_of(type(value), list, tuple):
        value = value[0] if value else None
    kind = type(value)
    pathlib = sys.modules.get("pathlib")
    if kind is bytes:
        name = value.decode(_FS_ENCODING, _FS_ERRORS)
    elif kind is str:
        name = value
    elif pathlib is not None and _one_of(
        kind, pathlib.PurePath, pathlib.PurePosixPath, pathlib.Path, pathlib.PosixPath
    ):
        name = str(value)
    else:
        return "?"
    return name.rpartition("/")[2] or "?"


def _system_git() -> tuple[int, int] | None:
    """Device and inode of the git binary on this process's PATH, or None.

    Read by a pytest worker before its first test, so the PATH is the run's own, never one a test
    put a stand-in ``git`` on (the repository's own git shim is a shell script that runs Python)."""
    import shutil

    path = shutil.which("git")
    if path is None:
        return None
    status = os.stat(path)
    return (status.st_dev, status.st_ino)


def _runs_system_git(executables: Any, git: tuple[int, int] | None) -> bool:
    """The executable a start runs is the system git binary (same device and inode).

    ``executables`` are the paths the start tries in order, as ``_posixsubprocess`` does: the first
    regular file the process may execute is the one that runs (an exec of an earlier one fails and
    the next is tried). Each path is checked here, in the parent, so it must resolve the same way
    in the child: exact ``str`` or ``bytes``, absolute, no empty, ``.`` or ``..`` component and no
    symbolic link on it. A link can lead through ``/proc/self``, ``/proc/thread-self`` or
    ``/dev/fd``, which name each process's own state (the child has its own working directory and
    closes descriptors the parent holds). Anything else is False, as is an unknown git."""
    if git is None or not _one_of(type(executables), list, tuple):
        return False
    for path in executables:
        kind = type(path)
        separator: Any
        refused: tuple[Any, ...]
        if kind is str:
            separator, refused = "/", ("", ".", "..")
        elif kind is bytes:
            separator, refused = b"/", (b"", b".", b"..")
        else:
            return False
        parts = path.split(separator)
        if parts[0] or len(parts) < 2:
            return False
        prefix, status = parts[0], None
        for part in parts[1:]:
            if any(part == word for word in refused):
                return False
            prefix += separator + part
            try:
                status = _lstat(prefix)
            except OSError:
                # Missing or unreadable here and in the child alike: the exec tries the next path.
                status = None
                break
            except ValueError:
                # A NUL byte: no exec runs it.
                return False
            if _S_ISLNK(status.st_mode):
                return False
        if status is not None and _S_ISREG(status.st_mode) and _access(path, _X_OK):
            return (status.st_dev, status.st_ino) == git
    return False


def _no_exit_stop(event: str = "atexit") -> None:
    """Stands in for coverage's per-instance at-exit stop on our own instance (start_coverage)."""


class _Process:
    """This process's coverage, its current test and every child process it started."""

    def __init__(
        self,
        prefix: str,
        sources: list[str],
        directory: str,
        test: str,
        child: bool,
        worker: int,
        git: tuple[int, int] | None,
    ) -> None:
        self.prefix = prefix
        self.sources = sources
        self.directory = directory
        self.test = test
        self.child = child
        # The pytest worker whose current test this process runs for (its own pid for a worker).
        self.worker = worker
        # The system git binary (``_system_git``), as the run's first pytest worker found it.
        self.git = git
        self.spawns: list[list[str | bool]] = []
        self.finished_pid = 0
        # Set once another coverage.py measurement starts in this process: coverage keeps a stack of
        # collectors and pauses ours, so what we hold is incomplete, and touching ours while another
        # is on top makes coverage print to stdout. Abandoned: this image is no longer measured.
        self.displaced = False
        self.abandoned = False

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
                # Children then cannot place themselves (no attribution), never under a stale test.
                with contextlib.suppress(OSError):
                    os.unlink(path)

    def spawned(self, pid: int | None, program: Any, executables: Any = None, *, exec_: bool = False) -> None:
        """Record one start (never raises) as ``[node id, program, system git]``. ``program``
        returns the program's name for the report and ``executables`` the paths the start tries;
        both inspect the caller's arguments, so they run only here, inside the guard. The flag is
        true only when the start certainly runs the system git binary."""
        if not self.test:
            return
        start: list[str | bool] = [self.test, "?", False]
        self.spawns.append(start)
        try:
            start[1] = program()
            # After an exec the new image finds its test through the record that placed this process.
            if pid and self.directory and not exec_:
                record = _dumps({"test": self.test, "spawner": _getpid()})
                _write_atomic(f"{self.directory}/spawn/{pid}", record)
            if executables is not None:
                start[2] = _runs_system_git(executables(), self.git)
        except Exception:
            # The start is still counted (not as git); its child may go unattributed.
            return

    def restart_in_forked_child(self) -> None:
        """After ``os.fork`` in the child: measure this process on its own, as coverage's
        ``patch = fork`` does. The inherited coverage holds the parent's data and its open data
        file, which a forked process must not write; the parent's spawns are the parent's to report."""
        import coverage

        self.spawns = []
        self.finished_pid = 0
        if not self.test:
            return
        # A child of the test from here on (a worker's fork child included), never a worker.
        self.child = True
        # In memory only (finish reads the worker's current test again before it saves).
        if self.abandoned or self.displaced or coverage.Coverage.current() is not self.cov:
            self.abandoned = True
            return
        self.cov.stop()
        self.start_coverage()
        _install_exit_hooks(self)

    def finish(self) -> None:
        """Save coverage and write the process record, once per image."""
        pid = os.getpid()
        if self.finished_pid == pid:
            return
        if not self.child and pid != self.worker:
            # A worker's fork child forked between tests: not a worker.
            return
        self.finished_pid = pid
        if not self.child:
            # The record first: a lost save then leaves tests without arcs, never with arcs and no
            # recorded start. Not stopped: a stop while a test's own coverage is on top prints.
            self._write_record(pid)
            self.cov.save()
            if self.directory:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.directory, "worker", str(pid)))
            return
        # A child never raises or prints here (an atexit error would reach its stderr). One it may
        # not measure (displaced, abandoned, outlived its test) or whose save fails is not
        # attributed. Saved without a stop: a stop races another thread's Coverage.start.
        try:
            if not self._measuring():
                return
            self.cov.save()
            self._write_record(pid)
        except Exception:
            return

    def _write_record(self, pid: int) -> None:
        import json

        record = {"pid": pid, "test": self.test if self.child else None, "spawns": list(self.spawns)}
        temporary = f"{self.prefix}.partial.{pid}.{os.urandom(6).hex()}.json"
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        os.replace(temporary, f"{self.prefix}.process.{pid}.{os.urandom(6).hex()}.json")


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

    # Every wrapper calls the native function first and reads the program name only inside
    # spawned()'s guard: recording must not change the launch.
    def fork_exec(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        import _thread

        # preexec_fn (the last of 22 arguments) runs Python in the forked child before its exec:
        # that child is not restarted (_after_fork_in_child), so no recorder file event precedes it.
        python_child = bool(kwargs) or len(args) != 22 or args[21] is not None
        ident = _thread.get_ident()
        if python_child:
            _python_exec_forks.append(ident)
        try:
            pid = original(*args, **kwargs)
            # args[1] is subprocess's executable_list: the paths the child tries, in order. A child
            # that runs preexec_fn runs Python before its exec, so it is never only git; one that
            # changes its group, groups or user (args[17:20]) may find another path executable.
            same_user = not python_child and args[17] is None and args[18] is None and args[19] is None
            executables = (lambda: args[1]) if same_user else None
            process.spawned(pid, lambda: _program(args[0] if args else None), executables)
            return pid
        finally:
            if python_child:
                with contextlib.suppress(ValueError):
                    _python_exec_forks.remove(ident)

    def fork(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        result = original(*args, **kwargs)
        pid = result[0] if type(result) is tuple else result
        # The child restarted itself in the at-fork callback (_after_fork_in_child).
        if pid:
            process.spawned(pid, lambda: "fork")
        return result

    def posix_spawn(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        pid = original(*args, **kwargs)
        path = args[0] if args else kwargs.get("path")
        process.spawned(pid, lambda: _program(path), lambda: (path,))
        return pid

    def posix_spawnp(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # The C library searches its own PATH: never known to be git.
        pid = original(*args, **kwargs)
        path = args[0] if args else kwargs.get("path")
        process.spawned(pid, lambda: _program(path))
        return pid

    def system(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        process.spawned(None, lambda: "sh")
        return original(*args, **kwargs)

    def exec_(original: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # The process becomes another program: save what this image measured first.
        path = args[0] if args else kwargs.get("path")
        process.spawned(os.getpid(), lambda: _program(path), lambda: (path,), exec_=True)
        if process.child:
            process.finish()
        try:
            return original(*args, **kwargs)
        except BaseException:
            # Nothing is undone: this image goes on unmeasured.
            process.abandoned = True
            raise

    _wrap(_posixsubprocess, "fork_exec", fork_exec)
    # subprocess binds the function at import time; rebind its module global too.
    if hasattr(subprocess, "_fork_exec"):
        subprocess._fork_exec = _posixsubprocess.fork_exec  # type: ignore[attr-defined]
    _wrap(os, "fork", fork)
    _wrap(os, "forkpty", fork)
    _wrap(os, "posix_spawn", posix_spawn)
    _wrap(os, "posix_spawnp", posix_spawnp)
    _wrap(os, "system", system)
    for name in _EXEC_FUNCTIONS:
        _wrap(os, name, exec_)


def _finish_all() -> None:
    for process in list(_process):
        process.finish()


def _after_fork_in_child() -> None:
    """``os.register_at_fork`` callback: a forked child of a measuring process measures itself.

    Registered before the program's code runs, so it runs before any callback the program
    registers. A ``subprocess`` child about to run ``preexec_fn`` is left alone. It never raises
    (the interpreter would print the error)."""
    import _thread

    for process in list(_process):
        with contextlib.suppress(Exception):
            if _thread.get_ident() in _python_exec_forks:
                process.abandoned = True
                process.child = True
            else:
                process.restart_in_forked_child()


def _install_process_hooks() -> None:
    """Once per interpreter, before the program's code runs (the ``.pth`` hook in every process
    of the evidence run; ``pytest_configure`` without it): the at-exit save and the at-fork
    restart, each first in its order (at-fork children run callbacks in registration order,
    ``atexit`` in reverse)."""
    if _installed:
        return
    _installed.append(True)
    import atexit

    atexit.register(_finish_all)
    os.register_at_fork(after_in_child=_after_fork_in_child)


def _install_exit_hooks(process: _Process) -> None:
    """Save a measured child at ``os._exit`` too (normal exit: ``_finish_all``; exec: the spawn
    recorder).

    No signal handler: a program checks its signal dispositions (pytest_scratch arms its SIGTERM
    cleanup only over SIG_DFL), so a handler here would change the code under test. A child ended
    by a signal is not attributed.
    """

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
                # Started for a test that has ended already: not measured.
                return (current, pid) if current and test in (None, current) else None
        pid = parent
    return None


def child_startup(directory: str) -> None:
    """Measure this process under its test's node id, if a running test started it.

    Called from the evidence run's ``.pth`` file in every Python process of the test venv. Never
    raises and never prints: a process it cannot place or measure is not attributed.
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

        # The process measures itself (coverage's own .pth started it): leave it alone.
        if coverage.Coverage.current() is not None:
            return
        settings = json.loads(_read(os.path.join(directory, "settings.json")) or "{}")
        git = settings.get("git")
        process = _Process(
            settings["data"],
            settings["sources"],
            directory,
            placed[0],
            True,
            placed[1],
            (git[0], git[1]) if git else None,
        )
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
    try:
        git = _system_git()
    except OSError:
        git = None
    if directory:
        import json

        for part in ("worker", "spawn"):
            os.makedirs(os.path.join(directory, part), exist_ok=True)
        settings = {"data": prefix, "sources": sources, "git": git}
        _write_atomic(os.path.join(directory, "settings.json"), json.dumps(settings))
    _install_process_hooks()
    process = _Process(prefix, sources, directory, "", False, os.getpid(), git)
    process.start_coverage()
    _process.append(process)
    _install_spawn_recorder(process)
    config.pluginmanager.register(_Recorder(process), "prune-recorder")


def pytest_unconfigure(config: pytest.Config) -> None:
    while _process:
        _process.pop().finish()
