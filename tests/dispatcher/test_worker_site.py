"""The pytest runs of a dispatched write worker take host test slots by themselves (#3227)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import lu_machinery
from lu_machinery.dispatcher.environment import WORKER_SITE, child_env
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.dispatcher.worker import _supervisor_trace_env
from tests.helpers.product_tree import configured_roots  # noqa: F401

HOLDS_A_SLOT = """
import os
from lu_machinery.common import test_slots
def test_the_run_holds_a_slot():
    assert os.environ["LU_TEST_SLOTS_HOLDER"]
    assert test_slots.status()["slots_in_use"] == 1
"""

# Runs until its standard input is closed.
HOLDS_UNTIL_RELEASED = """
import sys
def test_waits():
    print("holding", flush=True)
    sys.stdin.read()
"""

IMPORTS_ITS_OWN_COPY = HOLDS_A_SLOT + """
import lu_machinery
def test_the_checkout_is_under_test():
    assert lu_machinery.THIS_CHECKOUT
"""

STARTS_A_NESTED_RUN = """
import subprocess, sys
def test_starts_pytest(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\\n")
    (tmp_path / "test_inner.py").write_text("def test_inner(): pass\\n")
    inner = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=tmp_path, capture_output=True, text=True)
    assert inner.returncode == 0, inner.stdout + inner.stderr
"""

READS_ITS_LIMIT = """
import resource, subprocess, sys
SHOW = "import resource; print(resource.getrlimit(resource.RLIMIT_DATA)[0])"
def test_limit():
    assert resource.getrlimit(resource.RLIMIT_DATA)[0] == 4096 * 1024**2
    assert int(subprocess.check_output([sys.executable, "-c", SHOW])) == 4096 * 1024**2
"""

GROWS = """
def test_before(): pass
def test_grows():
    held = []
    while True:
        held.append({step})
def test_after():
    assert len(bytearray(200 * 1024**2))  # what the failed test held is free again
"""


@pytest.fixture
def worker_env(tmp_path: Path, sources_product_root) -> dict[str, str]:
    """A write worker's environment, with a private one-slot pool in place of the host's."""
    spec = TaskSpec("slots-task", "codex", "model", None, "workspace-write", tmp_path, tmp_path / "brief",
                    tmp_path / "result")
    return {**child_env(spec), "LU_TEST_SLOTS": "on", "LU_TEST_SLOTS_DIR": str(tmp_path / "pool"),
            "LU_TEST_SLOTS_COUNT": "1", "LU_TEST_SLOTS_WAIT_S": "60", "TMPDIR": str(tmp_path),
            "LU_PYTEST_FULL_SUITE_LOCK": str(tmp_path / "full.lock")}


def _start(root: Path, body: str, env: dict[str, str], *command: str) -> subprocess.Popen[str]:
    root.mkdir(exist_ok=True)
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "test_sample.py").write_text(body)
    return subprocess.Popen([sys.executable, *(command or ("-m", "pytest", "-q", "test_sample.py"))], cwd=root, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _finish(run: subprocess.Popen[str]) -> str:
    output, _ = run.communicate(timeout=120)
    assert run.returncode == 0, output
    return output


@pytest.mark.parametrize("command", [
    (), ("-m", "pytest", "-q", "-p", "lu_machinery.ci.pytest_dispatch_cap", "test_sample.py"),
], ids=["plain", "also_in_addopts"])
def test_a_plain_pytest_in_a_worker_takes_a_slot(tmp_path, worker_env, command) -> None:
    """Defect class: a worker's own pytest command starts outside the host pool."""
    _finish(_start(tmp_path / "suite", HOLDS_A_SLOT, worker_env, *command))


def test_background_runs_of_one_worker_share_the_pool(tmp_path, worker_env) -> None:
    """Defect class: pytest processes a worker starts side by side exceed the pool."""
    first = _start(tmp_path / "first", HOLDS_UNTIL_RELEASED, worker_env, "-m", "pytest", "-s", "test_sample.py")
    assert first.stdout and any("holding" in line for line in first.stdout)
    second = _start(tmp_path / "second", "def test_a(): pass\n", worker_env)
    assert second.stdout and any("queue position" in line for line in second.stdout)  # it waits for the first run
    _finish(first)  # closes its standard input
    _finish(second)


@pytest.mark.parametrize("conftest", [True, False], ids=["conftest", "no_conftest"])
def test_a_run_in_a_machinery_checkout_tests_that_checkout(tmp_path, worker_env, conftest) -> None:
    """Defect class: the entry point imports the installed lu_machinery before the checkout is on sys.path."""
    suite = tmp_path / "suite"
    (suite / "lu_machinery").mkdir(parents=True)
    installed = str(Path(lu_machinery.__file__).parent)
    (suite / "lu_machinery/__init__.py").write_text(f"THIS_CHECKOUT = True\n__path__.append({installed!r})\n")
    if conftest:
        (suite / "conftest.py").write_text(f"import sys\nsys.path.insert(0, {str(suite)!r})\n")
    # -P keeps the working directory off sys.path, as the pytest command does.
    _finish(_start(suite, IMPORTS_ITS_OWN_COPY, worker_env, "-P", "-m", "pytest", "-q", "test_sample.py"))


def test_a_nested_run_neither_waits_for_its_parent_nor_is_refused(tmp_path, worker_env) -> None:
    """Defect class: a test's own pytest waits for the slot, or the full-suite lock, that its parent run holds."""
    _finish(_start(tmp_path / "suite", STARTS_A_NESTED_RUN, worker_env, "-m", "pytest", "-q"))


def test_a_run_without_lu_machinery_starts_and_says_it_is_not_counted(tmp_path, worker_env) -> None:
    """Defect class: pytest aborts in every environment that cannot import the plugin (#8795)."""
    code = "import sys; sys.modules['lu_machinery'] = None; import pytest; sys.exit(pytest.main(['-q']))"
    output = _finish(_start(tmp_path / "suite", "def test_a(): pass\n", worker_env, "-c", code))
    assert "takes no host test slots" in output


def test_a_worker_without_a_product_root_can_run_one_file(tmp_path, worker_env) -> None:
    """Defect class: the full-suite check refuses every targeted run where no product checkout is configured."""
    env = {name: value for name, value in worker_env.items() if name not in ("LU_PRODUCT_ROOT", "LU_HOST_CONTEXT")}
    _finish(_start(tmp_path / "suite", HOLDS_A_SLOT, env))


def test_a_worker_s_test_process_has_a_memory_limit(tmp_path, worker_env) -> None:
    """Defect class: one pytest process of a worker takes the memory of the whole server (#3162)."""
    _finish(_start(tmp_path / "suite", READS_ITS_LIMIT, worker_env))


@pytest.mark.parametrize(("step", "workers"), [
    ("bytearray(1024**2)", ()), ("str(len(held))", ()), ("bytearray(1024**2)", ("-n", "1")),
], ids=["large_steps", "small_steps", "xdist"])
def test_a_growing_test_fails_alone_and_names_the_limit(tmp_path, worker_env, step, workers) -> None:
    """Defect class: a test at the limit takes the whole run with it, or fails without saying what to do."""
    lower = ("import resource, sys; resource.setrlimit(resource.RLIMIT_DATA, (400 * 1024**2, resource.RLIM_INFINITY)); "
             "import pytest; sys.exit(pytest.main(['-q', *sys.argv[1:]]))")  # a lower limit is kept, and is quick
    run = _start(tmp_path / "suite", GROWS.format(step=step), worker_env, "-c", lower, *workers)
    output, _ = run.communicate(timeout=120)
    assert run.returncode == 1, output
    assert "1 failed, 2 passed" in output
    assert "memory limit of 4096 MiB" in output and "Run one test process at a time" in output


def test_only_a_write_worker_gets_the_plugin_path(tmp_path, sources_product_root, monkeypatch) -> None:
    """Defect class: the export reaches a read-only boundary, or carries the dispatcher's own import path."""
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))
    for mode, expected in (("workspace-write", str(WORKER_SITE)), ("read-only", None)):
        spec = TaskSpec("slots-task", "claude", "model", None, mode, tmp_path, tmp_path / "brief", tmp_path / "result")
        assert child_env(spec).get("PYTHONPATH") == expected
    assert "PYTHONPATH" not in _supervisor_trace_env({})  # the supervisor of a task that a write worker dispatches
    assert os.environ["PYTHONPATH"] == str(tmp_path / "elsewhere")
