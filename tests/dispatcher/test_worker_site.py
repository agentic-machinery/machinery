"""What each command of a dispatched write worker gets: host test slots for pytest (#3227), and at a memory
limit a command that goes alone and says why (#3162, #2960)."""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import lu_machinery
from lu_machinery.dispatcher import worker
from lu_machinery.dispatcher.admission import worker_memory_cap_bytes
from lu_machinery.dispatcher.environment import WORKER_SHELL, WORKER_SITE, child_env
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.dispatcher.worker import _supervisor_trace_env
from lu_machinery.orchestration import dispatch_isolation
from tests.helpers.product_tree import configured_roots  # noqa: F401

MIB = 1024**2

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
    assert resource.getrlimit(resource.RLIMIT_DATA)[0] == {limit} * 1024**2
    assert int(subprocess.check_output([sys.executable, "-c", SHOW])) == {limit} * 1024**2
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


def test_a_worker_s_test_process_may_use_half_of_the_worker_s_cap(tmp_path, worker_env) -> None:
    """Defect class: one pytest process of a worker takes the memory of the whole server (#3162)."""
    half = worker_memory_cap_bytes("workspace-write") // 2 // 1024**2
    _finish(_start(tmp_path / "suite", READS_ITS_LIMIT.format(limit=half), worker_env))


@pytest.mark.parametrize(("step", "workers"), [
    ("bytearray(1024**2)", ()), ("str(len(held))", ()), ("bytearray(1024**2)", ("-n", "1")),
], ids=["large_steps", "small_steps", "xdist"])
def test_a_growing_test_fails_alone_and_names_the_limit(tmp_path, worker_env, step, workers) -> None:
    """Defect class: a test at the limit takes the whole run with it, or fails without saying what to do."""
    env = {**worker_env, "LU_TEST_PROCESS_MEMORY_MIB": "400"}  # reached quickly
    run = _start(tmp_path / "suite", GROWS.format(step=step), env, "-m", "pytest", "-q", *workers)
    output, _ = run.communicate(timeout=120)
    assert run.returncode == 1, output
    assert "1 failed, 2 passed" in output
    assert "memory limit of 400 MiB" in output and "Run one test process at a time" in output


def test_only_a_write_worker_gets_the_plugin_path(tmp_path, sources_product_root, monkeypatch) -> None:
    """Defect class: the export reaches a read-only boundary, or carries the dispatcher's own import path."""
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))
    for mode, expected in (("workspace-write", str(WORKER_SITE)), ("read-only", None)):
        spec = TaskSpec("slots-task", "claude", "model", None, mode, tmp_path, tmp_path / "brief", tmp_path / "result")
        assert child_env(spec).get("PYTHONPATH") == expected
    assert "PYTHONPATH" not in _supervisor_trace_env({})  # the supervisor of a task that a write worker dispatches
    assert os.environ["PYTHONPATH"] == str(tmp_path / "elsewhere")


def _bash(command: str, *options: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", *options, "-c", command], capture_output=True, text=True, timeout=30, check=False,
                          env={"PATH": os.environ["PATH"], "BASH_ENV": str(WORKER_SHELL), **env})


def _cgroup(path: Path, *, kills: int, limit: str = str(6144 * MIB)) -> Path:
    path.mkdir(exist_ok=True)
    (path / "memory.events").write_text(f"low 0\nmax 9\noom 3\noom_kill {kills}\noom_group_kill 0\n")
    (path / "memory.max").write_text(f"{limit}\n")
    return path


@pytest.mark.parametrize("options", [(), ("-l",), ("-euo", "pipefail")], ids=["plain", "login", "strict"])
def test_a_stopped_command_names_the_limit_and_keeps_its_exit_status(tmp_path, options) -> None:
    """Defect class: a worker sees only `Killed` and repeats the command that took all its memory."""
    group = _cgroup(tmp_path / "group", kills=2)
    result = _bash('_lu_cgroup=$GROUP _lu_kills=0; exit 137', *options, GROUP=str(group))
    assert result.returncode == 137
    assert "MEMORY LIMIT: the kernel stopped 2 process(es)" in result.stderr
    assert "6144 MiB" in result.stderr and "one test process at a time" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("group", ["unchanged", "unreadable"])
def test_a_command_that_lost_nothing_prints_nothing(tmp_path, group) -> None:
    """Defect class: an earlier kill, or a host without the counters, adds noise to every later command."""
    _cgroup(tmp_path / "unchanged", kills=2)
    result = _bash('_lu_cgroup=$GROUP _lu_kills=2; exit 5', "-eu", GROUP=str(tmp_path / group))
    assert (result.returncode, result.stdout, result.stderr) == (5, "", "")


def test_only_the_outermost_shell_is_changed() -> None:
    """Defect class: a script a command runs gets a trap or a second raise, or a shell started by `exec` gets none."""
    score = int(Path("/proc/self/oom_score_adj").read_text())
    raised = min(1000, score + 300)
    nested = _bash("cat /proc/self/oom_score_adj; bash -c 'trap -p EXIT; cat /proc/self/oom_score_adj'")
    assert nested.stdout.split() == [str(raised), str(raised)]
    assert "_lu_memory_report" in _bash("exec bash -c 'trap -p EXIT'").stdout


def test_only_a_write_worker_reads_the_shell_file(tmp_path, sources_product_root, monkeypatch) -> None:
    """Defect class: the file reaches a read-only boundary, or the supervisor of a task the worker dispatches."""
    for mode, expected in (("workspace-write", str(WORKER_SHELL)), ("read-only", None)):
        spec = TaskSpec("shell-task", "claude", "model", None, mode, tmp_path, tmp_path / "brief", tmp_path / "result")
        assert child_env(spec).get("BASH_ENV") == expected
    monkeypatch.setenv("BASH_ENV", str(WORKER_SHELL))
    monkeypatch.setenv("LU_COMMAND_SHELL", "1")
    assert not {"BASH_ENV", "LU_COMMAND_SHELL"} & worker._supervisor_trace_env({}).keys()


@pytest.mark.parametrize(("inherited", "expected"), [("800", "200"), ("200", "200"), ("100", "100")])
def test_a_supervisor_drops_the_score_of_the_command_that_started_it(tmp_path, inherited, expected) -> None:
    """Defect class: provider and commands of a dispatched task share the maximum score, so the provider can go."""
    score = tmp_path / "oom_score_adj"
    score.write_text(f"{inherited}\n")
    worker._reset_own_oom_score_adj(score)
    assert score.read_text().strip() == expected


# Stands in for a provider of 120 MiB that is larger than each process of its command.
PROVIDER = """
import pathlib, subprocess, sys
held = bytearray(120 * 1024**2)
pathlib.Path("/proc/self/oom_score_adj").write_text("500")
run = subprocess.run(["bash", "-c", sys.argv[1]], capture_output=True, text=True)
print("provider alive", len(held) >> 20, run.returncode, run.stderr)
"""
EATS = "import time\\nheld = []\\nfor _ in range({mib}): held.append(bytearray(1024**2))\\ntime.sleep({rest})"


@pytest.mark.skipif(os.environ.get("LU_RUN_WORKER_MEMORY_PROOF") != "1", reason="opt-in: needs a systemd user manager")
@pytest.mark.parametrize("command", [
    f'''"$PYTHON" -c "$(printf '{EATS.format(mib=4000, rest=0)}')"''',
    f'''for i in 1 2 3 4 5 6; do "$PYTHON" -c "$(printf '{EATS.format(mib=60, rest=3)}')" & done; wait''',
], ids=["one_grows", "many_small"])
def test_the_kernel_stops_the_command_and_the_provider_goes_on(command) -> None:
    """Defect class: the kernel picks the provider, because it is the largest process at the worker's limit."""
    limits = dispatch_isolation.ScopeMemoryLimits(memory_max_bytes=320 * MIB)
    argv = dispatch_isolation.build_scope_argv(
        [sys.executable, "-c", PROVIDER, command], unit=f"lu-memory-proof-{uuid.uuid4().hex}", memory_limits=limits)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False, env={
        "PATH": os.environ["PATH"], "BASH_ENV": str(WORKER_SHELL), "PYTHON": sys.executable,
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"})
    assert result.returncode == 0, result.stderr
    assert "provider alive 120" in result.stdout
    assert "MEMORY LIMIT" in result.stdout and "320 MiB" in result.stdout
