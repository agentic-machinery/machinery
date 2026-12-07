"""pytest plugin for the test-prune evidence run: per-test coverage contexts and child-process spawns.

Loaded with ``-p prune_pytest_plugin`` (the evidence workflow copies this file next to pytest).
It does nothing unless ``PRUNE_COV_DATA`` names a data-file prefix. Then every process that runs
tests (each xdist worker, or the single process without xdist) starts ``coverage`` with branch
measurement over ``PRUNE_COV_SOURCE`` (comma-separated importable package names) and switches the
dynamic context to the test's node id for its setup, call and teardown. Code run during collection
or between tests is recorded under the empty context, which the analysis ignores.

Coverage cannot attribute a child process to the test that started it (tests here start children
with ``env -i`` and ``python -I``), so a test that starts any child has partial coverage. The plugin
records those node ids by wrapping ``_posixsubprocess.fork_exec`` (used by subprocess, asyncio and
multiprocessing), ``os.fork``, ``os.posix_spawn``/``posix_spawnp``, ``os.system`` and the ``os.exec*``
family. The analysis never treats such a test as covered by others.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

_current: list[str] = [""]
_spawned: set[str] = set()


def _mark() -> None:
    if _current[0]:
        _spawned.add(_current[0])


def _wrap(owner: Any, name: str) -> None:
    original = getattr(owner, name, None)
    if original is None or getattr(original, "_prune_wrapped", False):
        return

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _mark()
        return original(*args, **kwargs)

    wrapper._prune_wrapped = True  # type: ignore[attr-defined]
    setattr(owner, name, wrapper)


def _install_spawn_recorder() -> None:
    import _posixsubprocess
    import subprocess

    _wrap(_posixsubprocess, "fork_exec")
    # subprocess binds the function at import time; rebind its module global too.
    if hasattr(subprocess, "_fork_exec"):
        subprocess._fork_exec = _posixsubprocess.fork_exec  # type: ignore[attr-defined]
    for name in (
        "fork",
        "forkpty",
        "posix_spawn",
        "posix_spawnp",
        "system",
        "execv",
        "execve",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execvp",
        "execvpe",
    ):
        _wrap(os, name)


class _Recorder:
    def __init__(self, prefix: str, sources: list[str]) -> None:
        import coverage

        self.prefix = prefix
        self.cov = coverage.Coverage(
            data_file=prefix,
            data_suffix=True,
            branch=True,
            source_pkgs=sources,
            config_file=False,
        )
        # The sys.monitoring core disables each event after its first hit, so a line run by an
        # earlier test is never recorded for a later one: per-test contexts need the C tracer.
        self.cov.set_option("run:core", "ctrace")
        self.cov.start()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> Any:
        _current[0] = item.nodeid
        self.cov.switch_context(item.nodeid)
        try:
            return (yield)
        finally:
            _current[0] = ""
            self.cov.switch_context("")

    def finish(self) -> None:
        self.cov.stop()
        self.cov.save()
        record = f"{self.prefix}.spawned.{os.getpid()}.json"
        with open(record, "w", encoding="utf-8") as handle:
            json.dump(sorted(_spawned), handle)


_recorder: list[_Recorder] = []


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_setupnodes(config: pytest.Config, specs: list[Any]) -> None:
    # As in tests.yml: workers get the controller's isolated, no-bytecode interpreter flags.
    import shlex
    import sys

    for spec in specs:
        spec.python = shlex.join([sys.executable, "-I", "-B"])


def pytest_configure(config: pytest.Config) -> None:
    prefix = os.environ.get("PRUNE_COV_DATA", "")
    if not prefix:
        return
    sources = [part for part in os.environ.get("PRUNE_COV_SOURCE", "").split(",") if part]
    if not sources:
        raise pytest.UsageError("PRUNE_COV_DATA is set but PRUNE_COV_SOURCE names no package")
    # The xdist controller runs no test; only processes that run tests measure.
    is_controller = getattr(config.option, "numprocesses", None) and not hasattr(config, "workerinput")
    if is_controller:
        return
    _install_spawn_recorder()
    recorder = _Recorder(prefix, sources)
    _recorder.append(recorder)
    config.pluginmanager.register(recorder, "prune-recorder")


def pytest_unconfigure(config: pytest.Config) -> None:
    while _recorder:
        _recorder.pop().finish()
