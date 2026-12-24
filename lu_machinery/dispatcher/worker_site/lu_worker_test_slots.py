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

import os
import resource
import sys
import traceback
from collections.abc import Generator
from types import ModuleType
from typing import Any

MEMORY_ENV = "LU_TEST_PROCESS_MEMORY_MIB"  # set by environment.child_env


def __getattr__(name: str) -> ModuleType:
    """:data:`plugin`, this module, resolved when pytest loads the entry point. Only then is pytest importable."""
    if name != "plugin":
        raise AttributeError(name)
    import pytest

    pytest.hookimpl(trylast=True)(pytest_load_initial_conftests)  # after pytest itself has loaded the conftests
    pytest.hookimpl(wrapper=True)(free_what_grew)
    pytest.hookimpl(wrapper=True)(pytest_runtest_makereport)
    return sys.modules[__name__]


def pytest_load_initial_conftests(early_config, parser, args) -> None:
    """Add the slot plugin once the repository's conftest files have set ``sys.path``.

    Pytest loads entry points first. Importing ``lu_machinery`` there would bind the installed copy, and a worker
    on a machinery checkout would then test that copy instead of its own edits.
    """
    limit_memory()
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


def limit_memory() -> None:
    """Refuse this process, and each one it starts, more than :data:`MEMORY_ENV` of its own memory."""
    if not (value := os.environ.get(MEMORY_ENV, "")).isdecimal():
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    limit = int(value) * 1024**2
    if soft == resource.RLIM_INFINITY or soft > limit:
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))


def free_what_grew() -> Generator[None, Any, Any]:
    """Drop what a test or fixture held when it hit the limit. Otherwise nothing is left to report it with."""
    try:
        return (yield)
    except MemoryError as error:
        traceback.clear_frames(error.__traceback__)
        raise


pytest_pyfunc_call = pytest_fixture_setup = free_what_grew


def pytest_runtest_makereport(call: Any) -> Generator[None, Any, Any]:
    """Name the limit in the report of a test that ran into it."""
    report = yield
    limit = resource.getrlimit(resource.RLIMIT_DATA)[0]
    if limit != resource.RLIM_INFINITY and call.excinfo is not None and call.excinfo.errisinstance(MemoryError):
        report.sections.append(("memory limit", (
            f"This test process reached its memory limit of {limit // 1024**2} MiB. Do not raise the limit: find what grows in "
            "this test. Run one test process at a time and name this test.")))
    return report


def pytest_cmdline_main() -> None:
    if "lu_machinery.ci.pytest_dispatch_cap" not in sys.modules:
        print("TEST SLOTS: lu_machinery is not installed here, so this run takes no host test slots", file=sys.stderr)
