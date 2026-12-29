"""What each command of a dispatched write worker gets: host test slots for pytest (#3227), and at a memory
limit a command that goes alone and says why (#3162, #2960)."""

import os
import select
import signal
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import lu_machinery
from lu_machinery.dispatcher import worker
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

# A pytest run whose worker has a cap of {mib} MiB, whatever this host sets.
CAPPED = """
import sys, lu_worker_test_slots, pytest
lu_worker_test_slots.worker_cap = lambda: {mib} * 1024**2
sys.exit(pytest.main(["-q", *sys.argv[1:]]))
"""

# After each test that grows, one that needs what the failed test held.
GROWS = """
import resource, unittest
import pytest

AT_START = resource.getrlimit(resource.RLIMIT_DATA)[0]
def grow(step=lambda n: bytearray(1024**2)):
    held = []
    while True:
        held.append(step(len(held)))
def fits():
    assert len(bytearray(200 * 1024**2))

@pytest.fixture
def grows_in_setup():
    grow()
@pytest.fixture
def grows_in_teardown():
    yield
    grow()
@pytest.fixture
def fails_in_teardown():
    yield
    raise ValueError

def test_the_limit_is_there_before_the_file(): assert AT_START == 400 * 1024**2
def test_large_steps(): grow()
def test_fits_1(): fits()
def test_small_steps(): grow(str)
def test_fits_2(): fits()
def test_setup(grows_in_setup): pass
def test_fits_3(): fits()
def test_teardown(grows_in_teardown): pass
def test_fits_4(): fits()
def test_group(grows_in_teardown, fails_in_teardown): pass
def test_fits_5(): fits()
def test_wrapped():
    try:
        grow()
    except MemoryError as error:
        raise ValueError from error
def test_fits_6(): fits()
class TestOfUnittest(unittest.TestCase):
    def test_a_grows(self): grow()
    def test_b_fits(self): fits()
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
    _finish(_start(tmp_path / "suite", READS_ITS_LIMIT.format(limit=4096), worker_env, "-c", CAPPED.format(mib=8192)))


@pytest.mark.parametrize("workers", [(), ("-n", "1")], ids=["serial", "xdist"])
def test_a_growing_test_fails_alone_and_names_the_limit(tmp_path, worker_env, workers) -> None:
    """Defect class: a test at the limit fails the next one too, or fails without saying what to do."""
    run = _start(tmp_path / "suite", GROWS, worker_env, "-c", CAPPED.format(mib=800), *workers)
    output, _ = run.communicate(timeout=120)
    assert run.returncode == 1, output
    # Two of the seven grow in teardown, after their test has passed.
    assert "4 failed, 10 passed, 3 errors" in output
    assert output.count("memory limit of 400 MiB") == output.count("Run one test process at a time") == 7


@pytest.mark.parametrize("step", ["bytearray(1024**2)", "str(len(held))"], ids=["large_steps", "small_steps"])
def test_a_test_file_that_grows_on_import_fails_alone_and_names_the_limit(tmp_path, worker_env, step) -> None:
    """Defect class: what a failed import held stays in its module, so a test of the next file fails too."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_next.py").write_text("def test_fits(): assert len(bytearray(200 * 1024**2))\n")
    output, _ = _start(suite, f"held = []\nwhile True: held.append({step})\n", worker_env, "-c", CAPPED.format(mib=800),
                       "--continue-on-collection-errors").communicate(timeout=120)
    assert "1 passed, 1 error" in output
    assert "memory limit of 400 MiB" in output


def test_an_ordinary_failure_is_reported_as_without_the_plugin(tmp_path, worker_env) -> None:
    """Defect class: the search for a MemoryError trips over an exception of the repository and ends the run."""
    body = """
import sys
def refuse(event, args):
    if event == "resource.setrlimit": raise RuntimeError(event)
sys.addaudithook(refuse)
class Odd(Exception):
    exceptions = None
def test_odd(): raise Odd
def test_patched(monkeypatch):
    monkeypatch.setattr("resource.getrlimit", None)
    raise ValueError
def test_next(): pass
"""
    output, _ = _start(tmp_path / "suite", body, worker_env).communicate(timeout=120)
    assert "2 failed, 1 passed" in output and "memory limit" not in output


def test_a_memory_error_behind_a_long_chain_is_found(worker_env) -> None:
    """Defect class: a chain longer than the recursion limit ends the run with pytest's internal error."""
    code = """
import lu_worker_test_slots
error = MemoryError()
for _ in range(5000):
    error, last = ValueError(), error
    error.__context__ = last
assert lu_worker_test_slots.free_what_grew(error)
"""
    subprocess.run([sys.executable, "-c", code], env=worker_env, timeout=30, check=True)


def test_only_a_write_worker_gets_the_plugin_path(tmp_path, sources_product_root, monkeypatch) -> None:
    """Defect class: the export reaches a read-only boundary, or carries the dispatcher's own import path."""
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))
    for mode, expected in (("workspace-write", str(WORKER_SITE)), ("read-only", None)):
        spec = TaskSpec("slots-task", "claude", "model", None, mode, tmp_path, tmp_path / "brief", tmp_path / "result")
        assert child_env(spec).get("PYTHONPATH") == expected
    assert "PYTHONPATH" not in _supervisor_trace_env({})  # the supervisor of a task that a write worker dispatches
    assert os.environ["PYTHONPATH"] == str(tmp_path / "elsewhere")


def _bash(command: str, *options: str, hook: Path = WORKER_SHELL, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", *options, "-c", command], capture_output=True, text=True, timeout=30, check=False,
                          env={"PATH": os.environ["PATH"], "BASH_ENV": str(hook), **env})


def _hook(root: Path, kills: int) -> Path:
    """The shell file on a made-up cgroup tree of 6144 MiB in which the kernel has stopped ``kills`` processes."""
    group = root / Path("/proc/self/cgroup").read_text().strip().removeprefix("0::/")
    group.mkdir(parents=True, exist_ok=True)  # in a cgroup namespace it can be the root itself
    (group / "memory.events").write_text(f"low 0\nmax 9\noom 3\noom_kill {kills}\noom_group_kill 0\n")
    (group / "memory.max").write_text(f"{6144 * MIB}\n")
    hook = root / "hook.bash"
    hook.write_text(WORKER_SHELL.read_text().replace("/sys/fs/cgroup", str(root)))
    return hook


SHELLS = pytest.mark.parametrize("options", [(), ("-l",), ("-euo", "pipefail"), ("-O", "nullglob")],
                                 ids=["default", "login", "strict", "shopt"])


@SHELLS
def test_after_a_stopped_process_each_command_names_the_limit(tmp_path, options) -> None:
    """Defect class: a worker sees only `Killed` and repeats the command that took all its memory."""
    result = _bash("echo out; exit 3", *options, hook=_hook(tmp_path, kills=2))
    assert (result.returncode, result.stdout) == (3, "out\n")
    assert "MEMORY LIMIT: so far the kernel has stopped 2 process(es)" in result.stderr
    assert "6144 MiB" in result.stderr and "one test process at a time" in result.stderr


def test_a_worker_that_lost_nothing_sees_nothing(tmp_path) -> None:
    """Defect class: the note, or a missing counter, adds noise to every command of every worker."""
    no_counters = tmp_path / "no_counters.bash"
    no_counters.write_text(WORKER_SHELL.read_text().replace("/sys/fs/cgroup", str(tmp_path / "missing")))
    for hook in (_hook(tmp_path / "tree", kills=0), no_counters):
        result = _bash("exit 5", "-eu", hook=hook)
        assert (result.returncode, result.stdout, result.stderr) == (5, "", "")


@SHELLS
def test_a_command_runs_as_it_would_without_the_file(tmp_path, options) -> None:
    """Defect class: the file changes how a command starts, what it sees, or how it ends (#3470, review rounds 1, 2)."""
    (tmp_path / ".bashrc").write_text("echo only for a socket\n")
    (tmp_path / ".profile").write_text("echo profile; export COUNT=$((COUNT + 1)); in_profile() { :; }\n")
    commands = (
        'echo "$0 $# $2 $- $SHELLOPTS $BASHOPTS $REPLY $COUNT $LINENO"; trap -p; declare -F; echo /none*; cat; false | true',
        "compgen -v | grep -vxE 'LU_COMMAND_SHELL|BASH_LINENO|BASH_ARG[CV]|FUNCNAME|_|SECONDS|EPOCH.*|S?RANDOM'",
        "trap 'echo cleaned' EXIT; exit 3", "exec false", "no_such_command", "kill -TERM $$", "sh -c 'kill -TERM $$'")
    for command in commands:
        plain, hooked = (subprocess.run(
            ["bash", *options, "-c", command, "name", "a", "b  c"], input="input", capture_output=True, text=True,
            timeout=30, check=False, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "REPLY": "answer", "COUNT": "0",
                                          "LU_COMMAND_SHELL": marker, "BASH_ENV": str(WORKER_SHELL)}) for marker in ("1", ""))
        assert (hooked.returncode, hooked.stdout, hooked.stderr) == (plain.returncode, plain.stdout, plain.stderr)


@pytest.mark.parametrize("command", ["{0}", "exec {0}"], ids=["single_command", "exec"])
def test_a_signal_to_the_shell_still_ends_its_command(command) -> None:
    """Defect class: a provider cancels the process it started, and the command itself goes on without it."""
    holds = f"{sys.executable} -c 'import sys; print(1, flush=True); sys.stdin.read()'"
    run = subprocess.Popen(["bash", "-c", command.format(holds)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           env={"PATH": os.environ["PATH"], "BASH_ENV": str(WORKER_SHELL)})
    with run:  # at the end it closes the input, which lets a command that is still there end
        assert run.stdout and select.select([run.stdout], [], [], 30)[0] and run.stdout.readline() == b"1\n"
        run.terminate()
        # Readable only when the command has closed it.
        assert select.select([run.stdout], [], [], 30)[0] and run.stdout.read() == b""
        assert run.wait(timeout=30) == -signal.SIGTERM


def test_a_command_and_the_scripts_below_it_go_first(tmp_path) -> None:
    """Defect class: a command, or a script below it, can go after the provider."""
    script = tmp_path / "script.sh"
    script.write_text("cat /proc/self/oom_score_adj\n")
    assert _bash(f"cat /proc/self/oom_score_adj; bash {script}").stdout.split() == ["1000", "1000"]


def test_a_provider_that_a_script_starts_stays_below_its_commands(tmp_path) -> None:
    """Defect class: the script takes the raise and the marker, so provider and commands have one score and no note."""
    own = int(Path("/proc/self/oom_score_adj").read_text())
    provider = tmp_path / "cursor-agent"
    provider.write_text("cat /proc/self/oom_score_adj; exec env bash -c 'cat /proc/self/oom_score_adj'\n")
    result = subprocess.run(["bash", provider], capture_output=True, text=True, timeout=30, check=False,
                            env={"PATH": os.environ["PATH"], "BASH_ENV": str(_hook(tmp_path / "tree", kills=1))})
    assert result.stdout.split() == [str(own), "1000"]
    assert result.stderr.count("MEMORY LIMIT") == 1


def test_a_command_whose_input_is_a_socket_reads_the_shell_file_and_bashrc(tmp_path, worker_env) -> None:
    """Defect class: bash takes such a command, as Claude Code starts it, for a remote login and reads only one of them."""
    (tmp_path / ".bashrc").write_text("export OF_THE_HOST=set\nreturn\nOF_THE_HOST=interactive\n")
    ours, theirs = socket.socketpair()
    with ours, theirs:
        result = subprocess.run(["bash", "-c", "echo $LU_COMMAND_SHELL $OF_THE_HOST"], stdin=theirs, capture_output=True,
                                text=True, env={**worker_env, "HOME": str(tmp_path)}, timeout=30, check=True)
    assert result.stdout == "1 set\n"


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


# Stands in for a provider of 150 MiB, larger than each process of its command by over a third of the worker's limit.
PROVIDER = """
import pathlib, subprocess, sys
held = bytearray(150 * 1024**2)
pathlib.Path("/proc/self/oom_score_adj").write_text("500")
subprocess.run(["bash", "-c", sys.argv[1]], capture_output=True)
run = subprocess.run(["bash", "-c", "echo next command"], capture_output=True, text=True)
print("provider alive", len(held) >> 20, run.stdout, run.stderr)
"""
EATS = "import time\\nheld = []\\nfor _ in range({mib}): held.append(bytearray(1024**2))\\ntime.sleep({rest})"


@pytest.mark.skipif(os.environ.get("LU_RUN_WORKER_MEMORY_PROOF") != "1", reason="opt-in: needs a systemd user manager")
@pytest.mark.parametrize("command", [
    f'''"$PYTHON" -c "$(printf '{EATS.format(mib=4000, rest=0)}')"''',
    f'''for i in 1 2 3 4 5 6 7 8; do "$PYTHON" -c "$(printf '{EATS.format(mib=25, rest=3)}')" & done; wait''',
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
    assert "provider alive 150 next command" in result.stdout
    assert "MEMORY LIMIT" in result.stdout and "320 MiB" in result.stdout


@pytest.mark.parametrize(("mode", "ceiling", "gib"), [
    ("read-only", None, 4),
    ("workspace-write", None, 6),
    ("danger", None, 6),
    ("workspace-write", "2.5", 2.5),
])
def test_worker_scope_takes_the_lower_limit_without_a_throttle_band(mode, ceiling, gib):
    """Defect class: the scope can fill 8 GiB, raise a lower host cap or stall reclaiming anonymous memory."""
    from lu_machinery.dispatcher import admission

    env = {} if ceiling is None else {admission.ENV_WORKER_MEM_CAP_BY_MODE[mode]: ceiling}
    limits = admission.worker_scope_memory_limits(mode, env)
    argv = dispatch_isolation.build_scope_argv(["true"], unit="lu-memory-proof", memory_limits=limits)
    expected_bytes = int(gib * 1024**3)
    assert f"--property=MemoryMax={expected_bytes}" in argv
    assert f"--property=MemoryHigh={expected_bytes}" in argv
    assert "--property=MemorySwapMax=0" in argv
