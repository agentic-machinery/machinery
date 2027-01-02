"""Host-wide test-run slot pool (#10662): serialize, release on every exit, FIFO, private and typed."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import json
import os
import resource
import signal
import stat
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from lu_machinery.common import test_slots
from lu_machinery.common.repo_root import machinery_path
from tests.common.wait_helpers import wait_for_line, wait_until

REPO_ROOT = Path(__file__).resolve().parents[2]

# A child that queues for slots, reports when it waits and when it holds, then holds until told to stop.
HOLDER = textwrap.dedent(
    """\
    import sys
    import time
    from pathlib import Path

    from lu_machinery.common import test_slots

    requested, out, release, ending = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    priority = sys.argv[5] if len(sys.argv) > 5 else "normal"
    queued = Path(str(out) + ".queued")


    def progress(line):
        if not queued.exists():
            queued.write_text(line + "\\n")


    hold = test_slots.acquire(requested, kind="launcher", progress=progress, priority=priority)
    out.write_text(f"{hold.count} {time.monotonic()}\\n")
    while not release.exists():
        time.sleep(0.02)
    if ending == "release":
        hold.release()
    """
)
PRINTER = (
    "import json, os, sys; print(json.dumps({'argv': sys.argv[1:], "
    "'holder': os.environ.get('LU_TEST_SLOTS_HOLDER'), 'auto': os.environ.get('PYTEST_XDIST_AUTO_NUM_WORKERS')}))"
)


@dataclass
class Child:
    process: subprocess.Popen[str]
    out: Path
    queued: Path
    release: Path

    def finish(self) -> None:
        self.release.touch()
        self.process.wait(timeout=30)


@pytest.fixture(autouse=True)
def pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private two-slot pool per test; an outer governed run's holder marker must not leak in."""
    path = tmp_path / "pool"
    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.DIR_ENV, str(path))
    monkeypatch.setenv(test_slots.COUNT_ENV, "2")
    monkeypatch.delenv(test_slots.WAIT_ENV, raising=False)
    monkeypatch.delenv(test_slots.HOLDER_ENV, raising=False)
    monkeypatch.delenv(test_slots.TASK_ENV, raising=False)
    monkeypatch.delenv(test_slots.PRIORITY_ENV, raising=False)
    return path


def _child_env(**extra: str) -> dict[str, str]:
    """This run's environment without its holder marker or an auto-worker cap a driver scope may have set."""
    env = {
        key: value for key, value in os.environ.items() if key not in {test_slots.HOLDER_ENV, test_slots.XDIST_AUTO_ENV}
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.update(extra)
    return env


def _proof_bootstrap(
    elapsed_ns: int = 0, *, host_cgroup: bool = False, host_binding: Path | None = None
) -> str:
    """Give child governors the same synthetic system directory as the test process."""
    from lu_machinery.common import admission_memory

    clock = (f"import time; from time import monotonic_ns; time.monotonic_ns = lambda: monotonic_ns() + {elapsed_ns}; "
             if elapsed_ns else "")
    cgroup = (
        "test_slots._proc_cgroup_path = lambda pid='self': '/user.slice/session-test.scope'; "
        if host_cgroup
        else ""
    )
    binding = (
        f"test_slots.DEFAULT_HOST_CONTEXT_PATH = Path({str(host_binding)!r}); "
        if host_binding is not None
        else ""
    )
    return (
        "from pathlib import Path; from lu_machinery.common import test_slots; "
        f"test_slots._memory['generation'].__globals__['DRAIN_PROOF'] = Path({str(admission_memory.DRAIN_PROOF)!r}); "
        + clock
        + cgroup
        + binding
    )


def _start(tmp_path: Path, name: str, requested: int, *, ending: str = "release",
           elapsed_ns: int = 0, priority: str = "normal", host_cgroup: bool = False,
           host_binding: Path | None = None, **env: str) -> Child:
    out, release = tmp_path / f"{name}.out", tmp_path / f"{name}.release"
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _proof_bootstrap(elapsed_ns, host_cgroup=host_cgroup, host_binding=host_binding) + HOLDER,
            str(requested),
            str(out),
            str(release),
            ending,
            priority,
        ],
        cwd=REPO_ROOT,
        env=_child_env(**env),
        text=True,
    )
    return Child(process, out, Path(f"{out}.queued"), release)


def _launch(*command: str, timeout: float = 60, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "lu_machinery.common.test_slots", *command],
        cwd=REPO_ROOT,
        env=_child_env(**env),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


# ---- AC-01: the pool serializes and always gives slots back ---------------------------------------------------


def test_two_holders_requesting_more_than_the_pool_serialize(tmp_path: Path) -> None:
    first = _start(tmp_path, "first", 2)
    second = None
    try:
        assert wait_for_line(first.out).split()[0] == "2"
        second = _start(tmp_path, "second", 2)
        assert "queue position 1/1" in wait_for_line(second.queued)
        assert not second.out.exists()
        released_at = time.monotonic()
        first.finish()
        count, acquired_at = wait_for_line(second.out).split()
        assert count == "2" and float(acquired_at) >= released_at
    finally:
        for child in (first, second):
            if child is not None:
                child.finish()


@pytest.mark.parametrize("ending", ["release", "exit", "kill"])
def test_slots_return_on_release_normal_exit_and_sigkill(tmp_path: Path, ending: str) -> None:
    holder = _start(tmp_path, "holder", 2, ending=ending)
    try:
        wait_for_line(holder.out)
        with pytest.raises(test_slots.SlotError) as refused:
            test_slots.acquire(1, kind="pytest", wait_s=0.3)
        assert refused.value.reason == "wait_timeout"
        if ending == "kill":
            holder.process.send_signal(signal.SIGKILL)
            holder.process.wait(timeout=30)
            assert holder.process.returncode == -signal.SIGKILL
        else:
            holder.finish()
            assert holder.process.returncode == 0
        with test_slots.acquire(2, kind="pytest", wait_s=10) as hold:
            assert hold.count == 2 and hold.waited < 5
    finally:
        holder.finish()
    report = test_slots.status()
    assert report["holders"] == [] and report["queue"] == [] and report["slots_in_use"] == 0


def test_slots_return_when_the_holder_raises() -> None:
    with pytest.raises(RuntimeError, match="boom"), test_slots.acquire(2, kind="pytest") as hold:
        assert test_slots.status()["slots_in_use"] == 2 == hold.count
        raise RuntimeError("boom")
    with test_slots.acquire(2, kind="pytest", wait_s=0.5) as again:
        assert again.count == 2
    assert test_slots.status()["slots_in_use"] == 0


def test_queue_is_fifo_and_a_large_request_is_not_starved(tmp_path: Path) -> None:
    busy = test_slots.acquire(1, kind="pytest")
    big = _start(tmp_path, "big", 2)
    small = None
    try:
        wait_for_line(big.queued)
        small = _start(tmp_path, "small", 1)
        assert "queue position 2/2" in wait_for_line(small.queued)
        queue = test_slots.status()["queue"]
        assert [(entry["position"], entry["requested"]) for entry in queue] == [(1, 2), (2, 1)]
        # One slot is free, yet the small request queued behind the large one must not take it.
        busy.release()
        assert wait_for_line(big.out).split()[0] == "2"
        assert not small.out.exists()
        big_acquired = float(wait_for_line(big.out).split()[1])
        big.finish()
        assert float(wait_for_line(small.out).split()[1]) > big_acquired
    finally:
        busy.release()
        for child in (big, small):
            if child is not None:
                child.finish()


def test_a_request_larger_than_the_pool_is_capped_not_deadlocked() -> None:
    with test_slots.acquire(5, kind="pytest", wait_s=2) as hold:
        assert (hold.requested, hold.count, hold.pool_size) == (5, 2, 2)


def test_wait_timeout_is_a_typed_refusal_that_leaves_no_ticket() -> None:
    with test_slots.acquire(2, kind="pytest"):
        started = time.monotonic()
        with pytest.raises(test_slots.SlotError) as refused:
            test_slots.acquire(1, kind="gate", wait_s=0.3)
        assert time.monotonic() - started < 10
        assert refused.value.reason == "wait_timeout"
        assert str(refused.value).startswith("test_slots_wait_timeout:")
        assert test_slots.status()["queue"] == []


def test_stale_slot_files_and_tickets_do_not_block(pool: Path) -> None:
    pool.mkdir(mode=0o700)
    for index in range(2):
        (pool / f"slot-{index:03d}.lock").write_text('{"task_id": "gone", "pid": 1}\n')
    for directory in ("queue", "holders"):
        (pool / directory).mkdir(mode=0o700)
        (pool / directory / f"00000000000000000001-{directory}.ticket").write_text('{"requested": 2}\n')
    with test_slots.acquire(2, kind="pytest", wait_s=2) as hold:
        assert hold.count == 2 and hold.queue_position == 1
        assert test_slots.status()["queue"] == []
    assert not any((pool / "queue").glob("0*.ticket")) and not any((pool / "holders").glob("0*.ticket"))


def _dead_tickets(pool: Path, count: int) -> None:
    """Tickets runs killed while waiting or holding leave behind: regular files that nobody locks."""
    pool.mkdir(mode=0o700, exist_ok=True)
    for directory in ("queue", "holders"):
        (pool / directory).mkdir(mode=0o700, exist_ok=True)
        for index in range(count):
            (pool / directory / f"{index:020d}-dead.ticket").write_text('{"requested": 1}\n')


def test_more_dead_tickets_than_the_scan_limit_are_reaped_not_refused_forever(
    pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(test_slots, "MAX_TICKETS", 4)
    _dead_tickets(pool, 6)
    # The read-only view stays bounded and says why; the next waiter reaps the dead tickets and is served.
    assert test_slots.status()["error"]["reason"] == "pool_unavailable"
    with test_slots.acquire(2, kind="pytest", wait_s=2) as hold:
        assert hold.count == 2
    assert not any((pool / "queue").glob("*-dead.ticket")) and not any((pool / "holders").glob("*-dead.ticket"))
    report = test_slots.status()
    assert report["error"] is None and report["queue"] == [] and report["holders"] == []


def test_more_live_tickets_than_the_scan_limit_are_still_refused(pool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_slots, "MAX_TICKETS", 4)
    _dead_tickets(pool, 4)
    held = []
    try:
        for path in sorted((pool / "queue").glob("*-dead.ticket")):
            fd = os.open(path, os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a waiting run's lock: this ticket is live
            held.append(fd)
        with pytest.raises(test_slots.SlotError) as refused:
            test_slots.acquire(1, kind="pytest", wait_s=2)
        assert refused.value.reason == "pool_unavailable"
        assert len(list((pool / "queue").glob("*.ticket"))) == 4  # the refused run left no ticket
    finally:
        for fd in held:
            os.close(fd)


# ---- configuration --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cpus", "expected"),
    [(64, 32), (16, 8), (8, 4), (4, 2), (3, 2), (2, 2), (1, 2), (None, 2)],
    ids=lambda value: str(value),
)
def test_default_pool_size_is_half_the_cpus_with_a_floor_of_two(
    cpus: int | None, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(test_slots.COUNT_ENV)
    monkeypatch.setattr(test_slots.os, "cpu_count", lambda: cpus)
    assert test_slots.pool_size() == expected


@pytest.mark.parametrize("value", ["1", "8", "64"])
def test_explicit_pool_size_overrides_cpu_default(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_slots.os, "cpu_count", lambda: 16)
    assert test_slots.pool_size({test_slots.COUNT_ENV: value}) == int(value)


@pytest.mark.parametrize(
    ("ci", "setting", "expected"),
    [(None, None, True), ("true", None, False), ("1", None, False), ("false", None, True), ("true", "on", True)],
)
def test_ci_runs_unchanged_unless_explicitly_enabled(ci: str | None, setting: str | None, expected: bool) -> None:
    environ = {key: value for key, value in (("CI", ci), (test_slots.ENABLE_ENV, setting)) if value is not None}
    assert test_slots.enabled(environ) is expected


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (test_slots.ENABLE_ENV, "maybe"),
        (test_slots.COUNT_ENV, "0"),
        (test_slots.COUNT_ENV, "-1"),
        (test_slots.COUNT_ENV, "two"),
        (test_slots.COUNT_ENV, "1.5"),
        (test_slots.WAIT_ENV, "-1"),
        (test_slots.WAIT_ENV, "nan"),
        (test_slots.WAIT_ENV, "soon"),
        (test_slots.DIR_ENV, "relative/pool"),
        (test_slots.PRIORITY_ENV, "urgent"),
    ],
)
def test_invalid_configuration_is_refused(name: str, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(test_slots.SlotError) as refused:
        test_slots.acquire(1, kind="pytest", wait_s=0.1)
    assert refused.value.reason == "invalid_configuration"
    assert test_slots.status()["error"]["reason"] == "invalid_configuration"


# ---- the pool directory ---------------------------------------------------------------------------------------


def test_pool_directory_is_private_to_this_user(pool: Path) -> None:
    pool.mkdir(mode=0o755)
    pool.chmod(0o755)
    with test_slots.acquire(1, kind="pytest"):
        info = pool.stat()
        assert stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid()
        for entry in pool.rglob("*"):
            assert entry.stat().st_uid == os.geteuid()
            assert stat.S_IMODE(entry.stat().st_mode) & 0o077 == 0, entry.name


def test_default_pool_lives_under_the_fleet_scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(test_slots.DIR_ENV)
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    expected = tmp_path / "scratch" / f"test-slots-{os.geteuid()}"
    assert test_slots.pool_dir() == expected
    with test_slots.acquire(1, kind="pytest"):
        assert expected.is_dir()
    assert test_slots.status()["location"] == "default"


@pytest.mark.parametrize("marker", ["checkout", "worktree", "git_directory", "bare_repository"])
def test_a_pool_inside_any_git_checkout_or_git_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir(mode=0o700)  # private whatever the umask, so only the Git marker makes the path unusable
    if marker == "checkout":
        (root / ".git").mkdir()
        target = root / "batch_state" / "pool"
    elif marker == "worktree":
        (root / ".git").write_text("gitdir: /elsewhere\n")
        target = root / "pool"
    elif marker == "git_directory":
        target = root / ".git" / "pool"
    else:
        for name in ("objects", "refs"):
            (root / name).mkdir()
        (root / "HEAD").write_text("ref: refs/heads/main\n")
        target = root / "pool"
    monkeypatch.setenv(test_slots.DIR_ENV, str(target))
    with pytest.raises(test_slots.SlotError) as refused:
        test_slots.acquire(1, kind="pytest")
    assert refused.value.reason == "pool_unavailable"
    assert "Git" in str(refused.value)
    assert not target.exists()


def test_a_symlinked_pool_directory_is_refused(tmp_path: Path, pool: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    pool.symlink_to(real)
    with pytest.raises(test_slots.SlotError) as refused:
        test_slots.acquire(1, kind="pytest")
    assert refused.value.reason == "pool_unavailable"
    assert list(real.iterdir()) == []


def _pretend_owned_by_another_user(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Report ``path``'s own inode (a link itself, not its target) as owned by neither this user nor root."""
    real = path.lstat()
    key, other = (real.st_dev, real.st_ino), os.geteuid() + 1

    def reporting(original):
        def report(*args: object, **kwargs: object) -> os.stat_result:
            info = original(*args, **kwargs)
            if (info.st_dev, info.st_ino) != key:
                return info
            fields = list(info[:10])
            fields[4] = other  # st_uid
            return os.stat_result(fields)

        return report

    for name in ("lstat", "stat", "fstat"):
        monkeypatch.setattr(test_slots.os, name, reporting(getattr(os, name)))


# The same classes, in the same words, as the pre-push gate's base temp refusals (#10654).
UNSAFE_POOL_PATHS = {
    "foreign-owned-ancestor": "a directory owned by another user",
    "group-writable-ancestor": "a directory writable by group or others without the sticky bit",
    "other-writable-ancestor": "a directory writable by group or others without the sticky bit",
    "group-writable-pool": "a directory writable by group or others without the sticky bit",
    "link-to-unsafe-directory": "a directory writable by group or others without the sticky bit",
    "foreign-link-in-sticky-directory": "a link owned by another user",
    "link-loop": "a link loop",
}


def _unsafe_pool_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> tuple[Path, list[Path]]:
    """Build one pool path another user could redirect; return it and the paths that must stay absent."""
    shared, safe = tmp_path / "shared", tmp_path / "safe"
    shared.mkdir(mode=0o755)
    safe.mkdir(mode=0o700)
    if case == "foreign-owned-ancestor":
        _pretend_owned_by_another_user(monkeypatch, shared)
    elif case == "group-writable-ancestor":
        shared.chmod(0o775)
    elif case == "other-writable-ancestor":
        shared.chmod(0o757)
    elif case == "group-writable-pool":
        (shared / "pool").mkdir()
        (shared / "pool").chmod(0o775)  # an existing pool created under umask 002
        return shared / "pool", [shared / "pool" / "pool.lock", shared / "pool" / "queue"]
    elif case == "link-to-unsafe-directory":
        shared.chmod(0o777)
        (tmp_path / "link").symlink_to(shared, target_is_directory=True)
        return tmp_path / "link" / "pool", [shared / "pool"]
    elif case == "foreign-link-in-sticky-directory":
        sticky = tmp_path / "sticky"
        sticky.mkdir()
        sticky.chmod(0o1777)  # the system temp pattern: anyone may add entries, only their owner may replace them
        (sticky / "link").symlink_to(safe, target_is_directory=True)
        _pretend_owned_by_another_user(monkeypatch, sticky / "link")
        return sticky / "link" / "pool", [safe / "pool"]
    elif case == "link-loop":
        (tmp_path / "loop-a").symlink_to(tmp_path / "loop-b")
        (tmp_path / "loop-b").symlink_to(tmp_path / "loop-a")
        return tmp_path / "loop-a" / "pool", []
    return shared / "lu" / "pool", [shared / "lu"]


@pytest.mark.parametrize("case", sorted(UNSAFE_POOL_PATHS))
def test_a_pool_path_another_user_could_redirect_is_refused_before_anything_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    path, absent = _unsafe_pool_path(tmp_path, monkeypatch, case)
    monkeypatch.setenv(test_slots.DIR_ENV, str(path))

    with pytest.raises(test_slots.SlotError) as refused:
        test_slots.acquire(1, kind="pytest", wait_s=0.1)
    report = test_slots.status()

    assert refused.value.reason == "pool_unavailable"
    assert UNSAFE_POOL_PATHS[case] in refused.value.detail and str(tmp_path) not in refused.value.detail
    assert report["error"]["reason"] == "pool_unavailable" and report["pool_exists"] is False
    assert not any(os.path.lexists(entry) for entry in absent)


@pytest.mark.parametrize("case", ["absent-root", "sticky-ancestor", "link-to-safe-directory"])
def test_a_safe_pool_path_is_created_private_whatever_the_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # The pre-push gate verifies its base temp below the same scratch root and refuses a group-writable one.
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    if case == "absent-root":
        root, created = private / "a" / "b", [private / "a", private / "a" / "b"]
    elif case == "sticky-ancestor":
        sticky = tmp_path / "sticky"
        sticky.mkdir()
        sticky.chmod(0o1777)
        root, created = sticky / "scratch", [sticky / "scratch"]
    else:
        (tmp_path / "link").symlink_to(private, target_is_directory=True)
        root, created = tmp_path / "link" / "scratch", [private / "scratch"]
    monkeypatch.delenv(test_slots.DIR_ENV)
    monkeypatch.setenv(test_slots.SCRATCH_ROOT_ENV, str(root))

    previous = os.umask(0o002)
    try:
        with test_slots.acquire(1, kind="pytest", wait_s=0.1):
            report = test_slots.status()
    finally:
        os.umask(previous)

    pool = Path(os.path.realpath(root)) / f"test-slots-{os.geteuid()}"
    for directory in (*created, pool, pool / "queue", pool / "holders"):
        info = directory.lstat()
        assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid()
    assert report["error"] is None and report["slots_in_use"] == 1


# ---- visibility -----------------------------------------------------------------------------------------------


def test_status_reports_holders_by_task_and_the_queue_without_paths(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(test_slots.TASK_ENV, "impl-42")
    hold = test_slots.acquire(1, kind="pytest")
    waiter = _start(tmp_path, "waiter", 2, **{test_slots.TASK_ENV: "not a valid id!"})
    try:
        wait_for_line(waiter.queued)
        report = test_slots.status()
    finally:
        hold.release()
        waiter.finish()
    assert report["schema"] == "test-slots.status.v1"
    assert (report["enabled"], report["pool_exists"], report["pool_size"]) == (True, True, 2)
    assert (report["slots_in_use"], report["slots_free"], report["queue_depth"]) == (1, 1, 1)
    assert report["release_queue_depth"] == 0
    assert report["location"] == "override" and report["error"] is None
    [holder] = report["holders"]
    assert set(holder) == {"task_id", "kind", "priority", "pid", "requested", "slots", "held_s", "waited_s"}
    assert (holder["task_id"], holder["kind"], holder["priority"], holder["slots"], holder["pid"]) == (
        "impl-42", "pytest", "normal", 1, os.getpid()
    )
    [entry] = report["queue"]
    assert set(entry) == {"position", "task_id", "kind", "priority", "pid", "requested", "waiting_s"}
    assert (entry["position"], entry["task_id"], entry["priority"], entry["requested"]) == (1, "unknown", "normal", 2)
    assert report["longest_wait_s"] == entry["waiting_s"] >= 0
    text = json.dumps(report)
    assert str(pool) not in text and str(tmp_path) not in text and "/" not in text


def test_status_is_read_only_and_reports_a_missing_or_disabled_pool(
    pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = test_slots.status()
    assert report["pool_exists"] is False and report["holders"] == [] and report["queue_depth"] == 0
    monkeypatch.setenv(test_slots.ENABLE_ENV, "off")
    assert test_slots.status()["enabled"] is False
    assert not pool.exists()
    monkeypatch.setenv(test_slots.DIR_ENV, str(pool / "absent-parent" / "pool"))
    assert test_slots.status()["pool_exists"] is False  # a missing ancestor is not created either
    assert not pool.exists()


def test_status_cli_prints_json_and_a_readable_summary(pool: Path) -> None:
    with test_slots.acquire(2, kind="pytest"):
        machine = _launch("status", "--json")
        human = _launch("status")
    assert machine.returncode == 0, machine.stderr
    assert json.loads(machine.stdout)["slots_in_use"] == 2
    assert human.returncode == 0 and "2 of 2 slots in use" in human.stdout and "pytest" in human.stdout


# ---- the launcher ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["governed", "opt_out", "disabled", "ci"])
@pytest.mark.parametrize("direct", [False, True], ids=["module", "script"])
def test_launcher_child_thread_environment(case: str, direct: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.common.thread_cap_expected import EXPECTED

    source = f"import json, os; print(json.dumps({{key: os.environ.get(key) for key in {list(EXPECTED)!r}}}))"
    extra = dict.fromkeys(EXPECTED, "8")
    extra["LU_TEST_THREAD_CAP"] = "off" if case == "opt_out" else "on"
    if case == "disabled":
        extra[test_slots.ENABLE_ENV] = "off"
    elif case == "ci":
        monkeypatch.delenv(test_slots.ENABLE_ENV)
        extra["CI"] = "true"
    entry = [str(machinery_path("common/test_slots.py"))] if direct else ["-m", "lu_machinery.common.test_slots"]
    result = subprocess.run(
        [sys.executable, *entry, "run", "--", sys.executable, "-c", source],
        cwd=REPO_ROOT,
        env=_child_env(**extra),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    expected = EXPECTED if case == "governed" else dict.fromkeys(EXPECTED, "8")
    assert json.loads(result.stdout) == expected


@pytest.mark.parametrize(
    ("arguments", "expected", "auto"),
    [
        (["-n", "8"], ["-n", "2"], "2"),
        (["-n8"], ["-n2"], "2"),
        (["--numprocesses=8"], ["--numprocesses=2"], "2"),
        (["-n", "auto"], ["-n", "2"], "2"),
        (["--numprocesses", "1", "-q"], ["--numprocesses", "1", "-q"], "1"),
        (["-q"], ["-q"], "1"),
    ],
)
def test_launcher_limits_the_wrapped_run_to_the_slots_it_holds(
    arguments: list[str], expected: list[str], auto: str
) -> None:
    """Visible ``-n`` values are rewritten; a hidden ``-n auto`` is capped through xdist's own variable."""
    result = _launch("run", "--", sys.executable, "-c", PRINTER, *arguments)
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    assert seen["argv"] == expected
    assert seen["holder"] is not None and seen["holder"].split(":", 1)[0] == auto
    assert seen["auto"] == auto
    assert test_slots.status()["slots_in_use"] == 0


@pytest.mark.parametrize(
    ("arguments", "cap", "expected", "auto", "held"),
    [
        (["-n", "auto"], "1", ["-n", "1"], "1", "1"),
        (["-n", "auto"], "0", ["-n", "0"], "0", "1"),
        (["-n", "auto"], "9", ["-n", "2"], "2", "2"),
        (["-n", "8"], "1", ["-n", "2"], "1", "2"),
        (["-q"], "0", ["-q"], "0", "1"),
    ],
)
def test_launcher_never_raises_an_existing_auto_worker_cap(
    arguments: list[str], cap: str, expected: list[str], auto: str, held: str
) -> None:
    """``PYTEST_XDIST_AUTO_NUM_WORKERS`` may already cap ``-n auto`` (a driver scope's memory cap, #9624).

    ``-n auto`` then asks for no more slots than that cap and never starts more workers; ``0`` stays serial.
    """
    result = _launch("run", "--", sys.executable, "-c", PRINTER, *arguments, **{test_slots.XDIST_AUTO_ENV: cap})
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    assert seen["argv"] == expected
    assert seen["holder"] is not None and seen["holder"].split(":", 1)[0] == held
    assert seen["auto"] == auto


def test_launcher_holds_slots_for_the_command_and_passes_its_exit_code() -> None:
    probe = (
        "import sys; from lu_machinery.common import test_slots; report = test_slots.status(); "
        "print(report['slots_in_use'], report['holders'][0]['kind']); sys.exit(3)"
    )
    result = _launch("run", "--slots", "2", "--", sys.executable, "-c", probe)
    assert result.returncode == 3, result.stderr
    assert result.stdout.split() == ["2", "launcher"]
    assert test_slots.status()["slots_in_use"] == 0


@pytest.mark.parametrize(("size", "concurrent"), [(3, False), (4, True)], ids=["pool_too_small", "pool_fits_both"])
def test_two_concurrent_wrapped_runs_never_exceed_the_pool(tmp_path: Path, size: int, concurrent: bool) -> None:
    """Two wrapped ``-n 2`` runs started together overlap only when the pool holds both of them."""
    probe = textwrap.dedent(
        """\
        import json, sys, time
        from pathlib import Path
        from lu_machinery.common import test_slots

        own, other = Path(sys.argv[1]), Path(sys.argv[2])
        Path(f"{own}.started").touch()
        overlapped, deadline = False, time.monotonic() + 5
        while time.monotonic() < deadline:
            if Path(f"{other}.started").exists():
                overlapped = not Path(f"{other}.done").exists()
                break
            time.sleep(0.02)
        in_use = test_slots.status()["slots_in_use"]
        own.write_text(json.dumps({"argv": sys.argv[3:], "overlapped": overlapped, "in_use": in_use}))
        Path(f"{own}.done").touch()
        """
    )
    first, second = tmp_path / "first", tmp_path / "second"
    wrapped = [sys.executable, "-m", "lu_machinery.common.test_slots", "run", "--", sys.executable, "-c", probe]
    runs = [
        subprocess.Popen(
            [*wrapped, str(own), str(other), "-n", "2"],
            cwd=REPO_ROOT,
            env=_child_env(**{test_slots.COUNT_ENV: str(size)}),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        for own, other in ((first, second), (second, first))
    ]
    for run in runs:
        _, stderr = run.communicate(timeout=60)
        assert run.returncode == 0, stderr
    results = [json.loads(path.read_text()) for path in (first, second)]
    assert [result["argv"] for result in results] == [["-n", "2"], ["-n", "2"]]
    assert all(result["in_use"] <= size for result in results)
    assert any(result["overlapped"] for result in results) is concurrent
    assert test_slots.status()["slots_in_use"] == 0


def test_a_nested_launch_runs_inside_its_holders_slots() -> None:
    nested = [
        sys.executable,
        "-m",
        "lu_machinery.common.test_slots",
        "run",
        "--",
        sys.executable,
        "-c",
        "print('nested ok')",
    ]
    result = _launch("run", "--", *nested, timeout=30, **{test_slots.COUNT_ENV: "1", test_slots.WAIT_ENV: "5"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "nested ok"


def test_a_dead_holder_marker_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(test_slots.HOLDER_ENV, f"2:{tmp_path / 'pool' / 'holders' / 'gone.ticket'}")
    assert test_slots.inherited_hold() is None
    with test_slots.acquire(1, kind="pytest") as hold:
        monkeypatch.setenv(test_slots.HOLDER_ENV, hold.marker())
        assert test_slots.inherited_hold() == 1
    assert test_slots.inherited_hold() is None


def test_launcher_wait_timeout_is_typed_and_shows_the_queue_position() -> None:
    with test_slots.acquire(2, kind="pytest"):
        result = _launch("run", "--", sys.executable, "-c", "print('ran')", **{test_slots.WAIT_ENV: "0.5"})
    assert result.returncode == test_slots.EXIT_REFUSED == 75
    assert "ran" not in result.stdout
    assert "queue position 1/1" in result.stderr
    verdict = json.loads(next(line for line in result.stderr.splitlines() if line.startswith('{"test_slots"')))
    assert verdict["test_slots"]["outcome"] == "refused" and verdict["test_slots"]["reason"] == "wait_timeout"


def test_disabled_pool_runs_the_command_unchanged(pool: Path) -> None:
    result = _launch("run", "--", sys.executable, "-c", PRINTER, "-n", "8", **{test_slots.ENABLE_ENV: "off"})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"argv": ["-n", "8"], "holder": None, "auto": None}
    assert not pool.exists()


# ---- host-binding namespace isolation (#1642) ----------------------------------------------------------------


def _namespace_prefix_or_skip(binding_path: Path) -> list[str]:
    try:
        prefix = test_slots._namespace_prefix(binding_path)
    except test_slots.SlotError as error:
        if error.reason == "namespace_unavailable":
            pytest.skip(f"unprivileged bwrap namespace unavailable here: {error.detail}")
        raise
    probe = subprocess.run([*prefix, "--", "true"], capture_output=True, text=True, timeout=30, check=False)
    if probe.returncode != 0:
        pytest.skip(f"unprivileged bwrap namespace unavailable here: {probe.stderr.strip()[:200]}")
    return prefix


def _synthetic_binding_runner(binding_path: Path, *run_args: str) -> list[str]:
    """``test_slots run`` with ``binding_path`` as its host binding, in a fresh interpreter."""
    bootstrap = _proof_bootstrap() + (
        "import sys; "
        "test_slots.DEFAULT_HOST_CONTEXT_PATH = Path(sys.argv[1]); "
        "raise SystemExit(test_slots.main(sys.argv[2:]))"
    )
    return [sys.executable, "-c", bootstrap, str(binding_path), "run", *run_args]


def test_namespace_setup_hides_host_binding_from_test_children(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: test children reading the live host binding.

    Verifies that the runner's bwrap prefix mounts an empty read-only tmpfs over the host binding
    directory so both the test process and its child subprocesses see no binding, and that ``_run``
    routes governed, disabled and review-hold runs through that namespace.
    """
    assert str(test_slots.DEFAULT_HOST_CONTEXT_PATH) == "/etc/machinery/host.v1.json"
    binding_dir = tmp_path / "etc-machinery"
    binding_dir.mkdir(mode=0o755)
    binding_path = binding_dir / "host.v1.json"
    binding_path.write_text('{"schema": "machinery.host.v1"}\n', encoding="utf-8")

    assert test_slots._host_binding_present(binding_path) is True
    assert test_slots._host_binding_present(tmp_path / "absent" / "host.v1.json") is False
    # Inside an existing user-namespace sandbox, a /dev/null bind mask is already hidden; on the host or for a
    # regular file it stays treated as present (F1).
    with monkeypatch.context() as patched:
        patched.setattr(test_slots, "user_namespaced", lambda: True)
        assert test_slots._host_binding_present(binding_path) is True
        assert test_slots._host_binding_present(Path("/dev/null")) is False
    with monkeypatch.context() as patched:
        patched.setattr(test_slots, "user_namespaced", lambda: False)
        assert test_slots._host_binding_present(Path("/dev/null")) is True

    # Build and exercise a real bwrap namespace against the synthetic binding directory.
    prefix = _namespace_prefix_or_skip(binding_path)
    assert "--die-with-parent" in prefix and "--tmpfs" in prefix and "--remount-ro" in prefix and str(binding_dir) in prefix

    # Verify a real user-namespaced sandbox with --disable-userns and a /dev/null mask (as write_boundary mounts)
    # skips nested bwrap instead of failing with namespace_unavailable.
    masked_probe = subprocess.run(
        [
            prefix[0],
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--unshare-user",
            "--disable-userns",
            "--ro-bind",
            "/dev/null",
            str(binding_path),
            "--",
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; from lu_machinery.common import test_slots; "
            "print(test_slots._host_binding_present(Path(sys.argv[1])))",
            str(binding_path),
        ],
        cwd=REPO_ROOT,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert masked_probe.returncode == 0, masked_probe.stderr
    assert masked_probe.stdout.strip() == "False"

    child_probe = textwrap.dedent(
        """\
        import errno, json, os, subprocess, sys
        from pathlib import Path

        binding = Path(sys.argv[1])
        ro_errno = None
        try:
            (binding.parent / "probe").write_text("x", encoding="utf-8")
        except OSError as exc:
            ro_errno = exc.errno
        grandchild = subprocess.run(
            [sys.executable, "-c", "import os, sys; print(os.path.lexists(sys.argv[1]))", str(binding)],
            capture_output=True, text=True, check=True, timeout=30,
        )
        print(json.dumps({
            "exists": os.path.lexists(binding),
            "entries": os.listdir(binding.parent),
            "ro_errno": ro_errno,
            "grandchild_exists": grandchild.stdout.strip(),
        }))
        """
    )
    probe_result = subprocess.run(
        [*prefix, "--", sys.executable, "-c", child_probe, str(binding_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert probe_result.returncode == 0, probe_result.stderr
    seen = json.loads(probe_result.stdout)
    assert seen["exists"] is False
    assert seen["entries"] == []
    assert seen["ro_errno"] in {errno.EROFS, errno.EACCES, errno.EPERM}
    assert seen["grandchild_exists"] == "False"

    # Verify _run joins the namespace before it holds slots and execs the command unchanged, for governed and
    # disabled modes. The join is recorded, not performed: setns would move this test process.
    default_scratch = tmp_path / "default-scratch"
    captured: list[tuple[list[str], dict[str, str], str | None]] = []
    joined: list[tuple[Path, tuple[str, ...]]] = []

    def fake_exec(cmd: list[str], env: dict[str, str], *, on_error: str | None = None) -> int:
        captured.append((cmd, env, on_error))
        return 0

    def fake_join(path: Path, *, pool_mounts: tuple[str, ...] = ()) -> None:
        joined.append((path, pool_mounts))

    def fake_exec_held(cmd: list[str], env: dict[str, str], hold: test_slots.Hold, _auto_cap: int | None) -> int:
        hold.release()
        return fake_exec(cmd, env)

    with monkeypatch.context() as patched:
        patched.setattr(test_slots, "DEFAULT_HOST_CONTEXT_PATH", binding_path)
        patched.setattr(test_slots, "DEFAULT_SCRATCH_ROOT", default_scratch)
        patched.setattr(test_slots, "_exec", fake_exec)
        patched.setattr(test_slots, "_exec_held", fake_exec_held)
        patched.setattr(test_slots, "_join_isolated_namespace", fake_join)
        assert test_slots.main(["run", "--slots", "1", "--", sys.executable, "-c", "pass"]) == 0
        cmd, child_env, on_error = captured.pop()
        target = test_slots._default_pool()
        assert joined.pop() == (
            binding_path,
            (
                "--bind",
                os.path.realpath(pool),
                str(target),
                "--ro-bind",
                os.path.realpath(pool / test_slots.RELEASE_QUEUE_DIR),
                str(target / test_slots.RELEASE_QUEUE_DIR),
                "--tmpfs",
                str(pool),
                "--remount-ro",
                str(pool),
            ),
        )
        assert on_error is None
        assert cmd == [sys.executable, "-c", "pass"]
        assert test_slots.DIR_ENV not in child_env

        # Disabled pool still hides the host binding without creating the pool directory.
        untouched = tmp_path / "untouched-pool"
        patched.setenv(test_slots.DIR_ENV, str(untouched))
        patched.setenv(test_slots.ENABLE_ENV, "off")
        assert test_slots.main(["run", "--", sys.executable, "-c", "pass"]) == 0
        cmd, _disabled_env, on_error = captured.pop()
        assert joined.pop() == (binding_path, ())
        assert cmd == [sys.executable, "-c", "pass"] and on_error is None
        assert not untouched.exists()

    # On a bound host, verify the live runner hides the real default host binding end to end.
    if test_slots.DEFAULT_HOST_CONTEXT_PATH.exists():
        live = _launch(
            "run",
            "--slots",
            "1",
            "--",
            sys.executable,
            "-c",
            "import os, sys; print(os.path.lexists(sys.argv[1]))",
            str(test_slots.DEFAULT_HOST_CONTEXT_PATH),
        )
        assert live.returncode == 0, live.stderr
        assert live.stdout.strip() == "False"


def test_namespaced_command_can_start_its_own_sandbox(tmp_path: Path, pool: Path) -> None:
    """Defect class: the slot launcher prevents a sandboxed child from creating its namespaces.

    Run as a child of ``bwrap``, the command inherits what ``bwrap`` imposes on its children (no new privileges,
    and any confinement a host security policy attaches to them), so a test command such as a release sandbox could
    not start ``bwrap`` itself. The command must keep the runner's own confinement, still see the binding hidden,
    hold no capabilities, and be able to start a nested sandbox that also sees the binding hidden.
    """
    binding_dir = tmp_path / "etc-machinery"
    binding_dir.mkdir(mode=0o755)
    binding_path = binding_dir / "host.v1.json"
    binding_path.write_text('{"schema": "machinery.host.v1"}\n', encoding="utf-8")
    bwrap = _namespace_prefix_or_skip(binding_path)[0]
    child = textwrap.dedent(
        """\
        import json, os, subprocess, sys

        def confinement():
            try:
                with open("/proc/self/attr/current", encoding="utf-8") as handle:
                    return handle.read().strip()
            except OSError:
                return None

        status = dict(line.split(":\\t", 1) for line in open("/proc/self/status", encoding="ascii").read().splitlines())
        nested = subprocess.run(
            [sys.argv[1], "--ro-bind", "/", "/", "--dev", "/dev", "--", sys.executable, "-c",
             "import os, sys; print(os.path.lexists(sys.argv[1]))", sys.argv[2]],
            capture_output=True, text=True, timeout=30, check=False,
        )
        print(json.dumps({
            "confinement": confinement(), "no_new_privs": status["NoNewPrivs"].strip(),
            "cap_eff": status["CapEff"].strip(), "cap_bnd": status["CapBnd"].strip(),
            "exists": os.path.lexists(sys.argv[2]), "nested": [nested.returncode, nested.stdout.strip(), nested.stderr],
        }))
        """
    )
    result = subprocess.run(
        _synthetic_binding_runner(binding_path, "--slots", "1", "--", sys.executable, "-c", child, bwrap, str(binding_path)),
        cwd=REPO_ROOT,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    try:
        with open("/proc/self/attr/current", encoding="utf-8") as handle:
            own_confinement: str | None = handle.read().strip()
    except OSError:
        own_confinement = None
    own_no_new_privs = next(
        line.split(":", 1)[1].strip() for line in Path("/proc/self/status").read_text().splitlines() if line.startswith("NoNewPrivs:")
    )
    assert (seen["confinement"], seen["no_new_privs"]) == (own_confinement, own_no_new_privs)
    assert seen["cap_eff"] == seen["cap_bnd"] == "0000000000000000"
    assert seen["exists"] is False
    assert seen["nested"] == [0, "False", ""]


@pytest.mark.parametrize(
    "failure_mode",
    [
        "missing_bwrap",
        "bwrap_fails",
        "bwrap_does_not_hide",
        "symlink_binding_dir",
        "disabled_still_refuses",
        "non_review_outer_hold",
    ],
)
def test_namespace_refuses_fail_closed_when_host_binding_cannot_be_hidden(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure_mode: str
) -> None:
    """Defect class: test children reading the live host binding.

    When the default host binding is present and the mount namespace cannot be created or verified,
    ``test_slots run`` must refuse with exit 75, typed ``namespace_unavailable`` JSON, no leaked paths,
    and must never execute the target command (even with ``LU_TEST_SLOTS=off`` or an outer non-review hold).
    """
    real_dir = tmp_path / "real-etc-machinery"
    real_dir.mkdir(mode=0o755)
    if failure_mode == "symlink_binding_dir":
        binding_dir = tmp_path / "link-etc-machinery"
        binding_dir.symlink_to(real_dir, target_is_directory=True)
        (real_dir / "host.v1.json").write_text("{}\n", encoding="utf-8")
    else:
        binding_dir = real_dir
        (binding_dir / "host.v1.json").write_text("{}\n", encoding="utf-8")
    binding_path = binding_dir / "host.v1.json"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(mode=0o700)
    if failure_mode == "bwrap_fails":
        bwrap = fake_bin / "bwrap"
        bwrap.write_text("#!/bin/sh\necho 'bwrap: denied' >&2\nexit 1\n", encoding="utf-8")
        bwrap.chmod(0o700)
    elif failure_mode == "bwrap_does_not_hide":
        # Runs the holder after '--' without creating a namespace: joining it must refuse, not run the command.
        bwrap = fake_bin / "bwrap"
        bwrap.write_text(
            "#!/bin/sh\n"
            "while [ \"$#\" -gt 0 ]; do\n"
            "  if [ \"$1\" = '--' ]; then shift; exec \"$@\"; fi\n"
            "  shift\n"
            "done\n"
            "exit 2\n",
            encoding="utf-8",
        )
        bwrap.chmod(0o700)

    monkeypatch.setattr(test_slots, "DEFAULT_HOST_CONTEXT_PATH", binding_path)
    monkeypatch.setattr(test_slots, "DEFAULT_SCRATCH_ROOT", tmp_path / "default-scratch")
    if failure_mode != "non_review_outer_hold":
        monkeypatch.setattr(test_slots, "_BWRAP_SEARCH_DIRS", (str(fake_bin),))
    if failure_mode == "disabled_still_refuses":
        monkeypatch.setenv(test_slots.ENABLE_ENV, "off")

    ran = tmp_path / "command-ran"
    outer_hold = test_slots.acquire(1, kind="pytest") if failure_mode == "non_review_outer_hold" else None
    try:
        if outer_hold is not None:
            monkeypatch.setenv(test_slots.HOLDER_ENV, outer_hold.marker())
        code = test_slots.main(
            ["run", "--", sys.executable, "-c", f"from pathlib import Path; Path({str(ran)!r}).write_text('ran')"]
        )
    finally:
        if outer_hold is not None:
            outer_hold.release()
    captured = capsys.readouterr()

    assert code == test_slots.EXIT_REFUSED == 75
    assert not ran.exists()
    assert "test_slots_namespace_unavailable" in captured.err
    assert str(tmp_path) not in captured.err
    verdict = json.loads(next(line for line in captured.err.splitlines() if line.startswith('{"test_slots"')))
    assert verdict == {"test_slots": {"outcome": "refused", "reason": "namespace_unavailable"}}


def test_holder_pid_wait_survives_a_descriptor_above_fd_setsize() -> None:
    """Defect class: select() refuses fd >= FD_SETSIZE (1024); a runner holding that many must still read the pid."""
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    descriptors: list[int] = []
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(limits[0], min(limits[1], 2048)), limits[1]))
        read_fd, write_fd = os.pipe()
        descriptors += [read_fd, write_fd]
        high = fcntl.fcntl(read_fd, fcntl.F_DUPFD_CLOEXEC, 1024)
        descriptors.append(high)
        os.write(write_fd, b"4242\n")
        assert test_slots._holder_pid(high) == 4242
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)


def test_killed_runner_does_not_orphan_namespaced_test_child(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a killed runner orphans its namespaced test child.

    Verifies that the namespace holder dies with the runner (``--die-with-parent``), that the runner
    joins the namespace and execs into the test command itself, and that a single-PID ``SIGKILL``
    of the runner terminates the namespaced test command and frees its slots in both enabled and
    disabled pool modes.
    """
    synthetic_dir = tmp_path / "etc-machinery"
    synthetic_dir.mkdir(mode=0o755)
    synthetic_binding = synthetic_dir / "host.v1.json"
    synthetic_binding.write_text('{"schema": "machinery.host.v1"}\n', encoding="utf-8")
    prefix = _namespace_prefix_or_skip(synthetic_binding)
    assert "--die-with-parent" in prefix

    def _runner_exited(proc: subprocess.Popen[str]) -> bool:
        return proc.poll() is not None

    def _pid_gone(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    child_script = (
        "import os, signal, sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(f'{os.getpid()}\\n', encoding='utf-8'); "
        "signal.pause()"
    )
    use_live_binding = test_slots._host_binding_present()

    for mode in ("on", "off"):
        pid_file = tmp_path / f"child-{mode}.pid"
        if use_live_binding:
            argv = [
                sys.executable,
                "-m",
                "lu_machinery.common.test_slots",
                "run",
                "--slots",
                "1",
                "--",
                sys.executable,
                "-c",
                child_script,
                str(pid_file),
            ]
        else:
            argv = _synthetic_binding_runner(
                synthetic_binding, "--slots", "1", "--", sys.executable, "-c", child_script, str(pid_file)
            )
        runner = subprocess.Popen(
            argv,
            cwd=REPO_ROOT,
            env=_child_env(**{test_slots.ENABLE_ENV: mode}),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        child_pid: int | None = None
        try:
            raw_pid = wait_for_line(pid_file, timeout=15.0, stop_if=functools.partial(_runner_exited, runner))
            child_pid = int(raw_pid)
            assert child_pid == runner.pid  # the runner execs into the command; no process sits between
            if mode == "on":
                assert test_slots.status()["slots_in_use"] == 1
            os.kill(runner.pid, signal.SIGKILL)
            runner.wait(timeout=10.0)
            wait_until(
                functools.partial(_pid_gone, child_pid),
                timeout=5.0,
                message=f"namespaced child ({mode}) exited after single-PID runner SIGKILL",
            )
            if mode == "on":
                assert test_slots.status()["slots_in_use"] == 0
        finally:
            if child_pid is not None and not _pid_gone(child_pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=5.0)
            if runner.stderr is not None:
                runner.stderr.close()


def _proof_path(tmp_path, monkeypatch):
    from lu_machinery.common import admission_memory

    path = tmp_path / "system" / "test-slots.v1"
    path.parent.mkdir(mode=0o755)
    monkeypatch.setattr(admission_memory, "DRAIN_PROOF", path)
    monkeypatch.setitem(test_slots._memory["generation"].__globals__, "DRAIN_PROOF", path)
    return path


def _capacity_fixture(tmp_path, monkeypatch, *, ceiling=5, age_ns=0):
    from lu_machinery.common import admission_memory

    directory = tmp_path / "slice"
    directory.mkdir()
    (directory / "memory.current").write_text("1")
    (directory / "memory.stat").write_text("active_file 0\ninactive_file 0\n")
    (directory / "memory.high").write_text("10")
    (directory / "memory.max").write_text("12")
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(test_slots.COUNT_ENV, "8")
    pool = test_slots._open_pool(os.environ)
    proof = _proof_path(tmp_path, monkeypatch)
    with test_slots._pool_mutex(pool) as deciding:
        assert deciding
        proof.write_bytes(admission_memory.drain_challenge(pool, directory, 8) + b" " + b"0" * 64 + b" " + b"a" * 32 + b"\n")
        proof.chmod(0o444)
        admission_memory.publish(pool, directory, sampled_ns=admission_memory.time.monotonic_ns() - age_ns, size=8,
                                 charge=1, workers=1, ceiling=ceiling, expected=proof.read_bytes())
    return directory


def test_two_zero_growth_claims_cannot_reuse_capacity_and_cancelled_head_cannot_block_fifo(
    tmp_path, pool, monkeypatch,
):
    """Four of eight CPU slots fit. Two simultaneous three-slot starts must serialize even before memory grows."""
    _capacity_fixture(tmp_path, monkeypatch, ceiling=6)
    children = [_start(tmp_path, name, 3) for name in ("left", "right")]
    try:
        wait_until(lambda: any(child.out.exists() for child in children), timeout=10)
        winner, waiting = sorted(children, key=lambda child: not child.out.exists())
        assert wait_for_line(winner.out).split()[0] == "3"
        assert "queue position" in wait_for_line(waiting.queued)
        small = _start(tmp_path, "behind", 1)
        children.append(small)
        assert "queue position 2/2" in wait_for_line(small.queued)
        assert not waiting.out.exists() and not small.out.exists()
        waiting.process.terminate()
        waiting.process.wait(timeout=10)
        assert wait_for_line(small.out).split()[0] == "1"
        assert len(test_slots.locked_slots(pool, 8)) == 4
    finally:
        for child in children:
            if child.process.poll() is None:
                child.finish()
    assert test_slots.status()["slots_free"] == 8


@pytest.mark.parametrize("defect", [
    "missing", "absent-slice", "stale", "future", "truncated", "size", "link", "mutex", "slice", "pressure", "cache", "ceiling",
    "previous-boot", "old-format",
])
def test_bad_authority_cannot_expand_past_resident_slots(tmp_path, pool, monkeypatch, defect):
    """An old, mismatched or unsafe snapshot must never authorize the queued third slot."""
    from lu_machinery.common import admission_memory

    age = {"stale": admission_memory.MAX_AGE_NS + 1, "future": -admission_memory.MAX_AGE_NS}.get(defect, 0)
    directory = _capacity_fixture(tmp_path, monkeypatch, age_ns=age)
    path = pool / admission_memory.NAME
    if defect in ("missing", "absent-slice"):
        path.unlink()
        if defect == "absent-slice":
            directory.rename(tmp_path / "offline")
    elif defect == "truncated":
        path.write_bytes(path.read_bytes()[:-1])
    elif defect == "previous-boot":
        value = admission_memory.read(pool, 8)
        path.write_text(" ".join(map(str, value._replace(boot=value.boot ^ 1))) + "\n")
    elif defect == "old-format":
        fields = path.read_text().split()
        path.write_text(" ".join([fields[0], *fields[3:]]) + "\n")
    elif defect == "size":
        monkeypatch.setenv(test_slots.COUNT_ENV, "7")
    elif defect == "link":
        path.symlink_to(path.rename(tmp_path / "old"))
    elif defect == "mutex":
        (pool / "pool.lock").rename(pool / "previous")
    elif defect == "slice":
        other = tmp_path / "other-slice"
        other.mkdir()
        monkeypatch.setenv("LU_SLICE_CGROUP", str(other))
    elif defect == "pressure":
        (directory / "memory.current").write_text("2")
    elif defect == "cache":
        (directory / "memory.stat").write_text("active_file 0\nactive_file 5\ninactive_file 0\n")
    elif defect == "ceiling":
        (directory / "memory.high").write_text("4")
    with test_slots.acquire(2, kind="pytest", wait_s=0):
        with pytest.raises(test_slots.SlotError, match="wait_timeout"):
            test_slots.acquire(1, kind="pytest", wait_s=0)
        assert not test_slots.status()["queue"]
    assert test_slots.status()["slots_in_use"] == 0


@pytest.mark.parametrize(("unit", "limit", "grows"), [
    ("app.slice/lu-hand-r1-1.service", "1024", True),
    ("app.slice/lu-hand-r1-1.service", "max", False),
    ("app.slice/session.scope", "1024", False),
    ("lu.slice/lu-hand-r1-1.service", "1024", False),
])
def test_only_a_placed_worker_with_its_own_cap_grows_an_unactivated_pool(
    tmp_path, pool, monkeypatch, unit, limit, grows,
):
    """Defect class: a server with no activated slice accounting gives all its placed workers two slots together."""
    directory = tmp_path / unit
    directory.mkdir(parents=True)
    (directory / "memory.max").write_text(limit)
    (tmp_path / "lu.slice").mkdir(exist_ok=True)
    monkeypatch.delenv("LU_SLICE_CGROUP", raising=False)
    monkeypatch.setitem(test_slots._memory, "pool_cgroup", lambda env: tmp_path / "lu.slice")
    monkeypatch.setitem(test_slots._memory["managed"].__globals__, "pool_cgroup", lambda env: tmp_path / "lu.slice")
    monkeypatch.setattr(test_slots, "_own_cgroup_dir", lambda env=None: directory)
    monkeypatch.setattr(test_slots, "cgroup_slot_cap", lambda *args, **kwargs: None)
    monkeypatch.setenv(test_slots.COUNT_ENV, "3")
    pool = test_slots._open_pool(os.environ)
    with test_slots.acquire(2, kind="pytest", wait_s=0):
        assert test_slots.memory_available(pool, os.environ, 3, 1) is grows
        assert not test_slots.memory_available(pool, os.environ, 3, 2)  # the pool size always holds


def test_launcher_rejects_non_numeric_authority_and_live_out_of_range_slot(pool, tmp_path, monkeypatch):
    """A private file with unrelated content cannot cross the boundary or hide a held slot."""
    _capacity_fixture(tmp_path, monkeypatch, ceiling=10)
    with (test_slots.acquire(4, kind="pytest", wait_s=0),
          pytest.raises(test_slots.SlotError, match="exceeds the configured pool size")):
        test_slots.locked_slots(pool, 2)
    (pool / test_slots.MEMORY_FILE).write_text("unrelated fixture content")
    with pytest.raises(test_slots.SlotError, match="pool_unavailable"):
        test_slots.prepare_launcher_pool(os.environ)


@pytest.mark.parametrize("matching", [True, False])
def test_managed_runner_cannot_write_capacity_through_either_pool_path(tmp_path, pool, monkeypatch, matching):
    """An ordinary isolated test can claim extra slots but cannot change the governor's capacity."""
    _capacity_fixture(tmp_path, monkeypatch, ceiling=6)
    original = (pool / test_slots.MEMORY_FILE).read_bytes()
    if not matching:
        # A different host generation, with otherwise sufficient counters.
        import shutil

        other = shutil.copytree(tmp_path / "slice", tmp_path / "different-slice")
        monkeypatch.setenv("LU_SLICE_CGROUP", str(other))
    count = "4" if matching else "2"
    binding = tmp_path / "etc-machinery" / "host.v1.json"
    binding.parent.mkdir()
    binding.write_text("{}")
    _namespace_prefix_or_skip(binding)
    child = """
import os, sys
from pathlib import Path
from lu_machinery.common import test_slots as slots
projected = slots.pool_dir() / slots.MEMORY_FILE
assert os.statvfs(projected).f_flag & os.ST_RDONLY
original = Path(sys.argv[1]) / slots.MEMORY_FILE
assert not original.exists() or os.statvfs(original).f_flag & os.ST_RDONLY
count = int(sys.argv[2])
assert slots.inherited_hold() == slots.status()['slots_in_use'] == count
assert bool(projected.read_bytes()) == (count == 4)
if count == 2:
    assert not slots.memory_available(slots.pool_dir(), os.environ, 8, 1)
"""
    result = subprocess.run(
        _synthetic_binding_runner(binding, "--slots", count, "--", sys.executable, "-c", child, str(pool), count),
        cwd=REPO_ROOT, env=_child_env(LU_TEST_SLOTS_WAIT_S="0"), capture_output=True, text=True, timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (pool / test_slots.MEMORY_FILE).read_bytes() == original


@pytest.mark.parametrize("young_boot", [False, True], ids=["normal", "45s-uptime"])
def test_idle_governor_refreshes_live_capacity_without_an_unrelated_launch(tmp_path, pool, monkeypatch, young_boot):
    """An idle host must not strand the FIFO head after the original admission sample ages."""
    from lu_machinery.common import admission_memory

    # On a newly booted runner, backdating can write negative (invalid) timestamps.
    # Advance only the readers' nanosecond clocks. Queue waits still use real time.
    if young_boot:
        monkeypatch.setattr(time, "monotonic_ns", lambda: 45_000_000_000)
    directory = _capacity_fixture(tmp_path, monkeypatch, ceiling=6)
    age = 2 * admission_memory.MAX_AGE_NS
    now = time.monotonic_ns
    monkeypatch.setattr(time, "monotonic_ns", lambda: now() + age)
    assert time.monotonic_ns() - admission_memory.read(pool, 8).published_ns >= age
    path = pool / admission_memory.NAME
    original = path.read_bytes()
    (directory / "memory.current").write_text("2")
    with pytest.raises(test_slots.SlotError, match="wait_timeout"):
        test_slots.acquire(4, kind="pytest", wait_s=0)
    head = _start(tmp_path, "aged-head", 4, elapsed_ns=age)
    try:
        assert "queue position 1/1" in wait_for_line(head.queued)
        (directory / "memory.current").write_text("1")
        assert wait_for_line(head.out).split()[0] == "4"
    finally:
        if not head.out.exists():
            head.process.terminate()
        head.finish()
    child = "from lu_machinery.common import test_slots as s; assert s.inherited_hold() == 4"
    result = subprocess.run(
        [sys.executable, "-c", _proof_bootstrap(age) + "raise SystemExit(test_slots.main())",
         "run", "--slots", "4", "--", sys.executable, "-c", child],
        cwd=REPO_ROOT, env=_child_env(LU_TEST_SLOTS_WAIT_S="0"), capture_output=True, text=True, timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert path.read_bytes() == original
    assert test_slots.status()["slots_free"] == 8


@pytest.mark.parametrize("reader", ["admission", "launcher"])
def test_observers_wait_through_in_place_publication(tmp_path, pool, monkeypatch, reader):
    """An unlocked preflight or sandbox launcher must never see a mid-publication empty inode."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from lu_machinery.common import admission_memory
    from lu_machinery.orchestration import dispatch_admission as adm

    _capacity_fixture(tmp_path, monkeypatch, ceiling=6)
    waiting = threading.Event()
    real_lock = fcntl.flock
    inode = (pool / admission_memory.NAME).stat().st_ino

    def observe_lock(fd, mode):
        try:
            return real_lock(fd, mode)
        except BlockingIOError:
            if os.fstat(fd).st_ino == inode:
                waiting.set()
            raise

    monkeypatch.setattr(fcntl, "flock", observe_lock)
    with test_slots.acquire(3, kind="pytest", wait_s=0), ThreadPoolExecutor(max_workers=1) as executor:
        with test_slots._pool_mutex(pool) as owned, admission_memory.authority(pool, publish=True) as fd:
            assert owned
            data = os.pread(fd, 513, 0)
            os.ftruncate(fd, 0)
            future = (executor.submit(adm.probe_test_slots) if reader == "admission"
                      else executor.submit(test_slots.prepare_launcher_pool, os.environ))
            assert waiting.wait(timeout=2) and not future.done()
            assert os.pwrite(fd, data, 0) == len(data)
        result = future.result(timeout=5)
        if reader == "admission":
            assert not result.memory_error and result.locked == 3 and result.held_charge == 1
        else:
            assert pool / admission_memory.NAME in result[0]


@pytest.mark.parametrize(
    ("memory_max", "current", "file_cache", "charge_gib", "expected_cap"),
    [
        # 4 GiB max, 2.5 GiB current with 0.5 GiB file cache -> 2.0 GiB non-cache -> 2.0 GiB headroom -> 2 slots @ 1 GiB
        (4 * 1024**3, int(2.5 * 1024**3), int(0.5 * 1024**3), "1.0", 2),
        # Tight cap with < 1 slot headroom clamps to minimum 1
        (2 * 1024**3, int(1.9 * 1024**3), 0, "0.5", 1),
        # Non-cache use at or above cap still clamps to minimum 1
        (2 * 1024**3, int(2.5 * 1024**3), 0, "0.5", 1),
        # Uncapped ("max") returns None (no clamping)
        ("max", int(1.0 * 1024**3), 0, "0.5", None),
    ],
)
def test_cgroup_slot_cap_formula_and_minimum_one(
    tmp_path, memory_max, current, file_cache, charge_gib, expected_cap
):
    """Defect class: worker cgroup slot clamping miscomputes non-cache headroom, drops below 1, or clamps uncapped runs."""
    cg = tmp_path / "worker.scope"
    cg.mkdir()
    (cg / "memory.max").write_text(f"{memory_max}\n", encoding="ascii")
    (cg / "memory.current").write_text(f"{current}\n", encoding="ascii")
    (cg / "memory.stat").write_text(f"active_file {file_cache}\ninactive_file 0\n", encoding="ascii")
    env = {test_slots.SLOT_CHARGE_ENV: charge_gib}
    assert test_slots.cgroup_slot_cap(env, cgroup_dir=cg) == expected_cap


@pytest.mark.parametrize("n_flag", ["auto", "8"])
@pytest.mark.parametrize(
    ("headroom_gib", "expected_slots"),
    [
        (2.0, 2),  # 8-slot request clamped to 2 inside tight worker memory.max (1 GiB/slot)
        (0.2, 1),  # very tight worker memory.max clamps cleanly to minimum 1
    ],
)
def test_worker_cgroup_clamps_eight_slot_request_for_auto_and_explicit_n(
    tmp_path, pool, monkeypatch, n_flag, headroom_gib, expected_slots
):
    """Defect class: an 8-slot pytest run (-n auto or explicit -n 8) inside a tight worker cgroup OOM-kills itself."""
    cg = tmp_path / "worker.scope"
    cg.mkdir()
    cap_bytes = 4 * 1024**3
    non_cache_bytes = int((4.0 - headroom_gib) * 1024**3)
    cache_bytes = 256 * 1024**2
    (cg / "memory.max").write_text(f"{cap_bytes}\n", encoding="ascii")
    (cg / "memory.current").write_text(f"{non_cache_bytes + cache_bytes}\n", encoding="ascii")
    (cg / "memory.stat").write_text(f"active_file {cache_bytes}\ninactive_file 0\n", encoding="ascii")

    monkeypatch.setenv(test_slots.COUNT_ENV, "8")
    monkeypatch.setenv(test_slots.SLOT_CHARGE_ENV, "1.0")
    monkeypatch.setattr(test_slots, "_own_cgroup_dir", lambda **_kw: cg)
    monkeypatch.setattr(test_slots, "_host_binding_present", lambda *_a, **_kw: False)

    # Direct acquire clamps the held slot count and releases cleanly.
    with test_slots.acquire(8, kind="pytest", wait_s=1) as hold:
        assert hold.requested == 8
        assert hold.count == expected_slots

    # Launcher run rewrites both -n auto and explicit -n 8 and sets PYTEST_XDIST_AUTO_NUM_WORKERS.
    captured: dict[str, object] = {}

    def fake_exec(command, env, **_kw):
        captured["command"] = list(command)
        captured["auto"] = env.get(test_slots.XDIST_AUTO_ENV)
        return 0

    monkeypatch.setattr(test_slots, "_exec", fake_exec)
    rc = test_slots.main(["run", "--", "pytest", "-n", n_flag, "-q", "tests/example.py"])
    assert rc == 0
    assert captured["command"] == ["pytest", "-n", str(expected_slots), "-q", "tests/example.py"]
    assert captured["auto"] == str(expected_slots)


def test_cgroup_namespace_root_uses_validated_worker_cgroup_env_and_launcher_exports_it(
    tmp_path, pool, monkeypatch
):
    """Defect class: inside write_boundary's bwrap --unshare-all (/proc/self/cgroup reads '0::/'), worker slot clamping silently turns off (F3)."""
    cg_root = tmp_path / "cgroup"
    worker_cg = cg_root / "user.slice" / "lu-dispatch-ro.scope"
    worker_cg.mkdir(parents=True)
    cap_bytes = 4 * 1024**3
    (worker_cg / "memory.max").write_text(f"{cap_bytes}\n", encoding="ascii")
    (worker_cg / "memory.current").write_text(f"{2 * 1024**3}\n", encoding="ascii")
    (worker_cg / "memory.stat").write_text("active_file 0\ninactive_file 0\n", encoding="ascii")

    proc_cg = tmp_path / "proc_cgroup"
    proc_cg.write_text("0::/\n", encoding="utf-8")

    # Without the launcher hint, '0::/' resolves to cg_root (no memory.max -> None).
    assert test_slots._own_cgroup_dir(cgroup_root=cg_root, proc_cgroup=proc_cg, env={}) == cg_root

    # With LU_WORKER_CGROUP_DIR pointing inside cg_root, _own_cgroup_dir resolves the real worker cgroup.
    env_with_hint = {
        test_slots.WORKER_CGROUP_ENV: str(worker_cg),
        test_slots.SLOT_CHARGE_ENV: "1.0",
    }
    resolved = test_slots._own_cgroup_dir(cgroup_root=cg_root, proc_cgroup=proc_cg, env=env_with_hint)
    assert resolved == worker_cg
    assert test_slots.cgroup_slot_cap(env_with_hint, cgroup_dir=resolved) == 2

    # Out-of-root and traversal hints fail closed to None.
    outside = tmp_path / "outside"
    outside.mkdir()
    assert test_slots._own_cgroup_dir(
        cgroup_root=cg_root, proc_cgroup=proc_cg, env={test_slots.WORKER_CGROUP_ENV: str(outside)},
    ) is None
    assert test_slots._own_cgroup_dir(
        cgroup_root=cg_root, proc_cgroup=proc_cg,
        env={test_slots.WORKER_CGROUP_ENV: f"{cg_root}/../outside"},
    ) is None

    # prepare_launcher_pool exports LU_WORKER_CGROUP_DIR when host cgroup has a finite memory.max.
    monkeypatch.setattr(test_slots, "_own_cgroup_dir", lambda **_kw: worker_cg)
    _, settings = test_slots.prepare_launcher_pool(os.environ)
    assert settings[test_slots.WORKER_CGROUP_ENV] == str(worker_cg)


# ---- release-cut queue priority (#2915) -----------------------------------------------------------------------


def _use_host_cgroup_if_worker(monkeypatch: pytest.MonkeyPatch) -> bool:
    """When pytest itself runs inside a host worker cgroup, simulate a host driver cgroup for positive release tests."""
    if not test_slots._in_worker_cgroup(os.environ):
        return False
    monkeypatch.setattr(test_slots, "_proc_cgroup_path", lambda _pid="self": "/user.slice/session-test.scope")
    return True


def _managed_host_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a protected synthetic managed host binding for positive release-priority tests."""
    binding_dir = tmp_path / "etc-machinery"
    binding_dir.mkdir(mode=0o755, exist_ok=True)
    binding_path = binding_dir / "host.v1.json"
    binding_path.write_text('{"schema": "machinery.host.v1"}\n', encoding="utf-8")
    binding_path.chmod(0o444)
    monkeypatch.setattr(test_slots, "DEFAULT_HOST_CONTEXT_PATH", binding_path)
    return binding_path


def test_release_priority_waits_ahead_of_normal_waiters_without_preempting_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a queued release cut starves behind earlier normal waiters or preempts an active holder."""
    synthetic_cg = _use_host_cgroup_if_worker(monkeypatch)
    binding = _managed_host_binding(tmp_path, monkeypatch)
    busy = test_slots.acquire(2, kind="pytest")
    normal_1 = normal_2 = release_1 = None
    try:
        normal_1 = _start(tmp_path, "normal1", 2, host_cgroup=synthetic_cg, host_binding=binding)
        assert "queue position 1/1" in wait_for_line(normal_1.queued)
        normal_2 = _start(tmp_path, "normal2", 2, host_cgroup=synthetic_cg, host_binding=binding)
        assert "queue position 2/2" in wait_for_line(normal_2.queued)
        release_1 = _start(tmp_path, "release1", 2, priority="release", host_cgroup=synthetic_cg, host_binding=binding)
        release_line = wait_for_line(release_1.queued)
        assert "priority release; queue position 1/3" in release_line
        # Active holder is never preempted while release_1 waits at position 1.
        assert not release_1.out.exists()
        assert not normal_1.out.exists()
        assert not normal_2.out.exists()
        report = test_slots.status()
        assert report["slots_in_use"] == 2
        assert report["release_queue_depth"] == 1
        assert [(e["position"], e["priority"], e["requested"]) for e in report["queue"]] == [
            (1, "release", 2),
            (2, "normal", 2),
            (3, "normal", 2),
        ]
        # Release active holder -> release_1 acquires FIRST, then normal_1, then normal_2 (FCFS among normals).
        busy.release()
        rel_count, rel_at = wait_for_line(release_1.out).split()
        assert rel_count == "2"
        assert not normal_1.out.exists() and not normal_2.out.exists()
        assert test_slots.status()["holders"][0]["priority"] == "release"
        release_1.finish()
        n1_count, n1_at = wait_for_line(normal_1.out).split()
        assert n1_count == "2" and float(n1_at) >= float(rel_at)
        assert not normal_2.out.exists()
        normal_1.finish()
        n2_count, n2_at = wait_for_line(normal_2.out).split()
        assert n2_count == "2" and float(n2_at) >= float(n1_at)
    finally:
        busy.release()
        for child in (release_1, normal_1, normal_2):
            if child is not None:
                child.finish()


def test_multiple_release_waiters_stay_fcfs_and_small_normal_cannot_bypass_large_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: multiple release waiters lose FCFS ordering or a small normal waiter bypasses a larger release waiter."""
    synthetic_cg = _use_host_cgroup_if_worker(monkeypatch)
    binding = _managed_host_binding(tmp_path, monkeypatch)
    busy = test_slots.acquire(1, kind="pytest")  # 1 of 2 slots free!
    release_big = release_second = normal_small = None
    try:
        release_big = _start(tmp_path, "rel-big", 2, priority="release", host_cgroup=synthetic_cg, host_binding=binding)
        assert "priority release; queue position 1/1" in wait_for_line(release_big.queued)
        release_second = _start(
            tmp_path, "rel-second", 1, priority="release", host_cgroup=synthetic_cg, host_binding=binding
        )
        assert "priority release; queue position 2/2" in wait_for_line(release_second.queued)
        normal_small = _start(
            tmp_path, "norm-small", 1, priority="normal", host_cgroup=synthetic_cg, host_binding=binding
        )
        assert "queue position 3/3" in wait_for_line(normal_small.queued)
        report = test_slots.status()
        assert report["release_queue_depth"] == 2
        assert [(e["position"], e["priority"], e["requested"]) for e in report["queue"]] == [
            (1, "release", 2),
            (2, "release", 1),
            (3, "normal", 1),
        ]
        # 1 slot is free, yet neither release_second nor normal_small may bypass release_big.
        assert not release_big.out.exists()
        assert not release_second.out.exists()
        assert not normal_small.out.exists()
        busy.release()
        big_count, big_at = wait_for_line(release_big.out).split()
        assert big_count == "2"
        assert not release_second.out.exists() and not normal_small.out.exists()
        release_big.finish()
        sec_count, sec_at = wait_for_line(release_second.out).split()
        assert sec_count == "1" and float(sec_at) >= float(big_at)
        release_second.finish()
        norm_count, norm_at = wait_for_line(normal_small.out).split()
        assert norm_count == "1" and float(norm_at) >= float(sec_at)
    finally:
        busy.release()
        for child in (release_big, release_second, normal_small):
            if child is not None:
                child.finish()


@pytest.mark.parametrize(
    "case",
    [
        "dispatch_task_env",
        "user_namespaced",
        "unmanaged_host_unscoped_fallback",
        "worker_cgroup_slice",
        "worker_cgroup_hand",
        "worker_cgroup_unreadable",
        "worker_cgroup_env_hint",
        "review_kind",
    ],
)
def test_untrusted_callers_cannot_claim_release_priority_via_env_cli_or_api(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """Defect class: an untrusted dispatched worker, unscoped unmanaged-host fallback worker, sandboxed process, worker cgroup or review hold self-promotes to release priority."""
    monkeypatch.setattr(test_slots, "_host_binding_present", lambda *_a, **_kw: False)
    if case != "user_namespaced":
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    if case not in {"worker_cgroup_slice", "worker_cgroup_hand", "worker_cgroup_unreadable"}:
        monkeypatch.setattr(test_slots, "_proc_cgroup_path", lambda _pid="self": "/user.slice/session-test.scope")
    if case == "unmanaged_host_unscoped_fallback":
        # Unmanaged host (missing host.v1.json): dispatcher permits plain Popen fallback where workspace-write
        # workers run outside userns and outside worker cgroups and control their own environment.
        monkeypatch.setattr(test_slots, "DEFAULT_HOST_CONTEXT_PATH", tmp_path / "absent" / "host.v1.json")
    else:
        monkeypatch.setattr(test_slots, "_managed_host_binding_verified", lambda *_a, **_kw: True)

    kind = "launcher"
    if case == "dispatch_task_env":
        monkeypatch.setenv(test_slots.TASK_ENV, "impl-untrusted-99")
    elif case == "user_namespaced":
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: True)
    elif case == "worker_cgroup_slice":
        monkeypatch.setattr(
            test_slots,
            "_proc_cgroup_path",
            lambda _pid="self": "/user.slice/user-1000.slice/user@1000.service/lu.slice/lu-dispatch.slice/lu-worker-x.scope",
        )
    elif case == "worker_cgroup_hand":
        monkeypatch.setattr(
            test_slots,
            "_proc_cgroup_path",
            lambda _pid="self": "/user.slice/user-1000.slice/user@1000.service/app.slice/lu-hand-rdeadbeef-1.service",
        )
    elif case == "worker_cgroup_unreadable":
        monkeypatch.setattr(test_slots, "_proc_cgroup_path", lambda _pid="self": None)
    elif case == "worker_cgroup_env_hint":
        monkeypatch.setenv(
            test_slots.WORKER_CGROUP_ENV,
            "/sys/fs/cgroup/user.slice/user-1000.slice/lu.slice/lu-dispatch.slice/lu-worker-x.scope",
        )
    elif case == "review_kind":
        kind = "review"

    with pytest.raises(test_slots.SlotError) as api_refused:
        test_slots.acquire(1, kind=kind, priority="release", wait_s=0.1)
    assert api_refused.value.reason == "priority_refused"

    monkeypatch.setenv(test_slots.PRIORITY_ENV, "release")
    with pytest.raises(test_slots.SlotError) as env_refused:
        test_slots.acquire(1, kind=kind, wait_s=0.1)
    assert env_refused.value.reason == "priority_refused"

    if case != "review_kind":
        ran = tmp_path / "should-not-run"
        code = test_slots.main(
            [
                "run",
                "--priority",
                "release",
                "--",
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(ran)!r}).write_text('ran')",
            ]
        )
        captured = capsys.readouterr()
        assert code == test_slots.EXIT_REFUSED == 75
        assert not ran.exists()
        assert "test_slots_priority_refused" in captured.err
        verdict = json.loads(next(line for line in captured.err.splitlines() if line.startswith('{"test_slots"')))
        assert verdict == {"test_slots": {"outcome": "refused", "reason": "priority_refused"}}
    assert test_slots.status()["queue"] == []


@pytest.mark.parametrize(
    "forgery",
    [
        "mutated_normal_queue_ticket",
        "missing_ticket_fd",
        "wrong_pid_root",
        "wrong_fd",
        "review_kind",
        "unhashable_kind_list",
        "unhashable_kind_dict",
        "worker_cgroup_pid",
        "worker_task_env_pid",
    ],
)
def test_forged_release_queue_metadata_is_downgraded_fail_closed(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch, forgery: str
) -> None:
    """Defect class: a rogue process forging priority='release', mutating a normal ticket, or writing unhashable kind metadata jumps ahead of real waiters or DoSes the pool."""
    synthetic_cg = _use_host_cgroup_if_worker(monkeypatch)
    binding = _managed_host_binding(tmp_path, monkeypatch)
    busy = test_slots.acquire(2, kind="pytest")
    forged_fd: int | None = None
    forged_path: Path | None = None
    forger_proc: subprocess.Popen[str] | None = None
    real_release: Child | None = None
    try:
        # Normal-queue mutations live in pool/queue; direct release-queue forgeries test defense-in-depth on queue-release.
        target_dir = pool / "queue" if forgery == "mutated_normal_queue_ticket" else pool / test_slots.RELEASE_QUEUE_DIR
        forged_path = target_dir / "00000000000000000001-forged.ticket"
        if forgery == "worker_task_env_pid":
            # A real dispatched worker process holding a real flock on a forged release ticket with its own pid & fd.
            ready = tmp_path / "forger.ready"
            forger_script = textwrap.dedent(
                """\
                import fcntl, json, os, sys, time
                from pathlib import Path
                path, ready = Path(sys.argv[1]), Path(sys.argv[2])
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                rec = {"kind": "launcher", "priority": "release", "task_id": "unknown", "pid": os.getpid(),
                       "ticket_fd": fd, "requested": 1, "queued_at": time.time(), "userns": ""}
                os.write(fd, json.dumps(rec).encode("utf-8"))
                ready.write_text("ready\\n")
                time.sleep(60)
                """
            )
            forger_proc = subprocess.Popen(
                [sys.executable, "-c", forger_script, str(forged_path), str(ready)],
                cwd=REPO_ROOT,
                env=_child_env(**{test_slots.TASK_ENV: "impl-forger-7"}),
                text=True,
            )
            wait_for_line(ready, stop_if=lambda: forger_proc.poll() is not None)
        else:
            forged_fd = os.open(forged_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            fcntl.flock(forged_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            kind_val: object = "launcher"
            if forgery == "review_kind":
                kind_val = "review"
            elif forgery == "unhashable_kind_list":
                kind_val = ["launcher"]
            elif forgery == "unhashable_kind_dict":
                kind_val = {"kind": "launcher"}
            record: dict[str, object] = {
                "kind": kind_val,
                "priority": "release",
                "task_id": "unknown",
                "pid": 1 if forgery == "wrong_pid_root" else os.getpid(),
                "requested": 1,
                "queued_at": time.time(),
                "userns": test_slots._user_namespace(),
            }
            if forgery != "missing_ticket_fd":
                record["ticket_fd"] = forged_fd + 100 if forgery == "wrong_fd" else forged_fd
            os.write(forged_fd, json.dumps(record).encode("utf-8"))
            if forgery == "worker_cgroup_pid":
                real_cgroup = test_slots._proc_cgroup_path
                monkeypatch.setattr(
                    test_slots,
                    "_proc_cgroup_path",
                    lambda pid="self": (
                        "/user.slice/lu.slice/lu-dispatch.slice/lu-worker-forger.scope"
                        if pid == os.getpid()
                        else real_cgroup(pid)
                    ),
                )

        # Status never raises TypeError or pool error and downgrades the forged/mutated ticket to normal priority.
        report = test_slots.status()
        assert report["error"] is None
        assert report["release_queue_depth"] == 0
        assert len(report["queue"]) == 1
        assert report["queue"][0]["priority"] == "normal"

        # Mutating an active normal holder's ticket in pool/holders to priority='release' also stays normal without attestation.
        if forgery == "mutated_normal_queue_ticket":
            [holder_ticket] = list((pool / "holders").glob("*.ticket"))
            mutated = json.loads(holder_ticket.read_text(encoding="utf-8"))
            mutated["priority"] = "release"
            holder_ticket.write_text(json.dumps(mutated), encoding="utf-8")
            assert test_slots.status()["holders"][0]["priority"] == "normal"

        # A real verified release waiter STILL jumps ahead of the forged 00000000000000000001 ticket.
        real_release = _start(tmp_path, "real-rel", 2, priority="release", host_cgroup=synthetic_cg, host_binding=binding)
        queued_line = wait_for_line(real_release.queued)
        if forgery == "worker_cgroup_pid":
            assert "priority release; queue position" in queued_line
        else:
            assert "priority release; queue position 1/2" in queued_line
        report_with_real = test_slots.status()
        assert report_with_real["release_queue_depth"] == 1
        assert [(e["position"], e["priority"]) for e in report_with_real["queue"]] == [
            (1, "release"),
            (2, "normal"),
        ]
        if forgery != "worker_cgroup_pid":
            # Even while the forged 00000000000000000001 ticket stays locked, real_release acquires the freed slots.
            busy.release()
            assert wait_for_line(real_release.out).split()[0] == "2"
    finally:
        if forger_proc is not None:
            forger_proc.kill()
            forger_proc.wait(timeout=30)
        if forged_fd is not None:
            os.close(forged_fd)
        if forged_path is not None:
            with contextlib.suppress(OSError):
                forged_path.unlink()
        busy.release()
        if real_release is not None:
            real_release.finish()


def test_release_priority_launcher_strips_priority_env_and_works_with_host_binding_isolation(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: test_slots run --priority release fails after entering host-binding isolation or leaks LU_TEST_SLOTS_PRIORITY to children."""
    _use_host_cgroup_if_worker(monkeypatch)
    monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    binding_path = _managed_host_binding(tmp_path, monkeypatch)
    default_scratch = tmp_path / "default-scratch"
    monkeypatch.setattr(test_slots, "DEFAULT_SCRATCH_ROOT", default_scratch)
    monkeypatch.delenv(test_slots.DIR_ENV, raising=False)
    monkeypatch.delenv(test_slots.SCRATCH_ROOT_ENV, raising=False)

    captured: list[tuple[list[str], dict[str, str], str]] = []
    real_exec_held = test_slots._exec_held

    def fake_join(_path: Path, *, pool_mounts: tuple[str, ...] = ()) -> None:
        # Verify queue-release is always mounted read-only into the isolated child namespace.
        target_rel = str(test_slots._default_pool() / test_slots.RELEASE_QUEUE_DIR)
        assert "--ro-bind" in pool_mounts and target_rel in pool_mounts
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: True)
        monkeypatch.setattr(test_slots, "launcher_bound", lambda p: p == test_slots._default_pool())

    def fake_exec(cmd: list[str], env: dict[str, str], **_kw: object) -> int:
        captured.append((list(cmd), dict(env), "exec"))
        return 0

    held_priorities: list[str] = []

    def tracking_exec_held(cmd: list[str], env: dict[str, str], hold: test_slots.Hold, auto_cap: int | None) -> int:
        held_priorities.append(hold.priority)
        try:
            return real_exec_held(cmd, env, hold, auto_cap)
        finally:
            hold.release()

    monkeypatch.setattr(test_slots, "_join_isolated_namespace", fake_join)
    monkeypatch.setattr(test_slots, "_exec", fake_exec)
    monkeypatch.setattr(test_slots, "_exec_held", tracking_exec_held)
    monkeypatch.setenv(test_slots.PRIORITY_ENV, "release")

    rc = test_slots.main(["run", "--slots", "1", "--priority", "release", "--", sys.executable, "-c", "pass"])
    assert rc == 0
    assert held_priorities == [test_slots.PRIORITY_RELEASE]
    cmd, child_env, _ = captured.pop()
    assert cmd == [sys.executable, "-c", "pass"]
    assert test_slots.PRIORITY_ENV not in child_env

    # prepare_launcher_pool includes queue-release, neutralizes ambient LU_TEST_SLOTS_PRIORITY=release to normal,
    # and omits PRIORITY_ENV when unset.
    monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    entries, settings_with_env = test_slots.prepare_launcher_pool(os.environ)
    assert test_slots._default_pool() / test_slots.RELEASE_QUEUE_DIR in entries
    assert settings_with_env[test_slots.PRIORITY_ENV] == test_slots.PRIORITY_NORMAL
    monkeypatch.delenv(test_slots.PRIORITY_ENV, raising=False)
    _, settings_without_env = test_slots.prepare_launcher_pool(os.environ)
    assert test_slots.PRIORITY_ENV not in settings_without_env
    assert binding_path.is_file()


def test_cross_userns_and_private_pid_ns_verify_or_yield_release_priority_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: private-PID-ns readers honor native-worker-forged queue-release tickets without host-broker verification or cross-userns observers mishandle /proc/locks."""
    import socket as stdlib_socket
    import threading

    fake_pool = tmp_path / "p"
    (fake_pool / "queue").mkdir(parents=True, mode=0o700)
    (fake_pool / "holders").mkdir(parents=True, mode=0o700)
    (fake_pool / test_slots.RELEASE_QUEUE_DIR).mkdir(parents=True, mode=0o700)
    normal_forged = fake_pool / "queue" / "00000000000000000001-spoof.ticket"
    release_ticket = fake_pool / test_slots.RELEASE_QUEUE_DIR / "00000000000000000002-rel.ticket"
    worker_forged_rel = fake_pool / test_slots.RELEASE_QUEUE_DIR / "00000000000000000000-worker.ticket"
    n_fd = os.open(normal_forged, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    r_fd = os.open(release_ticket, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    w_fd = os.open(worker_forged_rel, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        fcntl.flock(n_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(r_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(w_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        spoof_record: dict[str, object] = {
            "kind": "launcher",
            "priority": "release",
            "task_id": "unknown",
            "pid": os.getpid(),
            "ticket_fd": n_fd,
            "userns": "user:[9999999999]",
        }
        rel_record: dict[str, object] = {
            "kind": "launcher",
            "priority": "release",
            "task_id": "unknown",
            "pid": os.getpid(),
            "ticket_fd": r_fd,
            "userns": "user:[9999999999]",
        }
        worker_rel_record: dict[str, object] = {
            "kind": "launcher",
            "priority": "release",
            "task_id": "unknown",
            "pid": os.getpid(),
            "ticket_fd": w_fd,
            "userns": "user:[9999999999]",
        }
        os.write(n_fd, json.dumps(spoof_record).encode("utf-8"))
        os.write(r_fd, json.dumps(rel_record).encode("utf-8"))
        os.write(w_fd, json.dumps(worker_rel_record).encode("utf-8"))

        # Private PID namespace observer WITHOUT broker: fails closed (all tickets stay normal).
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: True)
        monkeypatch.setattr(test_slots, "_in_private_pid_namespace", lambda: True)
        monkeypatch.delenv(test_slots.BROKER_ENV, raising=False)
        monkeypatch.delenv(test_slots.AGY_REVIEW_BROKER_ENV, raising=False)
        ordered_no_broker = test_slots._ordered_queue(fake_pool, reap=False)
        assert all(prio == test_slots.PRIORITY_NORMAL for _, _, prio in ordered_no_broker)

        # Private PID namespace observer WITH host broker: only broker-verified release tickets receive release rank;
        # native-worker-forged queue-release ticket (000...0000-worker.ticket) and pool/queue spoof stay normal.
        sock_path = tmp_path / "broker.sock"
        server = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
        dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            server.bind(f"/proc/self/fd/{dir_fd}/{sock_path.name}")
        finally:
            os.close(dir_fd)
        server.listen(4)
        server.settimeout(5.0)
        seen_requests: list[dict[str, object]] = []

        def serve_once() -> None:
            try:
                conn, _ = server.accept()
                with conn:
                    raw = b""
                    while chunk := conn.recv(4096):
                        raw += chunk
                    seen_requests.append(json.loads(raw.decode("utf-8")))
                    body = {"queue": [release_ticket.name], "holders": []}
                    reply = {"returncode": 0, "stdout": json.dumps(body), "stderr": ""}
                    conn.sendall(json.dumps(reply).encode("utf-8"))
            finally:
                server.close()

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        try:
            ordered_with_broker = test_slots._ordered_queue(
                fake_pool, reap=False, environ={test_slots.BROKER_ENV: str(sock_path)}
            )
        finally:
            thread.join(timeout=5.0)
        assert len(seen_requests) == 1
        assert seen_requests[0]["verb"] == "test-slots-release-verify"
        assert seen_requests[0]["payload"] == {}
        assert [(p.name, prio) for p, _, prio in ordered_with_broker] == [
            (release_ticket.name, test_slots.PRIORITY_RELEASE),
            (worker_forged_rel.name, test_slots.PRIORITY_NORMAL),
            (normal_forged.name, test_slots.PRIORITY_NORMAL),
        ]

        # Cross-userns observer in host PID namespace: PermissionError on fdinfo/environ falls back to /proc/locks.
        monkeypatch.setattr(test_slots, "_in_private_pid_namespace", lambda: False)
        monkeypatch.setattr(test_slots, "_proc_cgroup_path", lambda _pid="self": "/user.slice/lu-driver.slice/cto.scope")
        real_open = open

        def deny_proc(file: object, *args: object, **kwargs: object):
            if str(file).startswith(f"/proc/{os.getpid()}/"):
                raise PermissionError(errno.EACCES, "cross-userns denied")
            return real_open(file, *args, **kwargs)  # type: ignore[call-overload]

        monkeypatch.setattr("builtins.open", deny_proc)
        assert test_slots._verify_release_queue_ticket(release_ticket, rel_record) == test_slots.PRIORITY_RELEASE
        # Unhashable kind in release queue downgrades safely without raising TypeError.
        assert (
            test_slots._verify_release_queue_ticket(release_ticket, {**rel_record, "kind": ["launcher"]})
            == test_slots.PRIORITY_NORMAL
        )
        # Forged PID that does NOT hold FLOCK WRITE in /proc/locks -> downgraded fail-closed to normal.
        monkeypatch.setattr(test_slots, "_proc_locks_holds_write", lambda _pid, _path, **_kw: False)
        assert test_slots._verify_release_queue_ticket(release_ticket, rel_record) == test_slots.PRIORITY_NORMAL
        # Host observer (not user_namespaced) never tolerates PermissionError -> downgraded fail-closed to normal.
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
        assert test_slots._verify_release_queue_ticket(release_ticket, rel_record) == test_slots.PRIORITY_NORMAL
    finally:
        os.close(n_fd)
        os.close(r_fd)
        os.close(w_fd)


def test_release_waiter_remains_visible_to_host_transition_drain_check_without_double_counting(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a live release waiter registered in queue-release is missed by host_admission.test_slot_transition()'s queue drain check or hidden by unlinking files in pool/queue."""
    synthetic_cg = _use_host_cgroup_if_worker(monkeypatch)
    binding = _managed_host_binding(tmp_path, monkeypatch)
    busy = test_slots.acquire(2, kind="pytest")
    release_waiter: Child | None = None
    try:
        release_waiter = _start(
            tmp_path, "rel-drain", 2, priority="release", host_cgroup=synthetic_cg, host_binding=binding
        )
        assert "priority release; queue position 1/1" in wait_for_line(release_waiter.queued)
        # Release waiters live exclusively in queue-release (no mutable companion marker in pool/queue),
        # yet test_slots._scan(pool / "queue", reap=False) MUST observe the live release waiter directly.
        assert list((pool / "queue").iterdir()) == []
        drain_tickets = test_slots._scan(pool / "queue", reap=False)
        assert len(drain_tickets) == 1
        assert drain_tickets[0][0].parent == pool / test_slots.RELEASE_QUEUE_DIR
        assert drain_tickets[0][1].get("priority") == test_slots.PRIORITY_RELEASE
        # Status and ordered queue report queue_depth=1 and release_queue_depth=1 (no double-counting).
        report = test_slots.status()
        assert report["queue_depth"] == 1
        assert report["release_queue_depth"] == 1
        assert [(e["position"], e["priority"]) for e in report["queue"]] == [(1, "release")]
        # verified_release_state (host arbitration API for write_boundary._Broker) reports the live release ticket.
        verified = test_slots.verified_release_state()
        assert len(verified["queue"]) == 1
        # Once the release waiter acquires slots and finishes, both queue and queue-release drain completely.
        busy.release()
        assert wait_for_line(release_waiter.out).split()[0] == "2"
        assert test_slots._scan(pool / "queue", reap=False) == []
        assert test_slots._scan(pool / test_slots.RELEASE_QUEUE_DIR, reap=False) == []
        assert len(test_slots.verified_release_state()["holders"]) == 1
        release_waiter.finish()
        assert test_slots.verified_release_state() == {"queue": [], "holders": []}
        assert test_slots._scan(pool / "queue", reap=False) == []
    finally:
        busy.release()
        if release_waiter is not None:
            release_waiter.finish()


def test_forged_non_ascii_held_attestation_and_unmanaged_host_fail_closed(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: non-ASCII nonce in forged .held attestation raises TypeError in hmac.compare_digest or unmanaged/masked host binding allows host release verification."""
    _use_host_cgroup_if_worker(monkeypatch)
    monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    monkeypatch.setattr(test_slots, "_in_private_pid_namespace", lambda: False)
    binding = _managed_host_binding(tmp_path, monkeypatch)

    with test_slots.acquire(1, kind="launcher", priority="release") as hold:
        assert hold.priority == test_slots.PRIORITY_RELEASE
        assert test_slots.status()["holders"][0]["priority"] == test_slots.PRIORITY_RELEASE
        assert len(test_slots.verified_release_state()["holders"]) == 1

        # Corrupt the .held attestation with non-ASCII nonce: must downgrade to normal without raising TypeError.
        [held_file] = list((pool / test_slots.RELEASE_QUEUE_DIR).glob(f"*{test_slots.RELEASE_HELD_SUFFIX}"))
        holder_name = held_file.name.removesuffix(test_slots.RELEASE_HELD_SUFFIX)
        held_file.write_text(json.dumps({"ticket": holder_name, "nonce": "привіт-non-ascii"}), encoding="utf-8")
        report = test_slots.status()
        assert report["error"] is None
        assert report["holders"][0]["priority"] == test_slots.PRIORITY_NORMAL
        assert test_slots.verified_release_state()["holders"] == []

    # Unmanaged host (empty 0-byte masked host.v1.json or missing file) fails closed even on direct queue-release tickets.
    binding.chmod(0o644)
    binding.write_bytes(b"")
    binding.chmod(0o444)
    assert not test_slots._managed_host_binding_verified(binding)

    direct_ticket = pool / test_slots.RELEASE_QUEUE_DIR / "00000000000000000001-unmanaged.ticket"
    fd = os.open(direct_ticket, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rec = {
            "kind": "launcher",
            "priority": "release",
            "task_id": "unknown",
            "pid": os.getpid(),
            "ticket_fd": fd,
            "requested": 1,
            "queued_at": time.time(),
        }
        os.write(fd, json.dumps(rec).encode("utf-8"))
        assert test_slots._verify_release_queue_ticket(direct_ticket, rec) == test_slots.PRIORITY_NORMAL
        assert test_slots.verified_release_state() == {"queue": [], "holders": []}
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            direct_ticket.unlink()


def test_private_pid_namespace_detected_even_without_user_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a setuid private PID namespace without restricted user_namespaced() bypasses broker verification."""
    euid = os.geteuid()
    if euid == 0:
        pytest.skip("root euid matches host PID 1")
    fake_stat = os.stat_result((stat.S_IFDIR | 0o555, 1, 1, 2, euid, euid, 0, 0, 0, 0))
    monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    monkeypatch.setattr(os, "lstat", lambda path: fake_stat if str(path) == "/proc/1" else os.stat(path))
    assert test_slots._in_private_pid_namespace() is True


def test_release_queue_reaping_clears_inert_tickets_pending_and_held_via_dir_fd_and_launcher_prepare(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: inert dead tickets, stale pending files, and orphaned .held markers in queue-release leak on managed hosts and exhaust MAX_TICKETS."""
    _use_host_cgroup_if_worker(monkeypatch)
    _managed_host_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    test_slots._open_pool(os.environ)
    rel_dir = pool / test_slots.RELEASE_QUEUE_DIR

    # Plant dead ticket, stale pending file, and orphaned .held marker in queue-release.
    dead_ticket = rel_dir / "00000000000000000001-dead.ticket"
    dead_ticket.write_text("{}", encoding="utf-8")
    dead_ticket.chmod(0o600)
    stale_pending = rel_dir / ".abandoned.pending"
    stale_pending.write_text("{}", encoding="utf-8")
    stale_pending.chmod(0o600)
    old_time = time.time() - (test_slots.PENDING_GRACE_S + 10)
    os.utime(stale_pending, (old_time, old_time))
    orphan_held = rel_dir / f"00000000000000000002-gone.ticket{test_slots.RELEASE_HELD_SUFFIX}"
    orphan_held.write_text("{}", encoding="utf-8")
    orphan_held.chmod(0o600)

    # Host prepare_launcher_pool reaps inert entries when pool.lock is free.
    test_slots.prepare_launcher_pool(os.environ)
    assert not dead_ticket.exists()
    assert not stale_pending.exists()
    assert not orphan_held.exists()

    # Re-plant and verify reaping via release_dir_fd also works while user_namespaced() is True (managed host test_slots run).
    dead_ticket.write_text("{}", encoding="utf-8")
    dead_ticket.chmod(0o600)
    stale_pending.write_text("{}", encoding="utf-8")
    stale_pending.chmod(0o600)
    os.utime(stale_pending, (old_time, old_time))
    orphan_held.write_text("{}", encoding="utf-8")
    orphan_held.chmod(0o600)

    rel_fd = test_slots._open_private_dir_fd(rel_dir)
    assert rel_fd is not None
    try:
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: True)
        test_slots._ordered_queue(pool, reap=True, release_dir_fd=rel_fd)
        test_slots._reap_pending(rel_dir, dir_fd=rel_fd)
        test_slots._reap_release_held(pool, dir_fd=rel_fd)
        assert not dead_ticket.exists()
        assert not stale_pending.exists()
        assert not orphan_held.exists()
    finally:
        os.close(rel_fd)


def test_symlinked_release_queue_fails_closed_in_scan_and_combined_max_tickets_enforced(
    tmp_path: Path, pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: symlinked queue-release bypasses O_NOFOLLOW verification or combined queue + queue-release tickets exceed MAX_TICKETS."""
    monkeypatch.setattr(test_slots, "user_namespaced", lambda: False)
    test_slots._open_pool(os.environ)
    rel_dir = pool / test_slots.RELEASE_QUEUE_DIR
    rel_dir.rmdir()
    decoy = tmp_path / "decoy"
    decoy.mkdir(mode=0o700)
    rel_dir.symlink_to(decoy)

    with pytest.raises(test_slots.SlotError) as err:
        test_slots._scan(pool / "queue", reap=False)
    assert err.value.reason == "pool_unavailable"

    # Restore real queue-release and check combined MAX_TICKETS enforcement across both queues.
    rel_dir.unlink()
    rel_dir.mkdir(mode=0o700)
    monkeypatch.setattr(test_slots, "MAX_TICKETS", 2)
    fds: list[int] = []
    try:
        for idx, directory in enumerate((pool / "queue", pool / "queue", rel_dir)):
            ticket = directory / f"0000000000000000000{idx}-live.ticket"
            fd = os.open(ticket, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, b"{}")
            fds.append(fd)
        with pytest.raises(test_slots.SlotError) as cap_err:
            test_slots._scan(pool / "queue", reap=False)
        assert cap_err.value.reason == "pool_unavailable"
        with pytest.raises(test_slots.SlotError) as ordered_err:
            test_slots._ordered_queue(pool, reap=False)
        assert ordered_err.value.reason == "pool_unavailable"
    finally:
        for fd in fds:
            os.close(fd)


def test_write_boundary_broker_serves_release_verification_and_rejects_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: host broker refuses empty release verification, accepts caller-controlled payload paths, or leaks verification in a private PID namespace."""
    from lu_machinery.dispatcher import write_boundary

    assert "test-slots-release-verify" in write_boundary._BROKER_VERBS
    assert "test-slots-release-verify" in write_boundary._AGY_REVIEW_VERBS
    broker = write_boundary._Broker.__new__(write_boundary._Broker)
    monkeypatch.setattr(
        test_slots,
        "verified_release_state",
        lambda _env=None: {"queue": ["0001-rel.ticket"], "holders": ["0002-hold.ticket"]},
    )
    reply = broker._test_slots_release_verify({})
    assert reply["returncode"] == 0
    assert json.loads(reply["stdout"]) == {"queue": ["0001-rel.ticket"], "holders": ["0002-hold.ticket"]}
    with pytest.raises(write_boundary._BrokerRefusal, match="empty payload"):
        broker._test_slots_release_verify({"pool": "/tmp/spoof"})
    monkeypatch.undo()
    monkeypatch.setattr(test_slots, "_in_private_pid_namespace", lambda: True)
    assert test_slots.verified_release_state() == {"queue": [], "holders": []}


def test_private_pid_normal_waiter_defers_when_broker_unavailable_and_proceeds_on_negative_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a private-PID normal waiter treats unavailable broker verification (None) as a negative verdict and steals free slots ahead of a live release waiter (F2)."""
    fake_pool = tmp_path / "p"
    (fake_pool / "queue").mkdir(parents=True, mode=0o700)
    (fake_pool / "holders").mkdir(parents=True, mode=0o700)
    (fake_pool / test_slots.RELEASE_QUEUE_DIR).mkdir(parents=True, mode=0o700)
    # Earlier normal arrival would beat this later release ticket if downgraded to normal.
    rel_ticket = fake_pool / test_slots.RELEASE_QUEUE_DIR / "99999999999999999999-rel.ticket"
    r_fd = os.open(rel_ticket, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        fcntl.flock(r_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(
            r_fd,
            json.dumps(
                {
                    "kind": "launcher",
                    "priority": "release",
                    "task_id": "release-cut",
                    "pid": os.getpid(),
                    "ticket_fd": r_fd,
                    "requested": 2,
                    "queued_at": time.time(),
                }
            ).encode("utf-8"),
        )
        monkeypatch.setattr(test_slots, "_open_pool", lambda _env: fake_pool)
        monkeypatch.setattr(test_slots, "user_namespaced", lambda: True)
        monkeypatch.setattr(test_slots, "_in_private_pid_namespace", lambda: True)
        monkeypatch.setattr(test_slots, "POLL_S", 0.05)
        monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
        monkeypatch.setenv(test_slots.COUNT_ENV, "2")
        monkeypatch.delenv(test_slots.PRIORITY_ENV, raising=False)

        # Unavailable broker (None): normal waiter MUST defer rather than taking a free slot.
        monkeypatch.setattr(test_slots, "_broker_verified_release_state", lambda _env=None: None)
        with pytest.raises(test_slots.SlotError) as deferred:
            test_slots.acquire(1, kind="pytest", wait_s=0.15)
        assert deferred.value.reason == "wait_timeout"

        # Authoritative negative verdict (frozenset(), frozenset()): forged ticket downgraded, normal waiter acquires.
        monkeypatch.setattr(
            test_slots, "_broker_verified_release_state", lambda _env=None: (frozenset(), frozenset())
        )
        with test_slots.acquire(1, kind="pytest", wait_s=1.0) as hold:
            assert hold.count == 1
            assert hold.priority == test_slots.PRIORITY_NORMAL
    finally:
        os.close(r_fd)



