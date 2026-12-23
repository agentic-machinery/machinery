"""The test-slot plugin of a dispatched worker's pytest runs (#3227).

``environment.child_env`` puts this directory, and nothing else, on a write worker's ``PYTHONPATH``. The metadata
beside this file registers :data:`plugin` as a pytest entry point, so every pytest the worker starts takes host
test slots, whatever the repository's own ``addopts`` say.

It is an entry point, not ``PYTEST_PLUGINS``: pytest aborts when a named plugin cannot be imported, which broke
every nested run with its own ``PYTHONPATH`` (#8795). A run that does not see this directory sees no entry point
either and starts normally. The entry point carries the plugin's module name, so pytest
loads the plugin once where ``addopts`` name it too.
"""

import sys
from types import ModuleType


def __getattr__(name: str) -> ModuleType:
    """:data:`plugin`, this module, resolved when pytest loads the entry point. Only then is pytest importable."""
    if name != "plugin":
        raise AttributeError(name)
    import pytest

    pytest.hookimpl(trylast=True)(pytest_load_initial_conftests)  # after pytest itself has loaded the conftests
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


def pytest_cmdline_main() -> None:
    if "lu_machinery.ci.pytest_dispatch_cap" not in sys.modules:
        print("TEST SLOTS: lu_machinery is not installed here, so this run takes no host test slots", file=sys.stderr)
