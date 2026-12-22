"""The test-slot plugin of a dispatched worker's pytest runs (#3227).

``environment.child_env`` puts this directory, and nothing else, on a write worker's ``PYTHONPATH``. The metadata
beside this file registers :data:`plugin` as a pytest entry point, so every pytest the worker starts takes host
test slots, whatever the repository's own ``addopts`` say.

It is an entry point, not ``PYTEST_PLUGINS``: pytest aborts when a named plugin cannot be imported, which broke
every nested run with its own ``PYTHONPATH`` (#8795). A run that does not see this directory sees no entry point
either and starts normally. The entry point carries the plugin's module name, so pytest skips it where ``addopts``
already loaded that plugin.
"""

import sys
from types import ModuleType


def __getattr__(name: str) -> ModuleType:
    """:data:`plugin`, resolved when pytest loads the entry point: only a pytest run can import the plugin."""
    if name != "plugin":
        raise AttributeError(name)
    try:
        from lu_machinery.ci import pytest_dispatch_cap
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] != "lu_machinery":
            raise
        print("TEST SLOTS: lu_machinery is not installed here, so this run takes no host test slots", file=sys.stderr)
        return sys.modules[__name__]  # no hooks: the run starts and says that it is not counted
    return pytest_dispatch_cap
