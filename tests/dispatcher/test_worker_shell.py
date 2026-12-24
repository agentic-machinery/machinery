"""A command that reaches the worker's memory limit goes alone and says why (#3162, #2960)."""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from lu_machinery.dispatcher import worker
from lu_machinery.dispatcher.environment import WORKER_SHELL, child_env
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.orchestration import dispatch_isolation
from tests.helpers.product_tree import configured_roots  # noqa: F401

MIB = 1024**2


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
