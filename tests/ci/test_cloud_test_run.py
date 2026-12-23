"""Behavior tests for lu_machinery/ci/cloud_tests.sh (#3283)."""

from __future__ import annotations

import os
import subprocess

import pytest

from lu_machinery.common.repo_root import machinery_path

COMMIT = "a" * 40


def _script(*arguments: str, remote: str | None) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if name != "CLAUDE_CODE_REMOTE"}
    if remote is not None:
        env["CLAUDE_CODE_REMOTE"] = remote
    return subprocess.run(["bash", str(machinery_path("ci/cloud_tests.sh")), *arguments],
                          env=env, capture_output=True, text=True, timeout=30, check=False)


def test_script_refuses_to_run_outside_a_cloud_session() -> None:
    """Defect class: a worker starts the container setup on one of our own machines."""
    done = _script(COMMIT, "1", "1", remote=None)
    assert done.returncode == 2 and "only in a Claude cloud session" in done.stderr


@pytest.mark.parametrize("arguments", [(), ("main", "1", "1"), (COMMIT, "1"), (COMMIT, "one", "1")])
def test_script_refuses_an_inexact_target(arguments: tuple[str, ...]) -> None:
    """Defect class: a run is reported for a branch name that moved, or for no shard."""
    done = _script(*arguments, remote="true")
    assert done.returncode == 2 and "usage:" in done.stderr
