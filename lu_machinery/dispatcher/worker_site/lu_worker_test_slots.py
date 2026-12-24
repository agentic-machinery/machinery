"""The test-slot plugin of a dispatched worker's pytest runs (#3227).

``environment.child_env`` puts this directory, and nothing else, on a write worker's ``PYTHONPATH``. The metadata
beside this file registers :data:`plugin` as a pytest entry point, so every pytest the worker starts takes host
test slots, whatever the repository's own ``addopts`` say.

It is an entry point, not ``PYTEST_PLUGINS``: pytest aborts when a named plugin cannot be imported, which broke
every nested run with its own ``PYTHONPATH`` (#8795). A run that does not see this directory sees no entry point
either and starts normally. The entry point carries the plugin's module name, so pytest
loads the plugin once where ``addopts`` name it too.

It also gives each pytest process a memory limit (#3162): a test that grows without end then fails by itself with a
``MemoryError``, and the other tests go on. All else a worker starts has only the worker's own limit, because the
kernel counts reserved memory here and Node and the provider CLIs reserve far more than they use.
"""

import contextlib
import sys
import traceback
from collections.abc import Generator
from pathlib import Path
from resource import RLIM_INFINITY, RLIMIT_DATA, getrlimit, setrlimit  # by name: a test may patch the module
from types import ModuleType
from typing import Any


def __getattr__(name: str) -> ModuleType:
    """:data:`plugin`, this module, resolved when pytest loads the entry point. Only then is pytest importable."""
    if name != "plugin":
        raise AttributeError(name)
    import pytest

    pytest.hookimpl(trylast=True)(pytest_load_initial_conftests)  # after pytest itself has loaded the conftests
    pytest.hookimpl(wrapper=True)(free_after_phase)
    pytest.hookimpl(wrapper=True)(pytest_runtest_makereport)
    pytest.hookimpl(wrapper=True)(pytest_make_collect_report)
    limit_memory()  # before any conftest file of the repository runs
    return sys.modules[__name__]


def pytest_load_initial_conftests(early_config, parser, args) -> None:
    """Add the slot plugin once the repository's conftest files have set ``sys.path``.

    Pytest loads entry points first. Importing ``lu_machinery`` there would bind the installed copy, and a worker
    on a machinery checkout would then test that copy instead of its own edits.
    """
    if "lu_machinery" not in sys.modules and (early_config.rootpath / "lu_machinery").is_dir():
        sys.path.insert(0, str(early_config.rootpath))  # a run without conftest files
    try:
        from lu_machinery.ci import pytest_dispatch_cap
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] != "lu_machinery":
            raise
        return  # pytest_cmdline_main says so: pytest captures output here
    early_config.pluginmanager.register(pytest_dispatch_cap, "lu_worker_test_slots")
    pytest_dispatch_cap.pytest_load_initial_conftests(early_config, parser, args)


def worker_cap() -> int | None:
    """The memory limit of this worker's cgroup in bytes, or None on a host that sets none."""
    try:
        group = Path("/proc/self/cgroup").read_text(encoding="utf-8").strip().removeprefix("0::")
        value = Path(f"/sys/fs/cgroup{group}/memory.max").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return int(value) if value.isdecimal() else None


def limit_memory() -> None:
    """Allow this process, and each one it starts, half of the worker's cap: a run has at most two test processes."""
    if (cap := worker_cap()) is None:
        return
    soft, hard = getrlimit(RLIMIT_DATA)
    limit = cap // 2
    if soft == RLIM_INFINITY or soft > limit:
        setrlimit(RLIMIT_DATA, (limit, hard))


def chain(error: BaseException) -> list[BaseException]:
    """``error`` and every exception behind it or in its groups."""
    related: dict[int, BaseException] = {}
    todo: list[BaseException | None] = [error]
    while todo:
        if (each := todo.pop()) is None or id(each) in related:
            continue
        related[id(each)] = each
        todo += [each.__cause__, each.__context__, *(each.exceptions if isinstance(each, BaseExceptionGroup) else ())]
    return list(related.values())


def free_what_grew(error: BaseException) -> bool:
    """Drop what the frames of a MemoryError hold, also of one in the chain or group of ``error``. Say if there was one.

    It comes before pytest reports ``error``: nothing is left to report it with, and the next test would fail too.
    """
    with contextlib.suppress(MemoryError):  # no memory left even to look
        if not any(isinstance(each, MemoryError) for each in chain(error)):
            return False
    limits = getrlimit(RLIMIT_DATA)
    setrlimit(RLIMIT_DATA, (limits[1], limits[1]))  # freeing needs some memory itself
    try:
        for each in chain(error):
            for frame, _ in traceback.walk_tb(each.__traceback__):
                if frame.f_code.co_name == "<module>" and frame.f_globals.get("__name__") not in sys.modules:
                    frame.f_globals.clear()  # a module that failed to import
            traceback.clear_frames(each.__traceback__)
        return True
    finally:
        setrlimit(RLIMIT_DATA, limits)


def free_after_phase() -> Generator[None, Any, Any]:
    """Free it as soon as the phase of the test ends."""
    __tracebackhide__ = True
    try:
        return (yield)
    except BaseException as error:
        free_what_grew(error)
        raise


pytest_runtest_setup = pytest_runtest_call = pytest_runtest_teardown = free_after_phase


def name_limit(report: Any) -> Any:
    limit = getrlimit(RLIMIT_DATA)[0]
    if limit != RLIM_INFINITY:
        report.sections.append(("memory limit", (
            f"MemoryError: a test process has a memory limit of {limit // 1024**2} MiB here. Do not raise the limit: find what "
            "grows in this test. Run one test process at a time and name this test.")))
    return report


def pytest_runtest_makereport(item: Any, call: Any) -> Generator[None, Any, Any]:
    """Name the limit in the report of a test that ran into it."""
    # unittest keeps the errors of its tests in `_excinfo`, where pytest takes them from after this line.
    failures = [call.excinfo, *(getattr(item, "_excinfo", None) or ())]
    grew = [free_what_grew(failure.value) for failure in failures if failure is not None]
    report = yield
    return name_limit(report) if any(grew) else report


def pytest_make_collect_report(collector: Any) -> Generator[None, Any, Any]:
    """The same for a test file that grows while it is imported. No hook runs between that and its report."""
    grew = False
    collect = collector.collect

    def collect_and_free() -> list[Any]:
        nonlocal grew
        __tracebackhide__ = True
        try:
            return list(collect())
        except BaseException as error:
            grew = free_what_grew(error)
            raise

    collector.collect = collect_and_free
    try:
        report = yield
    finally:
        del collector.collect
    return name_limit(report) if grew else report


def pytest_cmdline_main() -> None:
    if "lu_machinery.ci.pytest_dispatch_cap" not in sys.modules:
        print("TEST SLOTS: lu_machinery is not installed here, so this run takes no host test slots", file=sys.stderr)
