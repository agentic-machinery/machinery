"""Unattributed-scratch class of the temp sweep (#9737)."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.common import task_scratch
from lu_machinery.hygiene import tmp_sweep as sweep
from lu_machinery.hygiene.retention_engine import reap_attributed_temp
from lu_machinery.orchestration.execution_safe_git import safe_git_env
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


DAY = 86400
OLD = time.time() - 3 * DAY
REAL_PROCESS_SNAPSHOT = sweep.process_snapshot
HOLDER = "import sys, time; sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(60)"
def real_references_complete(*_args, **_kwargs):
    """Real cwd/FD references with enumeration isolated from other users' processes."""
    return REAL_PROCESS_SNAPSHOT()[0], True


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """A temp root whose entries look three days old to the sweep.

    Change time cannot be backdated, so the sweep's clock moves forward
    instead; mtimes are pinned to the real present minus three days.
    """
    root = tmp_path / "system-temp"
    root.mkdir()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    now = time.time() + 3 * DAY
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(sweep, "process_snapshot", lambda *a, **kw: ([], True))
    monkeypatch.setattr(sweep, "registered_worktrees", lambda _: set())
    monkeypatch.setattr(sweep, "protected_roots", lambda: set())

    def tree(name="hand-made-scratch"):
        path = root / name
        (path / "deep").mkdir(parents=True)
        (path / "deep" / "payload").write_bytes(b"x" * 8192)
        for entry in (path / "deep" / "payload", path / "deep", path):
            os.utime(entry, (OLD, OLD))
        return path

    def file(name="scratch.log"):
        path = root / name
        path.write_bytes(b"y" * 4096)
        os.utime(path, (OLD, OLD))
        return path

    def run(**kwargs):
        kwargs.setdefault("scratch", sweep.ScratchPolicy())
        return sweep.sweep(temp_root=root, task_root=tasks, repo_root=tmp_path, **kwargs)

    def row(report, name):
        return next(item for item in report["rows"] if item["name"] == name)

    return SimpleNamespace(root=root, tasks=tasks, now=now, tree=tree, file=file, run=run, row=row)


def test_dry_run_lists_then_apply_removes_quiet_scratch(scratch):
    directory, regular = scratch.tree(), scratch.file()
    report = scratch.run()
    assert {r["name"]: (r["decision"], r["reason"]) for r in report["rows"]} == {
        directory.name: ("would_reap", "unattributed_scratch"),
        regular.name: ("would_reap", "unattributed_scratch"),
    }
    assert directory.exists() and regular.exists() and report["bytes_reclaimed"] == 0
    assert (report["directories"], report["files"]) == (1, 1)
    assert report["bytes_reclaimable"] > 0 and report["scratch_policy"] == {"min_age_hours": 24, "quiet_hours": 24}
    applied = scratch.run(apply=True)
    assert applied["errors"] == 0 and not directory.exists() and not regular.exists()
    assert {r["decision"] for r in applied["rows"]} == {"quarantined"}
    assert applied["bytes_quarantined"] == report["bytes_reclaimable"] and applied["bytes_reclaimed"] == 0


def test_class_is_opt_in(scratch):
    directory, regular = scratch.tree(), scratch.file()
    report = scratch.run(scratch=None, apply=True)
    assert [(r["name"], r["reason"]) for r in report["rows"]] == [(directory.name, "unattributed")]
    assert directory.exists() and regular.exists()


def test_recent_deep_write_preserves_entry(scratch):
    directory = scratch.tree()
    deep = directory / "deep" / "payload"
    os.utime(deep, (scratch.now - 3600, scratch.now - 3600))
    report = scratch.run(apply=True)
    assert scratch.row(report, directory.name)["reason"] == "recent_deep_write" and deep.exists()


def test_top_level_age_threshold_is_configurable(scratch):
    directory = scratch.tree()
    os.utime(directory, (scratch.now - 10 * 3600, scratch.now - 10 * 3600))
    assert scratch.row(scratch.run(apply=True), directory.name)["reason"] == "too_young"
    policy = sweep.ScratchPolicy(min_age_s=6 * 3600, quiet_s=6 * 3600)
    assert scratch.row(scratch.run(scratch=policy), directory.name)["reason"] == "unattributed_scratch"


def test_change_time_keeps_freshly_extracted_archives(scratch, monkeypatch):
    # Old preserved mtimes, but every inode change time is the real present.
    directory = scratch.tree()
    now = time.time() + 60
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now))
    assert scratch.row(scratch.run(apply=True), directory.name)["reason"] == "too_young"
    # Even with the top-level gate satisfied, a recent change deep inside holds the tree.
    policy = sweep.ScratchPolicy(min_age_s=1)
    assert scratch.row(scratch.run(scratch=policy, apply=True), directory.name)["reason"] == "recent_deep_write"
    assert directory.exists()


@pytest.mark.parametrize(
    "name", [".hidden", ".X11-unix", "claude-1000", "tmux-1000", "ssh-abcdef", "systemd-private-x", "codex-run"]
)
def test_excluded_names_preserved(scratch, name):
    path = scratch.tree(name)
    report = scratch.run(apply=True)
    assert scratch.row(report, name)["reason"] in {"excluded_name", "harness_runtime"} and path.exists()


@pytest.mark.parametrize("hold", ["cwd", "fd"])
def test_live_process_cwd_or_open_file_preserved(scratch, monkeypatch, hold):
    directory = scratch.tree()
    monkeypatch.setattr(sweep, "process_snapshot", REAL_PROCESS_SNAPSHOT)
    code = HOLDER
    if hold == "cwd":
        child = subprocess.Popen([sys.executable, "-c", code], cwd=directory / "deep", stdout=subprocess.PIPE)
    else:
        held = open(directory / "deep" / "payload", "rb")  # noqa: SIM115 - inherited by the child below
        child = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, pass_fds=(held.fileno(),), cwd=scratch.root.parent
        )
        held.close()
    try:
        assert child.stdout.readline() == b"ready\n"
        row = scratch.row(scratch.run(apply=True), directory.name)
        assert row["reason"] == "live_process" and child.pid in row["live_pids"]
        assert directory.exists()
    finally:
        child.kill()
        child.wait()


def test_uninspectable_processes_preserve_scratch(scratch, monkeypatch):
    directory, regular = scratch.tree(), scratch.file()
    monkeypatch.setattr(sweep, "process_snapshot", lambda *a, **kw: ([], False))
    report = scratch.run(apply=True)
    assert report["process_probe_complete"] is False
    assert {r["reason"] for r in report["rows"]} == {"liveness_unknown"}
    assert directory.exists() and regular.exists() and report["bytes_reclaimed"] == 0


def test_process_snapshot_permission_denial_is_incomplete(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "21").mkdir(parents=True)
    (proc / "21" / "stat").write_text("21 (fixture) S 0")
    real_readlink = os.readlink

    def denied(path, *args, **kwargs):
        if str(path).startswith(str(proc / "21")):
            raise PermissionError(13, "denied")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(sweep.os, "readlink", denied)
    assert sweep.process_snapshot(proc) == ([], False)


@pytest.mark.parametrize("field", ["runtime_tmp_root", "worktree_path", "cwd", "nested_env", "temp_root"])
def test_unsettled_task_path_reference_preserves(scratch, field):
    directory, regular = scratch.tree(), scratch.file()
    record = {"task_id": "impl-unrelated", "status": "running"}
    if field == "nested_env":
        record["launch"] = {"env": {"TMPDIR": str(directory / "deep")}, "argv": ["tool", str(regular)]}
    elif field == "temp_root":
        record["runtime_tmp_root"] = str(scratch.root)
    else:
        record[field] = str(directory if field != "cwd" else directory / "deep")
        record["log"] = str(regular)
    (scratch.tasks / "impl-unrelated.json").write_text(json.dumps(record))
    report = scratch.run(apply=True)
    assert {r["name"]: r["reason"] for r in report["rows"]} == {
        directory.name: "task_reference",
        regular.name: "task_reference",
    }
    assert directory.exists() and regular.exists()
    # The same references stop holding once the task has settled.
    (scratch.tasks / "impl-unrelated.json").write_text(json.dumps(record | {"status": "done"}))
    assert {r["decision"] for r in scratch.run(apply=True)["rows"]} == {"quarantined"}


def test_superseded_task_run_claims_nothing(scratch):
    directory = scratch.tree()
    superseded = {"task_id": "impl-old", "status": "running", "runtime_tmp_root": str(directory)}
    (scratch.tasks / "impl-old.20260101T000000123456Z.archived.json").write_text(json.dumps(superseded))
    report = scratch.run(apply=True)
    assert report["task_inventory_complete"] is True
    assert scratch.row(report, directory.name)["decision"] == "quarantined"


@pytest.mark.parametrize(
    "state",
    ["missing_root", "unreadable_root", "unsearchable_root", "malformed", "mismatched", "unreadable", "symlink"],
)
def test_unknown_task_inventory_preserves(scratch, tmp_path, state):
    """Defect classes: an unreadable inventory read as complete; a stat permission error read as a missing record."""
    directory, regular = scratch.tree(), scratch.file()
    task_root = scratch.tasks
    record = scratch.tasks / "impl-other.json"
    if state == "missing_root":
        task_root = tmp_path / "absent-tasks"
    elif state == "unreadable_root":
        os.chmod(task_root, 0)
    elif state == "unsearchable_root":
        # Listable without search permission: every name is listed and every stat fails.
        record.write_text(json.dumps({"task_id": "impl-other", "status": "done"}))
        os.chmod(task_root, 0o600)
    elif state == "malformed":
        record.write_text("{truncated")
    elif state == "mismatched":
        record.write_text(json.dumps({"task_id": "someone-else", "status": "done"}))
    elif state == "unreadable":
        record.write_text(json.dumps({"task_id": "impl-other", "status": "done"}))
        os.chmod(record, 0)
    else:
        (tmp_path / "real.json").write_text(json.dumps({"task_id": "impl-other", "status": "done"}))
        record.symlink_to(tmp_path / "real.json")
    try:
        if state.startswith("unreadable") and os.access(task_root if state == "unreadable_root" else record, os.R_OK):
            pytest.skip("this user reads files regardless of mode bits (privileged runner)")
        if state == "unsearchable_root" and os.access(task_root, os.X_OK):
            pytest.skip("this user searches directories regardless of mode bits (privileged runner)")
        report = sweep.sweep(
            temp_root=scratch.root,
            task_root=task_root,
            repo_root=tmp_path,
            scratch=sweep.ScratchPolicy(),
            apply=True,
        )
    finally:
        os.chmod(scratch.tasks, 0o700)
        if record.exists() and not record.is_symlink():
            os.chmod(record, 0o600)
    assert report["task_inventory_complete"] is False
    assert {r["reason"] for r in report["rows"]} == {"task_inventory_unknown"}
    assert directory.exists() and regular.exists() and report["bytes_reclaimed"] == 0


def _quarantines(root):
    return sorted(root.glob(sweep.QUARANTINE_PREFIX + "*"))


def _target(scratch, kind):
    """A quiet candidate and the file inside it that writers and holders use."""
    if kind == "file":
        regular = scratch.file()
        return regular, regular
    directory = scratch.tree()
    return directory, directory / "deep" / "payload"


def _assert_restored(scratch, report, entry, reason):
    row = scratch.row(report, entry.name)
    assert (row["decision"], row["reason"]) == ("preserve", reason)
    assert entry.exists() and not _quarantines(scratch.root) and report["errors"] == 0


@pytest.mark.parametrize("kind", ["directory", "file"])
@pytest.mark.parametrize(
    "point", ["after_snapshot", "before_rename", "after_rename", "during_task_check", "during_process_scan"]
)
def test_write_between_snapshot_and_removal_is_preserved_and_restored(scratch, monkeypatch, kind, point):
    """A real write at every point from the pre-rename snapshot to removal keeps the entry.

    Before the rename the writer uses the entry's path. Afterwards the old
    path is gone, so the writer is this process: it opens the payload just
    before the rename and writes and closes it before the post-rename scan,
    which therefore cannot see it; only the post-rename write check can.
    """
    entry, payload = _target(scratch, kind)
    monkeypatch.setattr(sweep, "process_snapshot", real_references_complete)
    held, wrote, renames = [], [], []
    scans, task_reads = [0], [0]
    real_rename, real_load = sweep.rename_noreplace, sweep.load_tasks

    def write_and_close():
        handle = held.pop() if held else open(payload, "r+b")  # noqa: SIM115 - closed below
        with handle:
            handle.write(b"fresh write")
        wrote.append(point)

    def scan(*args, **kwargs):
        scans[0] += 1
        if (point, scans[0]) in {("after_snapshot", 2), ("during_process_scan", 3)}:
            write_and_close()
        return real_references_complete()

    def rename(src_fd, src, dst_fd, dst):
        forward = not renames
        renames.append(src)
        if forward and point == "before_rename":
            write_and_close()
        elif forward and point != "after_snapshot":
            held.append(open(payload, "r+b"))  # noqa: SIM115 - the writer opens just before the rename
        real_rename(src_fd, src, dst_fd, dst)
        if forward and point == "after_rename":
            write_and_close()

    def load(root):
        task_reads[0] += 1
        if point == "during_task_check" and task_reads[0] == 3:
            write_and_close()
        return real_load(root)

    monkeypatch.setattr(sweep, "process_snapshot", scan)
    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    monkeypatch.setattr(sweep, "load_tasks", load)
    report = scratch.run(apply=True)
    assert wrote == [point] and not held
    expected = "proof_changed" if point == "after_snapshot" else "quarantine_write"
    _assert_restored(scratch, report, entry, expected)
    assert payload.read_bytes().startswith(b"fresh write")


def test_metadata_only_change_is_seen_through_change_time(scratch, monkeypatch):
    """Same size, mtime put back: only the inode change time records the write."""
    entry, payload = _target(scratch, "directory")
    real_rename = sweep.rename_noreplace
    renames = []

    def rename(src_fd, src, dst_fd, dst):
        if not renames:
            payload.write_bytes(b"z" * 8192)
            os.utime(payload, (OLD, OLD))
        renames.append(src)
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    _assert_restored(scratch, scratch.run(apply=True), entry, "quarantine_write")
    assert payload.read_bytes() == b"z" * 8192


@pytest.mark.parametrize("point", ["before_rename", "during_process_scan"])
def test_hidden_top_level_file_rewrite_is_preserved(scratch, monkeypatch, point):
    """The round-3 reproduction: a same-size rewrite of a top-level file whose ctime is the only trace.

    The writer opens the file before the rename, rewrites it in place with the
    same size, puts the mtime back and closes the descriptor, either just
    before the rename or during the final process scan (which therefore does
    not see it as a holder). The rename then sets the ctime again, so only the
    file's bytes can show the write.
    """
    entry = scratch.file()
    mtime_ns = entry.stat().st_mtime_ns
    monkeypatch.setattr(sweep, "process_snapshot", real_references_complete)
    held, wrote, renames, scans = [], [], [], [0]
    real_rename = sweep.rename_noreplace

    def rewrite():
        with held.pop() as handle:
            handle.write(b"z" * 4096)
            handle.flush()
            os.utime(handle.fileno(), ns=(mtime_ns, mtime_ns))
        wrote.append(point)

    def scan(*args, **kwargs):
        scans[0] += 1
        if point == "during_process_scan" and scans[0] == 3:
            rewrite()
        return real_references_complete()

    def rename(src_fd, src, dst_fd, dst):
        if not renames:
            held.append(open(entry, "r+b"))  # noqa: SIM115 - closed by rewrite()
            if point == "before_rename":
                rewrite()
        renames.append(src)
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(sweep, "process_snapshot", scan)
    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    report = scratch.run(apply=True)
    assert wrote == [point] and not held
    _assert_restored(scratch, report, entry, "quarantine_write")
    assert entry.read_bytes() == b"z" * 4096 and entry.stat().st_mtime_ns == mtime_ns


def test_unreadable_top_level_contents_preserve(scratch, monkeypatch):
    """Top-level change evidence that cannot be read is unknown, never clear."""
    entry = scratch.file()

    def unreadable(path, info):
        raise PermissionError(errno.EACCES, "denied", str(path))

    monkeypatch.setattr(sweep, "top_level_contents", unreadable)
    report = scratch.run(apply=True)
    assert scratch.row(report, entry.name)["reason"] == "proof_changed" and entry.exists()
    assert not _quarantines(scratch.root)


def test_write_during_final_process_scan_is_never_lost(scratch, monkeypatch):
    """The round-2 reproduction: a path write during the last process scan before removal.

    With the rename boundary the old path no longer exists at that scan, so
    the write either fails with ENOENT (nothing was written and removal is
    correct) or lands and the entry survives. Removing a landed write fails.
    The writer is this test process, which the scan therefore leaves out, as
    the reviewer's out-of-process writer would be absent from it.
    """
    entry, payload = _target(scratch, "directory")
    outcomes = []
    scans = [0]

    def scan(*args, **kwargs):
        scans[0] += 1
        if scans[0] == 3:
            try:
                payload.write_bytes(b"fresh write")
                outcomes.append("written")
            except FileNotFoundError:
                outcomes.append("enoent")
        return [(pid, ref) for pid, ref in real_references_complete()[0] if pid != os.getpid()], True

    monkeypatch.setattr(sweep, "process_snapshot", scan)
    report = scratch.run(apply=True)
    assert outcomes, "the final scan never ran"
    if outcomes == ["written"]:
        assert payload.read_bytes() == b"fresh write"
    else:
        assert scratch.row(report, entry.name)["decision"] == "quarantined" and not entry.exists()


def test_real_process_scan_reaps_unheld_entries(scratch, monkeypatch):
    """Under the real scan, the sweep's own descriptors never count as a holder of the entry."""
    directory, regular = scratch.tree(), scratch.file()
    monkeypatch.setattr(sweep, "process_snapshot", real_references_complete)
    report = scratch.run(apply=True)
    assert {r["name"]: r["decision"] for r in report["rows"]} == {
        directory.name: "quarantined",
        regular.name: "quarantined",
    }
    assert not directory.exists() and not regular.exists() and report["errors"] == 0


def test_old_path_is_gone_once_quarantined(scratch, monkeypatch):
    entry, payload = _target(scratch, "directory")
    real_problem = sweep.quarantined_problem
    seen = []

    def problem(quarantined, *args):
        with pytest.raises(FileNotFoundError):
            payload.open("rb")
        seen.append(quarantined.parent.name)
        return real_problem(quarantined, *args)

    monkeypatch.setattr(sweep, "quarantined_problem", problem)
    report = scratch.run(apply=True)
    assert seen and seen[0].startswith(sweep.QUARANTINE_PREFIX)
    assert scratch.row(report, entry.name)["decision"] == "quarantined"
    assert (_quarantines(scratch.root)[0] / entry.name / "deep" / "payload").exists()


HOLDER_BY_MODE = (
    "import mmap, os, sys, time\n"
    "mode, target = sys.argv[1], sys.argv[2]\n"
    "if mode == 'cwd':\n"
    "    os.chdir(target)\n"
    "elif mode == 'fd':\n"
    "    held = open(target, 'rb')\n"
    "else:\n"
    "    with open(target, 'rb') as handle:\n"
    "        mapped = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)\n"
    "sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(60)\n"
)


@pytest.mark.parametrize(
    ("kind", "mode"),
    [("directory", "cwd"), ("directory", "fd"), ("directory", "mmap"), ("file", "fd"), ("file", "mmap")],
)
def test_holder_opening_just_before_rename_is_found_after_it(scratch, monkeypatch, tmp_path, kind, mode):
    entry, payload = _target(scratch, kind)
    monkeypatch.setattr(sweep, "process_snapshot", real_references_complete)
    real_rename = sweep.rename_noreplace
    children = []

    def rename(src_fd, src, dst_fd, dst):
        if not children:
            target = payload.parent if mode == "cwd" else payload
            child = subprocess.Popen(
                [sys.executable, "-c", HOLDER_BY_MODE, mode, str(target)], stdout=subprocess.PIPE, cwd=tmp_path
            )
            children.append(child)
            assert child.stdout.readline() == b"ready\n"
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    try:
        report = scratch.run(apply=True)
        assert children, "the holder never started"
        _assert_restored(scratch, report, entry, "quarantine_live_process")
        assert children[0].poll() is None
    finally:
        for child in children:
            child.kill()
            child.wait()


@pytest.mark.parametrize(("limit", "value", "batches"), [("BATCH_ENTRIES", 2, 3), ("BATCH_BYTES", 1, 5), (None, None, 1)])
def test_a_batch_shares_its_process_scans_and_worktree_list(scratch, monkeypatch, limit, value, batches):
    """Defect class: a scan of every process and a Git worktree list for each due file, minutes after a busy day."""
    entries = [scratch.file(f"scratch-{number}") for number in range(5)]
    if limit:
        monkeypatch.setattr(sweep, limit, value)
    calls = {"scan": 0, "worktrees": 0}

    def scan(*_args, **_kwargs):
        calls["scan"] += 1
        return [], True

    def worktrees(_root):
        calls["worktrees"] += 1
        return set()

    monkeypatch.setattr(sweep, "process_snapshot", scan)
    monkeypatch.setattr(sweep, "registered_worktrees", worktrees)
    assert scratch.run(apply=True)["quarantined_entries"] == len(entries)
    # One of each for the inventory. A batch scans before its first rename and again after its last.
    assert calls == {"scan": 1 + 2 * batches, "worktrees": 1 + batches}


@pytest.mark.parametrize("late", ["holder", "write", "claim", "unknown"])
def test_a_change_during_the_batch_keeps_the_entry_it_touches(scratch, monkeypatch, late):
    """Defect class: evidence shared by a batch hides what happened to one entry after it was collected.

    Each change comes with the rename of the first entry, after the scan and
    the fingerprints of the whole batch, and touches the last one. An
    incomplete scan after the renames answers for no entry, so all go back.
    """
    first, middle, last = (scratch.file(f"scratch-{number}") for number in range(3))
    held, renames, scans = [], [], [0]
    real_rename = sweep.rename_noreplace

    def scan(*_args, **_kwargs):
        scans[0] += 1
        return [*real_references_complete()[0]], not (late == "unknown" and scans[0] == 3)

    def rename(src_fd, src, dst_fd, dst):
        renames.append(src)
        if len(renames) == 1 and late == "holder":
            held.append(open(last, "rb"))  # noqa: SIM115 - held across the sweep
        elif len(renames) == 1 and late == "write":
            last.write_bytes(b"fresh write")
            os.utime(last, (OLD, OLD))
        elif len(renames) == 1 and late == "claim":
            record = {"task_id": "running", "status": "running", "cwd": str(last)}
            (scratch.tasks / "running.json").write_text(json.dumps(record))
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(sweep, "process_snapshot", scan)
    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    try:
        report = scratch.run(apply=True)
    finally:
        for handle in held:
            handle.close()
    kept = [first, middle, last] if late == "unknown" else [last]
    assert [path for path in (first, middle, last) if path.exists()] == kept and report["errors"] == 0
    reason = {"holder": "quarantine_live_process", "unknown": "quarantine_liveness_unknown"}.get(late, "proof_changed")
    assert {scratch.row(report, path.name)["reason"] for path in kept} == {reason}


def test_uninspectable_process_after_rename_restores(scratch, monkeypatch):
    entry, _ = _target(scratch, "directory")
    probes = iter([([], True), ([], True), ([], False)])
    monkeypatch.setattr(sweep, "process_snapshot", lambda *a, **kw: next(probes))
    _assert_restored(scratch, scratch.run(apply=True), entry, "quarantine_liveness_unknown")


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EBUSY, errno.EACCES, errno.ENOSYS])
def test_rename_failure_preserves_with_typed_reason(scratch, monkeypatch, code):
    entry, payload = _target(scratch, "directory")

    def failing(*_args):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(sweep, "rename_noreplace", failing)
    row = scratch.row(scratch.run(apply=True), entry.name)
    assert (row["decision"], row["reason"], row["error"]) == ("preserve", "quarantine_failed", errno.errorcode[code])
    assert payload.exists() and not _quarantines(scratch.root)


def test_restore_blocked_keeps_entry_quarantined_and_reports(scratch, monkeypatch):
    entry, _ = _target(scratch, "directory")
    real_rename = sweep.rename_noreplace
    renames = []

    def rename(src_fd, src, dst_fd, dst):
        real_rename(src_fd, src, dst_fd, dst)
        if not renames:
            # A held descriptor wrote the tree, and a newcomer took the old name.
            quarantined = _quarantines(scratch.root)[0] / entry.name
            (quarantined / "deep" / "payload").write_bytes(b"fresh write")
            entry.mkdir()
            (entry / "newcomer").write_text("unrelated")
        renames.append(src)

    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    report = scratch.run(apply=True)
    blocked = next(r for r in report["rows"] if r["reason"] == "restore_blocked")
    assert (blocked["found"], blocked["error"]) == ("quarantine_write", "EEXIST") and report["errors"] == 1
    [quarantine] = _quarantines(scratch.root)
    assert (quarantine / entry.name / "deep" / "payload").read_bytes() == b"fresh write"
    assert (entry / "newcomer").read_text() == "unrelated"
    # A later run still cannot restore while the name is taken, and deletes nothing.
    # Real time: the newcomer is minutes old, not three days.
    monkeypatch.setattr(sweep, "rename_noreplace", real_rename)
    monkeypatch.setattr(sweep, "time", time)
    again = scratch.run(apply=True)
    assert [r["reason"] for r in again["rows"] if r.get("quarantine") == quarantine.name] == ["restore_blocked"]
    assert (quarantine / entry.name / "deep" / "payload").exists() and (entry / "newcomer").exists()


def _leftover(scratch, name="hand-made-scratch"):
    quarantine = scratch.root / f"{sweep.QUARANTINE_PREFIX}crashed"
    quarantine.mkdir(mode=0o700)
    original = scratch.tree(name)
    original.rename(quarantine / name)
    return quarantine, quarantine / name


def test_crash_leftover_is_reported_in_dry_run_and_untouched(scratch):
    quarantine, entry = _leftover(scratch)
    row = scratch.row(scratch.run(), entry.name)
    assert (row["decision"], row["reason"], row["quarantine"]) == ("preserve", "quarantine_leftover", quarantine.name)
    assert (entry / "deep" / "payload").exists()


def test_crash_leftover_is_restored_then_held_by_a_live_process(scratch, monkeypatch, tmp_path):
    """A leftover is never deleted from quarantine; restored, it meets every check again."""
    quarantine, entry = _leftover(scratch)
    monkeypatch.setattr(sweep, "process_snapshot", real_references_complete)
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER_BY_MODE, "cwd", str(entry / "deep")], stdout=subprocess.PIPE, cwd=tmp_path
    )
    try:
        assert child.stdout.readline() == b"ready\n"
        report = scratch.run(apply=True)
        assert report["quarantine_restored"] == 1 and not quarantine.exists()
        assert scratch.row(report, entry.name)["reason"] == "live_process"
        assert (scratch.root / entry.name / "deep" / "payload").exists() and child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_crash_leftover_without_holder_goes_through_the_whole_boundary(scratch, monkeypatch):
    _quarantine, entry = _leftover(scratch)
    real_rename = sweep.rename_noreplace
    renames = []

    def rename(src_fd, src, dst_fd, dst):
        renames.append(src)
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    report = scratch.run(apply=True)
    # Restored first, then quarantined afresh and re-verified before removal.
    assert renames == [entry.name, entry.name] and report["quarantine_restored"] == 1
    assert scratch.row(report, entry.name)["decision"] == "quarantined"
    # The crashed run's quarantine is gone; this run's holds the entry.
    assert [q.name for q in _quarantines(scratch.root)] != [f"{sweep.QUARANTINE_PREFIX}crashed"]
    assert [(q / entry.name).is_dir() for q in _quarantines(scratch.root)] == [True]


def test_quarantine_of_a_live_run_is_left_alone(scratch):
    quarantine, entry = _leftover(scratch)
    fd = os.open(quarantine, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = scratch.run(apply=True)
    finally:
        os.close(fd)
    assert report["quarantine_restored"] == 0 and (entry / "deep" / "payload").exists()
    assert all(r.get("quarantine") != quarantine.name for r in report["rows"])


def test_symlink_entries_are_not_followed_or_removed(scratch, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    os.utime(outside / "keep", (OLD, OLD))
    link = scratch.root / "escape"
    link.symlink_to(outside, target_is_directory=True)
    os.utime(link, (OLD, OLD), follow_symlinks=False)
    report = scratch.run(apply=True)
    assert scratch.row(report, "escape")["reason"] == "symlink_or_not_directory"
    assert link.is_symlink() and (outside / "keep").exists()


def test_inner_symlink_is_not_followed(scratch, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    directory = scratch.tree()
    (directory / "deep" / "link").symlink_to(outside, target_is_directory=True)
    os.utime(directory / "deep" / "link", (OLD, OLD), follow_symlinks=False)
    os.utime(directory / "deep", (OLD, OLD))
    assert scratch.row(scratch.run(apply=True), directory.name)["decision"] == "quarantined"
    assert (outside / "keep").exists()


@pytest.mark.parametrize("where", ["top_directory", "nested_directory", "top_file"])
def test_mount_points_are_never_crossed(scratch, monkeypatch, where):
    directory, regular = scratch.tree(), scratch.file()
    mount = {"top_directory": directory, "nested_directory": directory / "deep", "top_file": regular}[where]
    monkeypatch.setattr(sweep, "mount_points", lambda: frozenset({str(mount)}))
    target = regular if where == "top_file" else directory
    report = scratch.run(apply=True)
    assert scratch.row(report, target.name)["reason"] == "mount_point" and mount.exists()


def test_common_reaper_refuses_file_mount_point_and_hard_links(scratch, monkeypatch):
    regular = scratch.file()
    info = regular.stat()
    kwargs = {"temp_root": scratch.root, "repo_root": scratch.root.parent}
    monkeypatch.setattr(task_scratch, "mount_points", lambda: frozenset({str(regular)}))
    with pytest.raises(task_scratch.ContainmentError, match="mount point"):
        reap_attributed_temp(regular, expected_dev=info.st_dev, expected_ino=info.st_ino, **kwargs)
    monkeypatch.setattr(task_scratch, "mount_points", lambda: frozenset())
    os.link(regular, scratch.root.parent / "second-name")
    with pytest.raises(task_scratch.ContainmentError, match="hard links"):
        reap_attributed_temp(regular, expected_dev=info.st_dev, expected_ino=info.st_ino, **kwargs)
    os.unlink(scratch.root.parent / "second-name")
    with pytest.raises(task_scratch.ContainmentError, match="device/inode"):
        reap_attributed_temp(regular, expected_dev=info.st_dev, expected_ino=info.st_ino + 1, **kwargs)
    assert regular.exists()
    reap_attributed_temp(regular, expected_dev=info.st_dev, expected_ino=info.st_ino, **kwargs)
    assert not regular.exists()


def test_non_agent_owner_preserved(scratch, monkeypatch):
    directory, regular = scratch.tree(), scratch.file()
    real_uid = os.geteuid()
    monkeypatch.setattr(sweep.os, "geteuid", lambda: real_uid + 1)
    report = scratch.run(apply=True)
    assert {r["reason"] for r in report["rows"]} == {"foreign_owner"}
    assert directory.exists() and regular.exists()


def test_attributed_entries_keep_task_rules(scratch):
    directory = scratch.tree("impl-9737-probe")
    (scratch.tasks / "impl-9737.json").write_text(json.dumps({"task_id": "impl-9737", "status": "needs_finalize"}))
    report = scratch.run(apply=True)
    assert scratch.row(report, directory.name)["reason"] == "task_not_settled" and directory.exists()


def test_apply_rechecks_new_task_attribution(scratch, monkeypatch):
    # Third read: the post-rename check on the quarantined entry.
    directory = scratch.tree("impl-9737-probe")
    calls = 0
    original = sweep.load_tasks

    def appearing(root):
        nonlocal calls
        calls += 1
        if calls == 3:  # after the fresh reclassification and the rename
            (root / "impl-9737.json").write_text(json.dumps({"task_id": "impl-9737", "status": "running"}))
        return original(root)

    monkeypatch.setattr(sweep, "load_tasks", appearing)
    row = scratch.row(scratch.run(apply=True), directory.name)
    assert row["reason"] == "quarantine_task_reference" and directory.exists()


def test_scratch_class_refuses_roots_outside_system_temp(scratch, monkeypatch, tmp_path):
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(sweep, "SYSTEM_TEMP_AREAS", (tmp_path / "elsewhere",))
    monkeypatch.setattr(sweep, "protected_roots", lambda: {managed})
    with pytest.raises(ValueError, match="system temp"):
        sweep.sweep(temp_root=managed, task_root=scratch.tasks, repo_root=tmp_path, scratch=sweep.ScratchPolicy())


def test_cli_summary_has_counts_without_names(scratch, capsys):
    scratch.tree()
    argv = ["--temp-root", str(scratch.root), "--task-root", str(scratch.tasks), "--unattributed-scratch"]
    assert sweep.main([*argv, "--summary"]) == 0
    out = capsys.readouterr().out
    summary = json.loads(out)
    assert "rows" not in summary and "hand-made-scratch" not in out
    assert summary["by_reason"] == {"unattributed_scratch": 1} and summary["bytes_reclaimed"] == 0
    with pytest.raises(SystemExit) as exc:
        sweep.main([*argv, "--scratch-quiet-hours", "0"])
    assert exc.value.code == 2


def _git(cwd, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.invalid",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            *args,
        ],
        cwd=cwd,
        env=safe_git_env() | {"GIT_ALLOW_PROTOCOL": "file"},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
def _mkrepo(path, fname, text, commit=True):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    (path / fname).write_text(text)
    for args in ((("add", fname), ("commit", "-m", "init")) if commit else ()):
        _git(path, *args)
def _age(*roots):
    for node in (n for r in roots for n in [*sorted(r.rglob("*"), reverse=True), r]):
        os.utime(node, (OLD, OLD), follow_symlinks=False)


@pytest.fixture
def bare_partial(scratch, tmp_path, monkeypatch):
    source, witness = tmp_path / "source", tmp_path / "witness"
    _mkrepo(source, "base", "published\n")
    _git(source, "config", "uploadpack.allowFilter", "true")
    _git(tmp_path, "clone", source.as_uri(), str(witness))
    folder = scratch.root / "ended-worker"
    repo = folder / "partial.git"
    _git(tmp_path, "clone", "--bare", "--filter=blob:none", source.as_uri(), str(repo))
    assert not _git(repo, "for-each-ref", "refs/remotes")
    assert "?" + _git(source, "rev-parse", "HEAD:base") in _git(repo, "rev-list", "--objects", "--missing=print", "--all")
    source.rename(tmp_path / "offline")
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [witness])
    return SimpleNamespace(repo=repo, folder=folder, witness=witness, recovery=tmp_path / "saved")


def _local_tip(repo):
    work = repo.parent / "payload"
    work.write_text("private work")
    blob = _git(repo, "hash-object", "-w", str(work))
    _git(repo, "read-tree", "HEAD")
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},local")
    tree = _git(repo, "write-tree", "--missing-ok")
    tip = _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "unpublished")
    _git(repo, "update-ref", "refs/heads/topic", tip)
    return tip, blob


def test_bare_partial_published_history_never_attempts_a_missing_blob_bundle(scratch, bare_partial, monkeypatch):
    f = bare_partial
    attempts = []
    run = sweep._git_run

    def observe(repo, *args, **kwargs):
        if args[:2] == ("bundle", "create"):
            attempts.append(repo)
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git_run", observe)
    _age(f.folder)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    assert (report["errors"], report["quarantined_entries"], len(attempts)) == (0, 1, 0)
    assert not list(f.recovery.rglob("manifest.json"))


def test_bare_partial_local_branch_and_stash_recover_before_quarantine(scratch, bare_partial, monkeypatch):
    f = bare_partial
    tip, _ = _local_tip(f.repo)
    earlier = _git(f.repo, "commit-tree", "topic^{tree}", "-p", "HEAD", "-m", "earlier")
    _git(f.repo, "update-ref", "--create-reflog", "refs/stash", earlier)
    _git(f.repo, "update-ref", "refs/stash", tip)
    ordinary = f.folder / "full.git"
    _git(f.folder, "clone", "--bare", f.witness.as_uri(), str(ordinary))
    base = _git(ordinary, "rev-parse", "HEAD")
    _age(f.folder)
    rename = sweep.rename_noreplace

    def restore_first(src_fd, name, dst_fd, dst):
        if name == f.folder.name:
            (manifest,) = f.recovery.rglob("manifest.json")
            (bundle,) = manifest.parent.glob("*-partial.git.bundle")
            (stashes,) = manifest.parent.glob("*.stashes.bundle")
            (full,) = manifest.parent.glob("*-full.git.bundle")
            assert _git(f.witness, "bundle", "list-heads", str(full), "HEAD") == f"{base} HEAD"
            _git(f.witness, "bundle", "verify", str(bundle))
            _git(f.witness, "fetch", str(bundle), "refs/heads/topic:refs/heads/saved", "refs/stash:refs/stash")
            _git(f.witness, "fetch", str(stashes), "refs/stashes/*:refs/stashes/*")
            assert _git(f.witness, "rev-parse", "refs/stashes/0") == earlier
            for ref in ("saved", "refs/stash", "refs/stashes/1"):
                assert _git(f.witness, "rev-parse", ref) == tip
                assert _git(f.witness, "show", f"{ref}:local") == "private work"
        return rename(src_fd, name, dst_fd, dst)

    monkeypatch.setattr(sweep, "rename_noreplace", restore_first)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    assert (report["errors"], report["quarantined_entries"]) == (0, 1)
    assert _git(f.witness, "rev-parse", "saved") == tip


@pytest.mark.parametrize(("fault", "stage"), [
    ("unproven", "publication"), ("missing", "objects"), ("broken", "refs"),
    ("truncated", "bundle_verify"), ("reflog", "uncovered_history"), ("dangling", "uncovered_history"),
    ("create", "bundle_create"), ("verify", "bundle_verify"), ("moved", "refs_changed"),
])
def test_bare_partial_failed_proof_holds_whole_folder_and_reports_only_its_identity(
    scratch, bare_partial, monkeypatch, fault, stage,
):
    f = bare_partial
    other = scratch.tree("eligible-peer")
    sibling = f.folder / "keep"
    sibling.write_text("untouched")
    tip, blob = _local_tip(f.repo)
    if fault == "unproven":
        _git(f.repo, "update-ref", "refs/remotes/origin/topic", tip)
        monkeypatch.setattr(sweep, "local_git_clones", lambda: [f.repo])
    elif fault in ("reflog", "dangling"):
        earlier = _git(f.repo, "commit-tree", "topic^{tree}", "-p", "HEAD", "-m", "earlier")
        if fault == "reflog":
            _git(f.repo, "update-ref", "--create-reflog", "refs/heads/side", earlier)
            _git(f.repo, "update-ref", "refs/heads/side", tip)
    elif fault == "missing":
        (f.repo / "objects" / blob[:2] / blob[2:]).unlink()
    elif fault == "broken":
        (f.repo / "refs/heads/broken").write_text("invalid\n")
    _age(f.folder, other)
    run = sweep._git_run

    def inject(repo, *args, **kwargs):
        if args[:2] == ("bundle", fault):
            return subprocess.CompletedProcess(args, 1, "", "private Git diagnostic")
        result = run(repo, *args, **kwargs)
        if fault == "truncated" and args[:2] == ("bundle", "create") and not result.returncode:
            bundle = Path(args[2])
            bundle.write_bytes(bundle.read_bytes()[:-1])
        if fault == "moved" and args[:2] == ("bundle", "verify"):
            _git(f.repo, "update-ref", "refs/heads/late", tip)
        return result

    monkeypatch.setattr(sweep, "_git_run", inject)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    summary = sweep.summarize(report)
    assert (report["errors"], report["quarantined_entries"], other.exists()) == (1, 1, False)
    assert sibling.read_text() == "untouched" and _git(f.repo, "rev-parse", "topic") == tip
    assert summary["by_reason"]["git_save_failed"] == 1
    assert not any(word in json.dumps(summary) for word in (f.folder.name, "partial.git", "private Git diagnostic", tip))
    info = f.folder.stat()
    assert summary["git_save_failures"] == [{"device": info.st_dev, "inode": info.st_ino, "stage": stage}]
    if fault in ("reflog", "dangling"):
        assert _git(f.repo, "cat-file", "-t", earlier) == "commit"
    if fault == "moved":
        assert _git(f.repo, "rev-parse", "late") == tip


@pytest.mark.parametrize("damage", ["config", "HEAD", "objects", "refs"])
def test_damaged_bare_metadata_cannot_hide_local_work_from_discovery(scratch, bare_partial, damage):
    f = bare_partial
    _local_tip(f.repo)
    if damage == "config":
        (f.repo / "config").write_text("[corrupt\n")
    else:
        (f.repo / damage).rename(f.repo / "displaced")
    _age(f.folder)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    assert scratch.row(report, f.folder.name)["decision"] == "preserve"
    refs = "displaced" if damage == "refs" else "refs"
    assert (f.repo / refs / "heads/topic").is_file()


@pytest.fixture
def pruned_bare_partial(scratch, tmp_path, monkeypatch):
    source, witness = tmp_path / "source", tmp_path / "witness"
    _mkrepo(source, "base", "published\n")
    _git(source, "config", "uploadpack.allowFilter", "true")
    default_branch = _git(source, "symbolic-ref", "--short", "HEAD")
    _git(source, "checkout", "-b", "deleted-upstream")
    (source / "ephemeral").write_text("remote branch work\n")
    _git(source, "add", "ephemeral")
    _git(source, "commit", "-m", "remote branch")
    deleted_blob = _git(source, "rev-parse", "HEAD:ephemeral")
    _git(source, "checkout", default_branch)
    _git(tmp_path, "clone", source.as_uri(), str(witness))
    folder = scratch.root / "ended-partial"
    repo = folder / "partial.git"
    _git(tmp_path, "clone", "--bare", "--filter=blob:none", source.as_uri(), str(repo))
    assert f"?{deleted_blob}" in _git(repo, "rev-list", "--objects", "--missing=print", "--all")
    _git(source, "branch", "-D", "deleted-upstream")
    _git(witness, "fetch", "--prune", "origin")
    _git(witness, "-c", "repack.writeBitmaps=false", "gc", "--prune=now")
    assert "deleted-upstream" not in _git(witness, "for-each-ref")
    source.rename(tmp_path / "offline")
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [witness])
    return SimpleNamespace(repo=repo, folder=folder, witness=witness, recovery=tmp_path / "saved")


@pytest.mark.parametrize(("flt", "payload_bytes", "expected"), [
    ("blob:none", 16, "held"),
    ("blob:limit=1m", 16, "saved"),
    ("blob:limit=1m", 1_100_000, "held"),
])
def test_local_path_partial_clone_unpushed_commit_never_dropped(scratch, tmp_path, monkeypatch, flt, payload_bytes, expected):
    """Review P1 (#3170): a local-path partial clone with an unpushed commit must be held or saved, never dropped."""
    source, witness, recovery = tmp_path / "source", tmp_path / "witness", tmp_path / "saved"
    _mkrepo(source, "base", "published\n")
    _git(source, "config", "uploadpack.allowFilter", "true")
    _git(tmp_path, "clone", source.as_uri(), str(witness))
    (source / "secret.bin").write_bytes(b"u" * payload_bytes)
    _git(source, "add", "secret.bin")
    _git(source, "commit", "-m", "unpushed local commit")
    unpushed_tip = _git(source, "rev-parse", "HEAD")
    folder = scratch.root / "ended-local-partial"
    repo = folder / "partial.git"
    _git(tmp_path, "clone", "--bare", f"--filter={flt}", source.as_uri(), str(repo))
    source.rename(tmp_path / "offline")
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [witness])
    _age(folder)
    report = scratch.run(apply=True, recovery_dir=recovery)
    if expected == "held":
        row = scratch.row(report, folder.name)
        assert (report["errors"], report["quarantined_entries"], folder.exists()) == (0, 0, True)
        assert (row["decision"], row["reason"]) == ("preserve", "partial_clone_incomplete")
        assert _git(repo, "rev-parse", "HEAD") == unpushed_tip
        assert not list(recovery.rglob("manifest.json"))
    else:
        assert (report["errors"], report["quarantined_entries"], folder.exists()) == (0, 1, False)
        (manifest,) = recovery.rglob("manifest.json")
        (bundle,) = manifest.parent.glob("*-partial.git.bundle")
        _git(witness, "bundle", "verify", str(bundle))
        _git(witness, "fetch", str(bundle), "HEAD:refs/heads/recovered-local")
        assert _git(witness, "rev-parse", "refs/heads/recovered-local") == unpushed_tip
        assert _git(witness, "show", "refs/heads/recovered-local:secret.bin") == "u" * payload_bytes


@pytest.mark.parametrize(("config_mode", "flt"), [
    ("promisor_remote", "blob:none"),
    ("extensions_partialclone", "blob:none"),
    ("promisor_remote", "tree:0"),
])
def test_bare_partial_pruned_remote_branch_preserves_without_error(scratch, pruned_bare_partial, tmp_path, config_mode, flt):
    """Defect class (#3170): a pruned remote branch in a partial clone preserves without failing the hourly run."""
    f = pruned_bare_partial
    if flt == "tree:0":
        shutil.rmtree(f.repo)
        offline = tmp_path / "offline"
        _git(offline, "checkout", "-b", "deleted-upstream-tree")
        (offline / "tree-only").write_text("tree filter work\n")
        _git(offline, "add", "tree-only")
        _git(offline, "commit", "-m", "tree branch")
        _git(tmp_path, "clone", "--bare", "--filter=tree:0", offline.as_uri(), str(f.repo))
        offline.rename(tmp_path / "offline2")
    if config_mode == "extensions_partialclone":
        _git(f.repo, "config", "--unset", "remote.origin.promisor")
        _git(f.repo, "config", "extensions.partialclone", "origin")
    _age(f.folder)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    row = scratch.row(report, f.folder.name)
    summary = sweep.summarize(report)
    info = f.folder.stat()
    assert (report["errors"], report["quarantined_entries"], f.folder.exists()) == (0, 0, True)
    assert (row["decision"], row["reason"]) == ("preserve", "partial_clone_incomplete")
    assert summary["by_decision"]["preserve"] == 1
    assert summary["by_reason"] == {"partial_clone_incomplete": 1}
    assert summary["bytes_by_reason"] == {"partial_clone_incomplete": row["bytes"]}
    assert summary["partial_clone_incomplete"] == [{"device": info.st_dev, "inode": info.st_ino, "bytes": row["bytes"]}]
    assert "git_save_failures" not in summary
    assert not any(word in json.dumps(summary) for word in (f.folder.name, "partial.git", "deleted-upstream"))


def test_partial_clone_incomplete_becomes_error_after_14_days(scratch, pruned_bare_partial, monkeypatch):
    """A kept incomplete partial clone must surface as an error once older than 14 days so it cannot hide forever."""
    f = pruned_bare_partial
    _age(f.folder)
    newest_change = sweep.tree_facts(f.folder)[2]
    clock = SimpleNamespace(now=newest_change + 14 * DAY)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: clock.now))
    at_limit = scratch.run(apply=True, recovery_dir=f.recovery)
    assert (at_limit["errors"], scratch.row(at_limit, f.folder.name)["reason"], f.folder.exists()) == (0, "partial_clone_incomplete", True)
    assert "overdue" not in sweep.summarize(at_limit)["partial_clone_incomplete"][0]
    clock.now = newest_change + 14 * DAY + 1
    overdue = scratch.run(apply=True, recovery_dir=f.recovery)
    info = f.folder.stat()
    row = scratch.row(overdue, f.folder.name)
    assert (overdue["errors"], row["decision"], row["reason"], f.folder.exists()) == (1, "preserve", "partial_clone_incomplete", True)
    assert sweep.summarize(overdue)["partial_clone_incomplete"] == [
        {"device": info.st_dev, "inode": info.st_ino, "bytes": row["bytes"], "overdue": True}
    ]


@pytest.mark.parametrize("damage", ["corrupt_tree_only", "corrupt_payload", "truncated_pack", "corrupt_idx"])
def test_partial_clone_damaged_pack_stays_git_save_failed(scratch, pruned_bare_partial, damage):
    """Point 2 (#3170): a damaged pack in a partial clone must remain git_save_failed and count as an error."""
    f = pruned_bare_partial
    if damage == "corrupt_idx":
        target = next((f.repo / "objects/pack").glob("*.idx"))
        target.chmod(0o644)
        buf = bytearray(target.read_bytes())
        buf[16] ^= 0xFF
        target.write_bytes(bytes(buf))
    else:
        target = next((f.repo / "objects/pack").glob("*.pack"))
        target.chmod(0o644)
        raw = target.read_bytes()
        if damage == "truncated_pack":
            target.write_bytes(raw[:20])
        elif damage == "corrupt_tree_only":
            tree_oid = _git(f.repo, "rev-parse", "deleted-upstream^{tree}")
            vp = _git(f.repo, "verify-pack", "-v", str(target))
            offset = next(int(ln.split()[4]) for ln in vp.splitlines() if ln.startswith(tree_oid))
            buf = bytearray(raw)
            buf[offset + 2] ^= 0xFF
            target.write_bytes(bytes(buf))
        else:
            buf = bytearray(raw)
            buf[len(buf) // 2] ^= 0xFF
            target.write_bytes(bytes(buf))
    _age(f.folder)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    row = scratch.row(report, f.folder.name)
    assert (report["errors"], report["quarantined_entries"], f.folder.exists()) == (1, 0, True)
    assert (row["decision"], row["reason"]) == ("preserve", "git_save_failed")
    if damage == "corrupt_tree_only":
        assert row["git_save_stage"] == "objects"


@pytest.mark.parametrize("unreadable_rel", ["objects/pack", "loose_dir"])
def test_partial_clone_unreadable_folder_stays_git_save_failed(scratch, pruned_bare_partial, monkeypatch, unreadable_rel):
    """Point 2 (#3170): an unreadable object directory during save must remain git_save_failed and count as an error."""
    f = pruned_bare_partial
    if unreadable_rel == "loose_dir":
        _, blob = _local_tip(f.repo)
        target = f.repo / "objects" / blob[:2]
    else:
        target = f.repo / unreadable_rel
    _age(f.folder)
    real_run = sweep._git_run
    locked = False

    def lock_at_objects(repo, *args, **kwargs):
        nonlocal locked
        if not locked and repo == f.repo and args[:3] == ("rev-list", "--objects", "--filter=blob:none"):
            target.chmod(0o000)
            locked = True
        return real_run(repo, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git_run", lock_at_objects)
    try:
        report = scratch.run(apply=True, recovery_dir=f.recovery)
    finally:
        target.chmod(0o755)
    row = scratch.row(report, f.folder.name)
    assert locked
    assert (report["errors"], report["quarantined_entries"], f.folder.exists()) == (1, 0, True)
    assert (row["decision"], row["reason"], row["git_save_stage"]) == ("preserve", "git_save_failed", "objects")


@pytest.mark.parametrize("stray_promisor", [False, True])
def test_full_clone_with_missing_objects_stays_git_save_failed(scratch, tmp_path, monkeypatch, stray_promisor):
    """Point 2 (#3170): a full clone with missing objects must remain git_save_failed even with a stray .promisor file."""
    source, witness, recovery = tmp_path / "source", tmp_path / "witness", tmp_path / "saved"
    _mkrepo(source, "base", "published\n")
    _git(source, "config", "uploadpack.allowFilter", "true")
    _git(tmp_path, "clone", source.as_uri(), str(witness))
    folder = scratch.root / "ended-full"
    repo = folder / "full.git"
    if stray_promisor:
        (source / "extra").write_text("omitted without partial config\n")
        _git(source, "add", "extra")
        _git(source, "commit", "-m", "extra")
        _git(tmp_path, "clone", "--bare", "--filter=blob:none", source.as_uri(), str(repo))
        for key in ("remote.origin.promisor", "remote.origin.partialclonefilter"):
            _git(repo, "config", "--unset", key)
        tip = _git(repo, "rev-parse", "HEAD")
    else:
        _git(tmp_path, "clone", "--bare", source.as_uri(), str(repo))
        tip, blob = _local_tip(repo)
        (repo / "objects" / blob[:2] / blob[2:]).unlink()
    source.rename(tmp_path / "offline")
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [witness])
    _age(folder)
    report = scratch.run(apply=True, recovery_dir=recovery)
    row = scratch.row(report, folder.name)
    assert (report["errors"], report["quarantined_entries"], folder.exists()) == (1, 0, True)
    assert (row["decision"], row["reason"]) == ("preserve", "git_save_failed")
    if stray_promisor:
        assert row["git_save_stage"] == "objects"
        assert _git(repo, "rev-parse", "HEAD") == tip
    else:
        assert _git(repo, "rev-parse", "refs/heads/topic") == tip


def test_partial_clone_refs_changed_during_look_stays_git_save_failed(scratch, pruned_bare_partial, monkeypatch):
    """Point 2 (#3170): refs changing during inspection of an incomplete partial clone must remain git_save_failed."""
    f = pruned_bare_partial
    head = _git(f.repo, "rev-parse", "HEAD")
    _age(f.folder)
    real_run = sweep._git_run
    mutated = False

    def mutate_ref_at_objects(repo, *args, **kwargs):
        nonlocal mutated
        result = real_run(repo, *args, **kwargs)
        if not mutated and repo == f.repo and args[:3] == ("rev-list", "--objects", "--no-object-names"):
            _git(f.repo, "update-ref", "refs/heads/late", head)
            mutated = True
        return result

    monkeypatch.setattr(sweep, "_git_run", mutate_ref_at_objects)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    row = scratch.row(report, f.folder.name)
    assert mutated
    assert (report["errors"], report["quarantined_entries"], f.folder.exists()) == (1, 0, True)
    assert (row["decision"], row["reason"], row["git_save_stage"]) == ("preserve", "git_save_failed", "refs_changed")


@pytest.mark.parametrize(("sibling_name", "sibling_broken"), [
    ("00-sibling", False),
    ("00-sibling", True),
    ("zz-sibling", True),
])
def test_partial_clone_incomplete_with_sibling_repo_preserves_and_cleans_staging(
    scratch, pruned_bare_partial, sibling_name, sibling_broken,
):
    """A sibling repo beside an incomplete partial clone never leaves staging behind and still reports sibling errors."""
    f = pruned_bare_partial
    sibling = f.folder / sibling_name
    _mkrepo(sibling, "draft.txt", "unpublished sibling\n")
    if sibling_broken:
        blob = _git(sibling, "rev-parse", "HEAD:draft.txt")
        (sibling / ".git/objects" / blob[:2] / blob[2:]).unlink()
    _age(f.folder)
    report = scratch.run(apply=True, recovery_dir=f.recovery)
    row = scratch.row(report, f.folder.name)
    assert f.folder.exists() and not list(f.recovery.rglob(".staging-*")) and not list(f.recovery.rglob("manifest.json"))
    if sibling_broken:
        assert (report["errors"], row["decision"], row["reason"]) == (1, "preserve", "git_save_failed")
    else:
        assert (report["errors"], row["decision"], row["reason"]) == (0, "preserve", "partial_clone_incomplete")


def test_unpublished_git_work_saved_recovered_and_purged_within_24h(scratch, tmp_path, monkeypatch):
    """Defect class (#3198): legacy/peer worker scratch with Git repos, stashes, filters, nested clones or hardlinks stayed forever or lost work."""
    root, recovery, origin, clock = Path(tempfile.mkdtemp(prefix="heldout-3198-", dir="/var/tmp")), tmp_path / "batch_state" / sweep.RECOVERY_DIR_NAME, tmp_path / "origin.git", SimpleNamespace(now=time.time() + 3 * DAY)
    outside, peer, unborn, clean, rec_stub, marker = root.parent / f"outside-hl-{root.name}", root / "peer-task-1", root / "legacy-task-1", root / "peer-clean", root / "rec-stub-1", tmp_path / "filter-ran"
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: clock.now))
    _git(tmp_path, "init", "--bare", str(origin))
    try:
        for dst in (peer / "repo", clean / "repo"):
            _git(tmp_path, "clone", str(origin), str(dst))
        (peer / "repo" / ".gitattributes").write_text("*.txt diff=up filter=f\n")
        for text, cmds in (("base\n", (("add", "."), ("commit", "-m", "base"), ("push", "-u", "origin", "HEAD"))), ("s1\n", (("stash", "push", "-m", "s1"),)), ("s2\n", (("stash", "push", "-m", "s2"),)), ("base\nunpushed\n", (("commit", "-am", "local"),)), ("base\nunpushed\ndirty\n", (("config", "diff.up.textconv", "tr a-z A-Z"), ("config", "filter.f.clean", f"sh -c 'touch {marker}; tr a-z A-Z'")))):
            (peer / "repo" / "tracked.txt").write_text(text)
            for c in cmds:
                _git(peer / "repo", *c)
        (peer / "repo" / "unique.txt").write_text("untracked\n")
        os.link(peer / "repo" / "unique.txt", outside)
        for p, fn, txt in ((peer / "repo" / "vendor", "sub.txt", "nested\n"), (unborn / "fresh", "draft.txt", "unborn\n")):
            _mkrepo(p, fn, txt, False)
        for sub, body in ((rec_stub / "bad-link" / ".git", "gitdir: /nonexistent/x\n"), (rec_stub / "bad-head" / ".git" / "HEAD", "bad\n")):
            sub.parent.mkdir(parents=True, exist_ok=True)
            sub.write_text(body)
        st = rec_stub.lstat()
        for tid, ex in (("legacy-task-1", {}), ("rec-stub-1", {"task_scratch": {"path": str(rec_stub), "dev": st.st_dev, "ino": st.st_ino}})):
            (scratch.tasks / f"{tid}.json").write_text(json.dumps({"task_id": tid, "status": "done", "finished_at": "2020-01-01T00:00:00Z", **ex}))
        _age(peer, unborn, clean, rec_stub)
        kw = dict(temp_root=root, task_root=scratch.tasks, repo_root=tmp_path, scratch=sweep.ScratchPolicy(), recovery_dir=recovery, apply=True)
        r1 = sweep.sweep(**kw)
        clock.now += 3600
        r2 = sweep.sweep(**kw)
        bundles = sorted(recovery.glob("*/*/manifest.json"))
        peer_dir, unborn_dir, restored = next(p.parent for p in bundles if "peer-task-1" in p.parent.name), next(p.parent for p in bundles if "legacy-task-1" in p.parent.name), tmp_path / "restored"
        _git(tmp_path, "clone", str(origin), str(restored))
        for a in (("fetch", str(next(peer_dir.glob("*-repo.bundle"))), "HEAD:refs/heads/recovered"), ("fetch", str(next(peer_dir.glob("*.stashes.bundle"))), "refs/stashes/*:refs/stashes/*"), ("checkout", "recovered"), ("apply", str(next(peer_dir.glob("*.patch"))))):
            _git(restored, *a)
        with tarfile.open(next(peer_dir.glob("*-repo.untracked.tgz")), "r:gz") as t1, tarfile.open(next(peer_dir.glob("*vendor.untracked.tgz")), "r:gz") as t2, tarfile.open(next(unborn_dir.glob("*.untracked.tgz")), "r:gz") as t3:
            assert (r1["errors"], r2["errors"], r1["quarantined_entries"], r2["purged_entries"], len(bundles), marker.exists(), any(d.exists() for d in (peer, unborn, clean, rec_stub)), outside.read_text(), _git(restored, "show", "refs/stashes/0:tracked.txt"), _git(restored, "show", "refs/stashes/1:tracked.txt"), t1.extractfile("unique.txt").read(), t2.extractfile("sub.txt").read(), t3.extractfile("draft.txt").read(), (restored / "tracked.txt").read_text()) == (0, 0, 4, 4, 2, False, False, "untracked\n", "s1", "s2", b"untracked\n", b"nested\n", b"unborn\n", "base\nunpushed\ndirty\n")
    finally:
        outside.unlink(missing_ok=True)
        shutil.rmtree(root, ignore_errors=True)
def test_git_recovery_guards_and_14d_cto_saved_scratch_retention(scratch, tmp_path, monkeypatch):
    """Defect class (#3198): incomplete saves, borrowed objects (incl. excluded/other temp), worktrees (both directions), collected files, running tasks or <14d recovery deleted."""
    recovery, other_tmp = tmp_path / "batch_state" / sweep.RECOVERY_DIR_NAME, tmp_path / "other-tmp"
    other_tmp.mkdir()
    monkeypatch.setattr(sweep, "SYSTEM_TEMP_AREAS", (scratch.root, other_tmp))
    donor, donor2, donor3, borrower, ext_repo, wt_holder, wt_main, pdf_dir, running, bad_save = scratch.root / "donor", scratch.root / "donor-excl", scratch.root / "donor-other", scratch.root / "borrower", tmp_path / "ext-repo", scratch.root / "has-worktree", scratch.root / "wt-main", scratch.tree("has-pdf"), scratch.tree("live-task"), scratch.root / "bad-save"
    for d, dst in ((donor, borrower / "repo"), (donor2, scratch.root / "claude-seat" / "repo"), (donor3, other_tmp / "other-borrower" / "repo")):
        _mkrepo(d / "repo", "a.txt", "v\n")
        _git(tmp_path, "clone", "--shared", str(d / "repo"), str(dst))
    for rwt, br, dst in ((ext_repo, "b1", wt_holder / "wt"), (wt_main / "repo", "b2", tmp_path / "ext-wt")):
        _mkrepo(rwt, "m.txt", "v\n")
        _git(rwt, "worktree", "add", "-b", br, str(dst))
    _mkrepo(bad_save / "repo", "u.txt", "v\n", False)
    (pdf_dir / "book.pdf").write_bytes(b"%PDF-" + b"x" * 2048)
    (scratch.tasks / "live-task.json").write_text(json.dumps({"task_id": "live-task", "status": "running"}))
    _age(donor, donor2, donor3, borrower, wt_holder, wt_main, pdf_dir, running, bad_save)
    real_save = sweep._save_unpublished_git
    monkeypatch.setattr(sweep, "_save_unpublished_git", lambda p, *a, **kw: (None, None, "git_save_failed") if p.name == "bad-save" else real_save(p, *a, **kw))
    by = {r["name"]: (r["decision"], r["reason"]) for r in scratch.run(apply=True, recovery_dir=recovery)["rows"]}
    assert [by[k] for k in ("donor", "donor-excl", "donor-other", "has-worktree", "wt-main", "has-pdf", "live-task", "bad-save")] == [("preserve", "borrowed_git_objects")] * 3 + [("preserve", "registered_worktree")] * 2 + [("preserve", "collected_files"), ("preserve", "task_not_settled"), ("preserve", "git_save_failed")] and by["borrower"][0] == "quarantined"
    monkeypatch.setattr(sweep, "_save_unpublished_git", real_save)
    assert scratch.run(apply=True, recovery_dir=recovery)["quarantined_entries"] == 1
    next(recovery.rglob("*.untracked.tgz")).write_bytes(b"corrupted")
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: scratch.now + 8 * DAY))
    legacy_cto, legacy_bad, inv = recovery / "20261227", recovery / "20200102", sweep.TaskInventory({}, frozenset(), True)
    for d, fn, body in ((legacy_cto, "t1.patch", "diff\n"), (legacy_bad, "notes.txt", "x\n")):
        d.mkdir(parents=True, exist_ok=True)
        (d / fn).write_text(body)
    early, later = [sweep.expire_recovery_dir(recovery, now=time.time() + days * DAY, retention_s=sweep.RECOVERY_RETENTION_S, tasks=inv, references=[], process_complete=True, repo_root=tmp_path, apply=True) for days in (9, 16)]
    assert any(r["reason"] == "purge_recovery_incomplete" for r in scratch.run(apply=True, recovery_dir=recovery)["rows"]) and (early["expired_entries"], later["expired_entries"], legacy_cto.exists(), legacy_bad.is_dir(), later["by_reason"]["recovery_unverified_content"]) == (0, 1, False, True, 1) and early["by_reason"]["recovery_within_window"] >= 1


@pytest.mark.parametrize("guard", ["active", "resume", "worktree", "link", "holder", "unknown", "save"])
def test_agy_scratch_protects_session_and_saves_unique_files(scratch, tmp_path, monkeypatch, guard):
    """A session must never lose a working copy on resume or an ignored or loose download on purge."""
    home, second = tmp_path / "home", tmp_path / "home" / "other"
    second.mkdir(mode=0o700, parents=True)
    bindings = tmp_path / "accounts"
    bindings.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(second)}}}))
    bindings.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", str(bindings))
    sid = "abcd1234-1234-1234-1234-123456789012"
    for base in (home, second):
        app = base / ".gemini" / "antigravity-cli"
        folder = app / "brain" / sid / "scratch"
        folder.mkdir(parents=True)
        (folder / "lesson.png").write_bytes(b"unique")
        (folder.parent / "notes").write_text("keep")
        (app / "conversations").mkdir()
        conversation = app / "conversations" / (sid + ".pb")
        conversation.touch()
    if guard == "link":
        folder.rename(tmp_path / "target")
        folder.symlink_to(tmp_path / "target")
    if guard == "worktree":
        monkeypatch.setattr(sweep, "registered_worktrees", lambda _: {folder / "checkout"})
    if guard == "holder":
        monkeypatch.setattr(sweep, "process_snapshot", lambda: ([(52, conversation)], True))
    if guard == "active":
        (scratch.tasks / "job.json").write_text(json.dumps({"task_id": "job", "agent": "agy", "status": "running"}))
        (scratch.tasks / "job.log").write_text("conversation=" + sid)
    if guard == "unknown":
        os.utime(conversation, (scratch.now - 18 * 3600,) * 2)
    if guard == "resume":
        original = sweep.move_entry

        def resume(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == folder:
                os.utime(conversation, (scratch.now,) * 2)
            return result
        monkeypatch.setattr(sweep, "move_entry", resume)
    if guard == "save":
        _mkrepo(folder / "repo", ".gitignore", "*.txt\n")
        (folder / "repo" / "source.txt").write_text("unique source")
    options = dict(agy=True, recovery_dir=tmp_path / "saved")
    dry = scratch.run(**options)["agy_scratch"]
    assert folder.exists() and dry["count"] == (0 if guard == "active" else 2 if guard in {"save", "resume"} else 1)
    report = scratch.run(**options, apply=True)
    assert report["errors"] == 0 and conversation.exists() and (folder.parent / "notes").exists()
    if guard != "save":
        assert folder.is_symlink() == (guard == "link") and (folder / "lesson.png").read_bytes() == b"unique"
        return
    assert dry["count"] == 2 and dry["gb"] > 0 and not folder.exists()
    monkeypatch.setattr(sweep.time, "time", lambda: scratch.now + 3600)
    assert scratch.run(**options, apply=True)["agy_scratch"]["purged"] == 2
    contents = {}
    for archive in options["recovery_dir"].rglob("*.tgz"):
        with tarfile.open(archive) as tar:
            contents.update({m.name: tar.extractfile(m).read() for m in tar if m.isfile()})
    assert contents["lesson.png"] == b"unique" and contents["source.txt"] == b"unique source"
