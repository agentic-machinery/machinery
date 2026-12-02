"""A detached job executes only after the kernel confirms its finite pool caps."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path

UID = os.geteuid()
OTHER_UID = UID + 1
USER_PREFIX = f"/user.slice/user-{UID}.slice/user@{UID}.service"
POOL = f"{USER_PREFIX}/lu.slice"


def _write_valid_limits(group: Path, pool: Path) -> None:
    pool.mkdir(parents=True, exist_ok=True)
    (pool / "memory.max").write_text("1073741824\n")
    (pool / "memory.swap.max").write_text("536870912\n")
    group.mkdir(parents=True, exist_ok=True)
    (group / "memory.max").write_text("201326592\n")
    (group / "memory.swap.max").write_text("0\n")


@pytest.fixture
def job_scope(tmp_path: Path):
    cgroups = tmp_path / "cgroups"
    relative = POOL + "/fixture.service"
    group = cgroups / relative.lstrip("/")
    _write_valid_limits(group, group.parent)
    proc = tmp_path / "cgroup"
    proc.write_text("0::" + relative + "\n")
    source = (machinery_path("lib/job_memory_scope.sh")).read_text()
    # Kernel boundaries only, as in the launcher scope sandbox. Production
    # cannot select a fake cgroup filesystem through arguments/environment.
    source = source.replace("/proc/self/cgroup", str(proc)).replace("/sys/fs/cgroup", str(cgroups))
    entry = tmp_path / "entry.sh"
    entry.write_text(source)
    marker = tmp_path / "started"

    def run(*, env_overrides: dict[str, str] | None = None):
        env = os.environ.copy()
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            ["bash", str(entry), "201326592", "--", "bash", "-c",
             f"printf '%s\\n' 'a b' > {shlex.quote(str(marker))}; exit 42"],
            capture_output=True, text=True, timeout=10, check=False, env=env,
        )

    return group, proc, marker, run


@pytest.mark.parametrize(
    "descendant",
    ["fixture.service", "lu-dispatch.slice/fixture.scope"],
)
def test_verified_job_keeps_arguments_and_its_own_status(job_scope, descendant):
    """Accepts direct and nested proper descendants of the running user's lu.slice."""
    _, proc, marker, run = job_scope
    cgroups = proc.parent / "cgroups"
    relative = f"{POOL}/{descendant}"
    _write_valid_limits(cgroups / relative.lstrip("/"), cgroups / POOL.lstrip("/"))
    proc.write_text("0::" + relative + "\n")
    result = run()
    assert result.returncode == 42, result.stderr
    assert marker.read_text() == "a b\n"


@pytest.mark.parametrize("failure", ["outside_pool", "unbounded_job", "wrong_max", "job_swap",
                                     "unbounded_pool", "pool_swap", "missing_limit"])
def test_unverified_job_never_executes_workload(job_scope, failure):
    group, proc, marker, run = job_scope
    if failure == "outside_pool":
        proc.write_text(f"0::{USER_PREFIX}/app.slice/fixture.service\n")
    elif failure == "unbounded_job":
        (group / "memory.max").write_text("max\n")
    elif failure == "wrong_max":
        (group / "memory.max").write_text("402653184\n")
    elif failure == "job_swap":
        (group / "memory.swap.max").write_text("max\n")
    elif failure == "unbounded_pool":
        (group.parent / "memory.max").write_text("max\n")
    elif failure == "pool_swap":
        (group.parent / "memory.swap.max").write_text("max\n")
    else:
        (group / "memory.max").unlink()
    result = run()
    assert result.returncode == 6, result.stderr
    assert "JOB_SCOPE_REFUSED" in result.stderr
    assert not marker.exists()


@pytest.mark.parametrize(
    ("case_id", "relative", "env_overrides"),
    [
        ("other_uid", f"/user.slice/user-{OTHER_UID}.slice/user@{OTHER_UID}.service/lu.slice/fixture.service", None),
        (
            "other_uid_with_spoofed_uid_env",
            f"/user.slice/user-{OTHER_UID}.slice/user@{OTHER_UID}.service/lu.slice/fixture.service",
            {"UID": str(OTHER_UID), "EUID": str(OTHER_UID)},
        ),
        ("mismatched_uid_service", f"/user.slice/user-{UID}.slice/user@{OTHER_UID}.service/lu.slice/fixture.service", None),
        ("mismatched_uid_slice", f"/user.slice/user-{OTHER_UID}.slice/user@{UID}.service/lu.slice/fixture.service", None),
        ("non_numeric_uid", "/user.slice/user-abc.slice/user@abc.service/lu.slice/fixture.service", None),
        ("leading_zero_uid", f"/user.slice/user-0{UID}.slice/user@0{UID}.service/lu.slice/fixture.service", None),
        (
            "wildcard_span_slice",
            f"/user.slice/user-{UID}.slice/evil.slice/user@{UID}.service/lu.slice/fixture.service",
            None,
        ),
        (
            "wildcard_span_service",
            f"/user.slice/user-{UID}.slice/user@{UID}.service/evil.service/lu.slice/fixture.service",
            None,
        ),
        ("outside_lu_slice", f"{USER_PREFIX}/app.slice/fixture.service", None),
        ("lookalike_lu_slice", f"{USER_PREFIX}/lu.slice.evil/fixture.service", None),
        ("lu_slice_itself", POOL, None),
        ("lu_slice_trailing_slash", f"{POOL}/", None),
        ("lu_slice_dot", f"{POOL}/.", None),
        ("lu_slice_parent_traversal", f"{POOL}/../app.slice/fixture.service", None),
        ("lu_slice_descendant_parent_traversal", f"{POOL}/fixture.service/..", None),
        ("lu_slice_empty_component", f"{POOL}//fixture.service", None),
        ("lu_slice_descendant_trailing_slash", f"{POOL}/fixture.service/", None),
    ],
)
def test_scope_path_predicate_rejects_untrusted_paths_before_exec(job_scope, case_id, relative, env_overrides):
    """Rejects wrong/non-numeric UIDs, wildcard-spanning paths, outside-pool paths, and non-proper lu.slice descendants before exec."""
    _, proc, marker, run = job_scope
    cgroups = proc.parent / "cgroups"
    # Seed valid limits at every target/pool location so only the scope-path
    # predicate can refuse execution.
    if "/lu.slice/" in relative:
        fake_pool = cgroups / (relative.split("/lu.slice/", 1)[0].lstrip("/") + "/lu.slice")
    else:
        fake_pool = cgroups / POOL.lstrip("/")
    target = cgroups / Path(os.path.normpath(relative)).relative_to("/")
    _write_valid_limits(target, fake_pool)
    proc.write_text("0::" + relative + "\n")
    result = run(env_overrides=env_overrides)
    assert result.returncode == 6, f"{case_id}: expected refusal, got rc={result.returncode}, stderr={result.stderr!r}"
    assert "JOB_SCOPE_REFUSED reason=outside-pool" in result.stderr, f"{case_id}: {result.stderr!r}"
    assert not marker.exists(), f"{case_id}: workload executed despite invalid scope path"
