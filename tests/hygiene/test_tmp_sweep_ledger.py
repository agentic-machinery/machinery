"""Deletion ledger, recoverable quarantine, purge and restore of the temp sweep (#9887).

Real files, renames and processes throughout; a crash is a real child
process killed between two steps with ``os._exit``.
"""

from __future__ import annotations

import errno
import itertools
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.hygiene import tmp_sweep as sweep
from lu_machinery.hygiene import tmp_sweep_ledger as ledger_mod
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


DAY = 86400
OLD = time.time() - 3 * DAY
REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_PROCESS_SNAPSHOT = sweep.process_snapshot
HOLDER = "import os, sys, time; os.chdir(sys.argv[1]); sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(60)"
# Runs one apply sweep as a separate process and kills itself at ``point``.
CRASH_DRIVER = """
import os, sys, time
from pathlib import Path
from types import SimpleNamespace
from lu_machinery.hygiene import tmp_sweep as sweep

root, tasks, repo, point, offset = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], float(sys.argv[5])
now = float(sys.argv[6]) + offset
sweep.time = SimpleNamespace(time=lambda: now)
sweep.process_snapshot = lambda *a, **kw: ([], True)
sweep.registered_worktrees = lambda _: set()
sweep.protected_roots = lambda: set()
real_rename, real_reap = sweep.rename_noreplace, sweep.reap_attributed_temp

def rename(*args):
    if point == "before_rename":
        os._exit(137)
    real_rename(*args)
    if point == "after_rename":
        os._exit(137)

def reap(*args, **kwargs):
    if point == "before_reap":
        os._exit(137)
    real_reap(*args, **kwargs)
    os._exit(137)

sweep.rename_noreplace = rename
sweep.reap_attributed_temp = reap
sweep.sweep(temp_root=root, task_root=tasks, repo_root=repo, scratch=sweep.ScratchPolicy(), apply=True)
os._exit(0)
"""


@pytest.fixture
def box(tmp_path, monkeypatch, isolated_state_home):
    """A temp root with a three-day-old tree and file, a task root, and a movable sweep clock."""
    root = tmp_path / "system-temp"
    root.mkdir()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    start = time.time() + 3 * DAY
    clock = SimpleNamespace(now=start)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(sweep, "process_snapshot", lambda *a, **kw: ([], True))
    monkeypatch.setattr(sweep, "registered_worktrees", lambda _: set())
    monkeypatch.setattr(sweep, "protected_roots", lambda: set())
    state = isolated_state_home / "learn-ukrainian" / "tmp-sweep"

    def tree(name="hand-made-scratch"):
        path = root / name
        (path / "deep" / "empty").mkdir(parents=True)
        (path / "deep" / "payload").write_bytes(os.urandom(8192))
        (path / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
        os.chmod(path / "run.sh", 0o700)
        (path / "link").symlink_to("deep/payload")
        for entry in (path / "deep" / "payload", path / "deep" / "empty", path / "run.sh", path / "deep", path):
            os.utime(entry, (OLD, OLD))
        os.utime(path / "link", (OLD, OLD), follow_symlinks=False)
        return path

    def run(**kwargs):
        kwargs.setdefault("scratch", sweep.ScratchPolicy())
        return sweep.sweep(temp_root=root, task_root=tasks, repo_root=tmp_path, **kwargs)

    def at(days):
        clock.now = start + days * DAY

    def records():
        return [json.loads(line) for line in (state / "ledger.jsonl").read_text().splitlines()]

    def entries():
        return ledger_mod.Ledger(state).entries()[0]

    def crash(point, days=0.0):
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                CRASH_DRIVER,
                str(root),
                str(tasks),
                str(tmp_path),
                point,
                str(days * DAY),
                str(start),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert child.returncode == 137, child.stderr.decode()

    return SimpleNamespace(
        root=root,
        tasks=tasks,
        tmp=tmp_path,
        state=state,
        tree=tree,
        run=run,
        at=at,
        records=records,
        entries=entries,
        crash=crash,
    )


def snapshot(path: Path) -> dict[str, tuple]:
    """Bytes, permission bits, mtime and link target of every node below ``path``."""
    nodes = {}
    for node in [path, *sorted(path.rglob("*"))]:
        info = node.lstat()
        content = os.readlink(node) if node.is_symlink() else node.read_bytes() if node.is_file() else None
        nodes[str(node.relative_to(path))] = (info.st_mode, info.st_mtime_ns, content)
    return nodes


def only(entries):
    [entry] = entries.values()
    return entry


def quarantines(root):
    return sorted(root.glob(sweep.QUARANTINE_PREFIX + "*"))


def test_ledger_record_is_durable_before_the_rename(box, monkeypatch):
    entry = box.tree()
    real_rename = sweep.rename_noreplace
    seen = []

    def rename(src_fd, src, dst_fd, dst):
        if not seen:
            # A fresh reader sees the complete record while the entry is still at its path.
            seen.append(box.records())
            assert entry.is_dir()
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    report = box.run(apply=True)
    [[record]] = seen
    assert record["event"] == "quarantine" and record["schema"] == ledger_mod.SCHEMA
    assert record["original_path"] == str(entry) and record["run_id"] == report["run_id"]
    assert Path(record["quarantine_path"]).parent.name.startswith(sweep.QUARANTINE_PREFIX)
    assert record["owner_uid"] == os.getuid() and record["reason"] == "unattributed_scratch"
    assert (record["file_count"], record["total_bytes"]) == (2, 8192 + 18)
    manifest = {item["path"]: item for item in record["manifest"]}
    assert set(manifest) == {".", "deep", "deep/empty", "deep/payload", "link", "run.sh"}
    assert manifest["link"]["target"] == "deep/payload" and manifest["run.sh"]["mode"] == 0o700
    assert len(manifest["deep/payload"]["sha256"]) == 64
    row = next(r for r in report["rows"] if r["name"] == entry.name)
    assert (row["decision"], row["ledger_id"]) == ("quarantined", record["ledger_id"])
    assert [r["event"] for r in box.records()] == ["quarantine", "quarantined"]


def test_large_files_are_recorded_without_digest(box):
    entry = box.tree()
    box.run(apply=True, digest_limit=4096)
    manifest = {item["path"]: item for item in only(box.entries()).intent["manifest"]}
    assert manifest["deep/payload"] == manifest["deep/payload"] | {"digest_skipped_size": True, "size": 8192}
    assert "sha256" not in manifest["deep/payload"] and "sha256" in manifest["run.sh"]
    assert not entry.exists()


def test_crash_between_ledger_write_and_rename_is_reconciled(box):
    entry = box.tree()
    box.crash("before_rename")
    first = only(box.entries())
    assert first.state == "pending" and entry.is_dir()
    dry = box.run()
    assert next(r for r in dry["rows"] if r.get("ledger_id") == first.ledger_id)["reason"] == "ledger_unreconciled"
    box.run(apply=True)
    states = {key: value.state for key, value in box.entries().items()}
    assert states.pop(first.ledger_id) == "at_origin" and list(states.values()) == ["quarantined"]
    reconciled = [r for r in box.records() if r["ledger_id"] == first.ledger_id][-1]
    assert (reconciled["event"], reconciled["outcome"]) == ("reconciled", "at_origin")


def test_crash_after_rename_before_confirmation_returns_the_entry(box):
    entry = box.tree()
    before = snapshot(entry)
    box.crash("after_rename")
    first = only(box.entries())
    assert first.state == "pending" and not entry.exists() and first.location.is_dir()
    box.run(apply=True)
    events = [(r["event"], r.get("outcome")) for r in box.records() if r["ledger_id"] == first.ledger_id]
    assert events == [("quarantine", None), ("reconciled", "returned")]
    # Returned unverified, then quarantined afresh under a new ledger id.
    [second] = [e for e in box.entries().values() if e.ledger_id != first.ledger_id]
    assert second.state == "quarantined" and snapshot(second.location) == before


@pytest.mark.parametrize("point", ["before_reap", "after_reap"])
def test_interrupted_purge_is_completed_or_reconciled(box, point):
    box.tree()
    box.run(apply=True)
    entry = only(box.entries())
    box.crash(point, days=8)
    assert box.entries()[entry.ledger_id].state == "purging"
    box.at(8)
    report = box.run(apply=True)
    events = [r["event"] for r in box.records() if r["ledger_id"] == entry.ledger_id]
    if point == "before_reap":
        assert events[-3:] == ["purge", "purge", "purged"] and report["purged_entries"] == 1
    else:
        assert events[-2:] == ["purge", "reconciled"] and box.records()[-1]["outcome"] == "purged"
    assert box.entries()[entry.ledger_id].state == "purged" and not entry.location.exists()


def test_restore_round_trip_is_byte_identical(box, capsys):
    entry = box.tree()
    before = snapshot(entry)
    box.run(apply=True)
    held = only(box.entries())
    assert not entry.exists() and snapshot(held.location) == before
    assert sweep.main(["restore", held.ledger_id]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result | {"restored": True, "verified": True, "mismatch_count": 0} == result
    assert snapshot(entry) == before and not quarantines(box.root)
    assert [r["event"] for r in box.records()][-2:] == ["restore", "restored"]
    assert box.entries()[held.ledger_id].state == "restored"
    # Restored means back in the pipeline, never twice.
    assert sweep.main(["restore", held.ledger_id]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "state_restored"


def test_restore_reports_a_tree_changed_in_quarantine(box, capsys):
    entry = box.tree()
    box.run(apply=True)
    held = only(box.entries())
    (held.location / "deep" / "payload").write_bytes(b"changed")
    assert sweep.main(["restore", held.ledger_id]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["restored"], result["verified"], result["mismatches"]) == (True, False, ["deep/payload"])
    assert (entry / "deep" / "payload").read_bytes() == b"changed"


def test_restore_never_overwrites(box, capsys, monkeypatch):
    entry = box.tree()
    box.run(apply=True)
    held = only(box.entries())
    entry.mkdir()
    (entry / "newcomer").write_text("unrelated")
    count = len(box.records())
    assert sweep.main(["restore", held.ledger_id]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "original_path_exists"
    assert len(box.records()) == count and (entry / "newcomer").read_text() == "unrelated"
    # The name is taken between the check and the rename: renameat2 refuses, and the ledger says so.
    shutil.rmtree(entry)
    real_rename = sweep.rename_noreplace

    def racing(*args):
        entry.mkdir()
        real_rename(*args)

    monkeypatch.setattr(sweep, "rename_noreplace", racing)
    assert sweep.main(["restore", held.ledger_id]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["restored"], result["reason"], result["error"]) == (False, "original_path_exists", "EEXIST")
    assert [r["event"] for r in box.records()][-2:] == ["restore", "restore_failed"]
    assert box.entries()[held.ledger_id].state == "quarantined" and (held.location / "deep" / "payload").exists()
    assert list(entry.iterdir()) == []


def test_restore_unknown_id_creates_nothing(box):
    with pytest.raises(SystemExit) as exc:
        sweep.main(["restore", "000000000000"])
    assert exc.value.code == 2 and not box.state.exists()


def test_restore_unknown_id_and_busy_ledger(box, capsys):
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    with pytest.raises(SystemExit) as exc:
        sweep.main(["restore", "000000000000"])
    assert exc.value.code == 2
    with ledger_mod.Ledger(box.state).exclusive(wait=False):
        assert sweep.main(["restore", held.ledger_id]) == 1
    assert "holds the ledger" in capsys.readouterr().err
    assert held.location.is_dir()


def test_purge_happens_only_after_the_window(box):
    entry = box.tree()
    box.run(apply=True)
    held = only(box.entries())
    box.at(6.9)
    inside = box.run(apply=True)
    assert inside["purged_entries"] == 0 and inside["quarantine_held_entries"] == 1 and held.location.is_dir()
    box.at(7.1)
    restricted = box.run(scratch=None, settled_task_only=True, apply=True)
    assert restricted["purged_entries"] == 0 and held.location.is_dir()
    assert "pytest_retention" not in restricted
    assert held.intent["reason"] == "unattributed_scratch"
    dry = box.run()
    assert (dry["purgeable_entries"], dry["bytes_purgeable"]) == (1, held.intent["allocated_bytes"])
    assert dry["projected_free_bytes"] == dry["free_bytes"] + dry["bytes_purgeable"] and held.location.is_dir()
    applied = box.run(apply=True)
    assert applied["purged_entries"] == 1 and applied["bytes_reclaimed"] == held.intent["allocated_bytes"]
    assert applied["quarantine_held_entries"] == 0 and not held.location.exists() and not quarantines(box.root)
    assert [r["event"] for r in box.records()] == ["quarantine", "quarantined", "purge", "purged"]
    assert not entry.exists()


def _confirm_now(box) -> None:
    """Date the entry's confirmation to the real now: the box clock runs ahead, so no later change would be later."""
    rows = box.records()
    now = time.time()
    rows[-1]["at"] = ledger_mod.utc_iso(now)
    assert rows[-1]["event"] == "quarantined"
    ledger = box.state / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
    while ledger.stat().st_ctime <= now:  # file times tick coarser than the clock
        os.utime(ledger)


def _age_out(*nodes: Path) -> None:
    """What the system temp cleaner does: delete, then put the directory's own times back."""
    for node in nodes:
        info = node.parent.stat()
        node.rmdir() if node.is_dir() else node.unlink()
        os.utime(node.parent, ns=(info.st_atime_ns, info.st_mtime_ns))


def test_purge_removes_an_entry_the_system_cleaner_already_thinned_out(box):
    """Defect class (#3080): a deletion by the system's temp cleaner read as a write, so the entry stayed forever."""
    box.tree()
    box.run(apply=True)
    _confirm_now(box)
    held = only(box.entries())
    _age_out(held.location / "deep" / "payload", held.location / "link")
    assert (held.location / "deep").stat().st_ctime > held.confirmed_at
    box.at(8)
    assert box.run(apply=True)["purged_entries"] == 1
    assert not held.location.exists()


def test_thinned_quarantine_retries_after_late_borrower_leaves(box, monkeypatch):
    """A borrower appearing after durable purge intent must not strand the cleaner's survivors."""
    box.tree()
    box.run(apply=True)
    _confirm_now(box)
    held = only(box.entries())
    _age_out(held.location / "deep" / "payload")
    before = snapshot(held.location)
    alt = box.root / "borrower" / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True)
    alt.write_text("")
    box.at(8)
    append = ledger_mod.Ledger.append
    reap = sweep.reap_attributed_temp
    calls = []

    def borrow_after_intent(self, record):
        result = append(self, record)
        if record["event"] == "purge":
            assert only(box.entries()).state == "purging"
            alt.write_text(f"{held.location}\n")
        return result

    def track_reap(path, **kwargs):
        calls.append(path)
        return reap(path, **kwargs)

    monkeypatch.setattr(sweep, "reap_attributed_temp", track_reap)
    with monkeypatch.context() as patch:
        patch.setattr(ledger_mod.Ledger, "append", borrow_after_intent)
        veto = box.run(apply=True, scratch=None)
    row = next(r for r in veto["rows"] if r.get("ledger_id") == held.ledger_id)
    assert (row["decision"], row["reason"]) == ("preserve", "purge_borrowed_git_objects")
    assert veto["purged_entries"] == veto["errors"] == 0
    assert not calls and snapshot(held.location) == before

    ledger = box.state / ledger_mod.LEDGER_NAME
    journal = ledger.read_bytes()
    with_borrower = box.run(scratch=None)
    assert with_borrower["purgeable_entries"] == 0
    assert any(r["reason"] == "purge_borrowed_git_objects" for r in with_borrower["rows"])
    alt.unlink()
    preview = box.run(scratch=None)
    assert (preview["purgeable_entries"], preview["errors"]) == (1, 0)
    assert ledger.read_bytes() == journal and snapshot(held.location) == before and not calls
    reopened = only(box.entries())
    assert reopened.state == "quarantined" and reopened.confirmed_at == held.confirmed_at
    assert [r["event"] for r in reopened.records] == ["quarantine", "quarantined", "purge", "purge_vetoed"]

    applied = box.run(apply=True, scratch=None)
    assert (applied["purged_entries"], applied["errors"]) == (1, 0)
    assert box.run(apply=True, scratch=None)["purged_entries"] == 0
    assert calls == [held.location] and not held.location.exists()
    assert [r["event"] for r in box.records()[len(reopened.records) :]] == ["purge", "purged"]


@pytest.mark.parametrize("history", ["interrupted", "legacy", "unknown", "wrong_run", "retry", "ambiguous"])
def test_veto_cannot_relax_an_unproven_purge(box, history):
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    _age_out(held.location / "deep" / "payload")
    box.at(8)
    ledger = ledger_mod.Ledger(box.state)
    reason = "purge_borrowed_git_objects"

    def append(event, run="first", **fields):
        ledger.append(sweep._event(held.ledger_id, run, event, **fields))

    append("purge")
    if history == "legacy":
        append("purge_failed", error=reason)
    elif history == "unknown":
        append("purge_vetoed", reason="purge_borrowed_objects_unknown")
    elif history == "wrong_run":
        append("purge_vetoed", "second", reason=reason)
    elif history == "retry":
        append("purge_failed", error="EIO")
        append("purge", "second")
        append("purge_vetoed", "second", reason=reason)
    elif history == "ambiguous":
        append("purge_kept_ambiguous")
        append("purge_vetoed", reason=reason)

    assert only(box.entries()).state == ("purge_kept_ambiguous" if history == "ambiguous" else "purging")
    journal = ledger.path.read_bytes()
    before = snapshot(held.location)
    preview = box.run()
    assert (preview["purgeable_entries"], preview["errors"]) == (0, 1)
    assert ledger.path.read_bytes() == journal
    applied = box.run(apply=True)
    assert (applied["purged_entries"], applied["quarantine_kept_ambiguous_entries"]) == (0, 1)
    assert snapshot(held.location) == before


def test_purge_veto_does_not_authorize_an_identical_replacement(box):
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    box.at(8)
    ledger = ledger_mod.Ledger(box.state)
    ledger.append(sweep._event(held.ledger_id, "first", "purge"))
    ledger.append(sweep._event(held.ledger_id, "first", "purge_vetoed", reason="purge_borrowed_git_objects"))
    original = held.location.rename(box.tmp / "original")
    shutil.copytree(original, held.location, symlinks=True)
    replacement = held.location.stat()
    assert box.run(scratch=None)["purgeable_entries"] == 0
    assert box.run(scratch=None, apply=True)["purged_entries"] == 0
    assert held.original.stat().st_ino == replacement.st_ino
    assert snapshot(held.original) == snapshot(original)


@pytest.mark.parametrize("change", ["added", "rewritten", "chmod", "touched-directory", "xattr"])
def test_purge_keeps_a_thinned_entry_that_was_also_written(box, change):
    """Defect class (#3080): excusing the cleaner's deletions must not excuse someone's write beside them."""
    box.tree()
    box.run(apply=True)
    _confirm_now(box)
    held = only(box.entries())
    _age_out(held.location / "deep" / "payload")
    if change == "added":
        (held.location / "deep" / "new").write_text("mine")
    elif change == "rewritten":
        (held.location / "run.sh").write_text("mine")
    elif change == "chmod":
        (held.location / "deep").chmod(0o711)
    elif change == "xattr":
        os.setxattr(held.location / "deep", "user.note", b"mine")  # no manifest records it
    else:
        os.utime(held.location / "deep" / "empty", (OLD, OLD))  # lost nothing, yet changed
    box.at(8)
    assert box.run(apply=True)["purged_entries"] == 0
    assert held.location.is_dir()


@pytest.mark.parametrize("change", ["linked", "unlinked", "chmod", "xattr", "unhashed", "rewritten"])
def test_purge_ignores_link_counts_but_no_other_file_change(box, change):
    """Defect class (#3169): uv linking a cached file elsewhere read as a write, so the scratch stayed forever."""
    entry = box.tree("task-linked")
    info = entry.lstat()
    (box.tasks / "task-linked.json").write_text(json.dumps({
        "task_id": "task-linked", "status": "done", "finished_at": "2020-01-01T00:00:00Z",
        "task_scratch": {"path": str(entry), "dev": info.st_dev, "ino": info.st_ino},
    }))
    cached = box.tmp / "cached"
    os.link(entry / "deep" / "payload", cached)
    content = cached.read_bytes()
    box.run(apply=True, digest_limit=4096 if change == "unhashed" else ledger_mod.DEFAULT_DIGEST_LIMIT)
    _confirm_now(box)
    held = only(box.entries())
    payload = held.location / "deep" / "payload"
    if change == "unlinked":
        cached.unlink()
    elif change == "chmod":
        payload.chmod(0o711)
    elif change == "xattr":
        os.setxattr(payload, "user.note", b"mine")  # no manifest records it
    elif change == "rewritten":
        payload.write_bytes(content[::-1])
        os.utime(payload, (OLD, OLD))
    else:
        os.link(cached, box.tmp / "another-environment")
    assert payload.stat().st_ctime > held.confirmed_at
    box.at(8)
    purged = change in {"linked", "unlinked"}
    assert box.run(apply=True)["purged_entries"] == int(purged)
    assert held.location.exists() is not purged
    if change == "linked":
        assert cached.read_bytes() == content


def test_purge_keeps_an_entry_held_again(box, monkeypatch, tmp_path):
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    monkeypatch.setattr(sweep, "process_snapshot", lambda *a, **kw: (REAL_PROCESS_SNAPSHOT()[0], True))
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(held.location / "deep")], stdout=subprocess.PIPE, cwd=tmp_path
    )
    try:
        assert child.stdout.readline() == b"ready\n"
        box.at(8)
        report = box.run(apply=True)
        row = next(r for r in report["rows"] if r.get("ledger_id") == held.ledger_id)
        assert (row["decision"], row["reason"]) == ("preserve", "purge_live_process")
        assert held.location.is_dir() and [r["event"] for r in box.records()] == ["quarantine", "quarantined"]
    finally:
        child.kill()
        child.wait()
    assert box.run(apply=True)["purged_entries"] == 1


@pytest.mark.parametrize("probe", ["task_reference", "task_inventory", "liveness"])
def test_purge_keeps_an_entry_on_any_unproven_predicate(box, monkeypatch, probe):
    entry = box.tree()
    box.run(apply=True)
    held = only(box.entries())
    if probe == "task_reference":
        (box.tasks / "impl-x.json").write_text(
            json.dumps({"task_id": "impl-x", "status": "running", "cwd": str(entry)})
        )
    elif probe == "task_inventory":
        (box.tasks / "impl-x.json").write_text("{torn")
    else:
        monkeypatch.setattr(sweep, "process_snapshot", lambda *a, **kw: ([], False))
    box.at(8)
    row = next(r for r in box.run(apply=True)["rows"] if r.get("ledger_id") == held.ledger_id)
    expected = {"task_reference": "purge_task_reference", "task_inventory": "purge_task_inventory_unknown"}
    assert row["reason"] == expected.get(probe, "purge_liveness_unknown") and held.location.is_dir()


def test_purge_keeps_an_entry_whose_contents_changed(box):
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    (held.location / "deep" / "payload").write_bytes(b"new bytes")
    box.at(8)
    row = next(r for r in box.run(apply=True)["rows"] if r.get("ledger_id") == held.ledger_id)
    assert (
        row["reason"] == "purge_manifest_changed" and (held.location / "deep" / "payload").read_bytes() == b"new bytes"
    )


def _fail_reap(*_args, **_kwargs):
    raise OSError(errno.EIO, "injected before deletion")


def _partial_reap(path, **_kwargs):
    """Delete part of the tree, then fail, as an interrupted common reaper would."""
    (path / "deep" / "payload").unlink()
    (path / "link").unlink()
    raise OSError(errno.EIO, "injected mid-deletion")


def _interrupt_purge(box, monkeypatch, reaper):
    """Quarantine the fixture tree, then let a purge past the window fail inside ``reaper``."""
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    real = sweep.reap_attributed_temp
    monkeypatch.setattr(sweep, "reap_attributed_temp", reaper)
    box.at(8)
    report = box.run(apply=True)
    monkeypatch.setattr(sweep, "reap_attributed_temp", real)
    assert report["errors"] == 1 and box.entries()[held.ledger_id].state == "purging"
    return held


def test_purge_retry_after_failure_before_deletion_purges_an_untouched_tree(box, monkeypatch):
    held = _interrupt_purge(box, monkeypatch, _fail_reap)
    report = box.run(apply=True)
    events = [r["event"] for r in box.records() if r["ledger_id"] == held.ledger_id]
    assert report["purged_entries"] == 1 and report["errors"] == 0 and not held.location.exists()
    assert events[-4:] == ["purge", "purge_failed", "purge", "purged"]


@pytest.mark.parametrize("change", ["rewritten", "added"])
def test_purge_retry_after_failure_before_deletion_refuses_changed_contents(box, monkeypatch, capsys, change):
    held = _interrupt_purge(box, monkeypatch, _fail_reap)
    if change == "rewritten":
        (held.location / "deep" / "payload").write_bytes(b"modified payload")
    else:
        (held.location / "deep" / "newcomer").write_bytes(b"not in the manifest")
    report = box.run(apply=True)
    row = next(r for r in report["rows"] if r.get("ledger_id") == held.ledger_id)
    assert (row["decision"], row["reason"], report["errors"]) == ("preserve", "purge_kept_ambiguous", 1)
    assert [r["event"] for r in box.records()][-3:] == ["purge", "purge_failed", "purge_kept_ambiguous"]
    assert box.entries()[held.ledger_id].state == "purge_kept_ambiguous"
    # The refused entry can still go back to its path; the verification shows what differs.
    assert sweep.main(["restore", held.ledger_id]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["restored"], result["verification"]) == (True, "mismatch")
    changed = held.original / "deep" / ("payload" if change == "rewritten" else "newcomer")
    assert changed.exists() and changed.relative_to(held.original).as_posix() in result["mismatches"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_purge_retry_of_an_unreadable_tree_is_kept_ambiguous_and_counted(box, monkeypatch):
    """An interrupted purge whose tree cannot be read is kept, recorded and counted, not a plain preserve."""
    held = _interrupt_purge(box, monkeypatch, _fail_reap)
    os.chmod(held.location / "deep", 0)
    try:
        report = box.run(apply=True)
        row = next(r for r in report["rows"] if r.get("ledger_id") == held.ledger_id)
        assert (row["decision"], row["reason"]) == ("preserve", "purge_kept_ambiguous")
        assert (report["errors"], report["quarantine_kept_ambiguous_entries"]) == (1, 1)
        events = [r["event"] for r in box.records() if r["ledger_id"] == held.ledger_id]
        assert events[-3:] == ["purge", "purge_failed", "purge_kept_ambiguous"]
        assert box.entries()[held.ledger_id].state == "purge_kept_ambiguous"
    finally:
        os.chmod(held.location / "deep", 0o700)
    assert (held.location / "deep" / "payload").exists()


@pytest.mark.parametrize("change", [None, "rewritten", "added"])
def test_purge_retry_after_partial_deletion_keeps_the_survivors(box, monkeypatch, capsys, change):
    """A deletion that stopped part-way changed the survivors' directories, so nothing left is deleted on a guess."""
    held = _interrupt_purge(box, monkeypatch, _partial_reap)
    assert not (held.location / "deep" / "payload").exists() and (held.location / "run.sh").exists()
    if change == "rewritten":
        (held.location / "run.sh").write_bytes(b"#!/bin/sh\necho changed\n")
    elif change == "added":
        (held.location / "deep" / "newcomer").write_bytes(b"not in the manifest")
    report = box.run(apply=True)
    row = next(r for r in report["rows"] if r.get("ledger_id") == held.ledger_id)
    assert (row["decision"], row["reason"], report["errors"]) == ("preserve", "purge_kept_ambiguous", 1)
    assert report["purged_entries"] == 0 and report["quarantine_kept_ambiguous_entries"] == 1
    events = [r["event"] for r in box.records() if r["ledger_id"] == held.ledger_id]
    assert events[-3:] == ["purge", "purge_failed", "purge_kept_ambiguous"]
    assert (held.location / "run.sh").exists() and (held.location / "deep").is_dir()
    # Later runs keep it, report it and count it, without another record, until a person disposes of it.
    box.at(30)
    later = box.run(apply=True)
    row = next(r for r in later["rows"] if r.get("ledger_id") == held.ledger_id)
    assert (row["reason"], later["errors"], later["quarantine_kept_ambiguous_entries"]) == (
        "purge_kept_ambiguous",
        1,
        1,
    )
    assert sweep.summarize(later)["by_reason"]["purge_kept_ambiguous"] == 1
    assert [r["event"] for r in box.records() if r["ledger_id"] == held.ledger_id] == events
    # Disposal: restore brings the survivors back, and the verification names what is missing or changed.
    assert sweep.main(["restore", held.ledger_id]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["restored"], result["verification"]) == (True, "mismatch")
    assert "deep/payload" in result["mismatches"] and (held.original / "run.sh").exists()
    assert box.entries()[held.ledger_id].state == "restored"


def test_purge_kept_ambiguous_removed_by_hand_is_reconciled_missing(box, monkeypatch):
    held = _interrupt_purge(box, monkeypatch, _partial_reap)
    box.run(apply=True)
    assert box.entries()[held.ledger_id].state == "purge_kept_ambiguous"
    shutil.rmtree(held.location)
    report = box.run(apply=True)
    assert report["quarantine_kept_ambiguous_entries"] == 0 and report["errors"] == 0
    last = box.records()[-1]
    assert (last["ledger_id"], last["event"], last["outcome"]) == (held.ledger_id, "reconciled", "missing")


@pytest.mark.parametrize("rewrite", [False, True])
def test_restore_of_unhashed_files_is_reported_unverified(box, capsys, rewrite):
    entry = box.tree()
    box.run(apply=True, digest_limit=4096)
    held = only(box.entries())
    assert held.intent["digest_skipped_files"] == 1
    payload = held.location / "deep" / "payload"
    if rewrite:
        # Same size, mtime put back: size and mtime cannot tell, so the result must not claim the bytes.
        info = payload.stat()
        payload.write_bytes(os.urandom(8192))
        os.utime(payload, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert sweep.main(["restore", held.ledger_id]) == 3
    result = json.loads(capsys.readouterr().out)
    expected = {
        "restored": True,
        "verified": False,
        "verification": "unverified_digest_skipped",
        "mismatch_count": 0,
        "digest_unverified_count": 1,
        "digest_unverified": ["deep/payload"],
    }
    assert result | expected == result and (entry / "deep" / "payload").exists()
    record = box.records()[-1]
    del expected["restored"]
    assert record["event"] == "restored" and record | expected == record


def test_purge_accepts_unhashed_files_by_size_mtime_and_ctime(box):
    box.tree()
    box.run(apply=True, digest_limit=4096)
    held = only(box.entries())
    box.at(8)
    assert box.run(apply=True, digest_limit=4096)["purged_entries"] == 1 and not held.location.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_mode_000_owner_file_quarantines_and_purges_with_unverified_restore(box, capsys, monkeypatch):
    """Defect class: owner-owned mode-000 regular file inside settled recorded task scratch passes dry-run tree_facts but fails apply build_manifest as manifest_unknown."""
    entry = box.tree("settled-with-mode-000")
    closed = entry / "deep" / "closed.db"
    closed.write_bytes(b"sqlite-fixture" * 64)
    os.utime(closed, (OLD, OLD))
    os.chmod(closed, 0)
    os.utime(entry / "deep", (OLD, OLD))
    os.utime(entry, (OLD, OLD))
    entry_info = entry.lstat()
    (box.tasks / f"{entry.name}.json").write_text(
        json.dumps(
            {
                "task_id": entry.name,
                "status": "done",
                "finished_at": "2020-01-01T00:00:00Z",
                "task_scratch": {"path": str(entry), "dev": entry_info.st_dev, "ino": entry_info.st_ino},
            }
        )
    )

    unattributed = box.tree("unattributed-with-mode-000")
    unattr_closed = unattributed / "deep" / "closed.db"
    unattr_closed.write_bytes(b"unattributed" * 32)
    os.utime(unattr_closed, (OLD, OLD))
    os.chmod(unattr_closed, 0)
    os.utime(unattributed / "deep", (OLD, OLD))
    os.utime(unattributed, (OLD, OLD))

    top_unreadable = box.root / "top-mode-000.bin"
    top_unreadable.write_bytes(b"secret")
    os.utime(top_unreadable, (OLD, OLD))
    os.chmod(top_unreadable, 0)

    unreadable_dir_entry = box.tree("with-mode-000-dir")
    locked_dir = unreadable_dir_entry / "deep" / "locked"
    locked_dir.mkdir()
    os.utime(locked_dir, (OLD, OLD))
    os.chmod(locked_dir, 0)
    os.utime(unreadable_dir_entry / "deep", (OLD, OLD))
    os.utime(unreadable_dir_entry, (OLD, OLD))

    try:
        # Fail-closed controls on build_manifest directly: default False, top-level file, and mode-000 directory.
        with pytest.raises(PermissionError):
            ledger_mod.build_manifest(entry)
        with pytest.raises(PermissionError):
            ledger_mod.build_manifest(top_unreadable, allow_unreadable_owner_files=True)
        with pytest.raises(PermissionError):
            ledger_mod.build_manifest(unreadable_dir_entry, allow_unreadable_owner_files=True)

        # Unattributed scratch with a mode-000 file remains fail-closed (manifest_unknown).
        unattr_applied = box.run(apply=True)
        unattr_rows = {row["name"]: row for row in unattr_applied["rows"]}
        assert unattr_rows[unattributed.name]["decision"] == "preserve"
        assert unattr_rows[unattributed.name]["reason"] == "manifest_unknown"
        assert unattr_rows[top_unreadable.name]["decision"] == "preserve"
        assert unattr_rows[unreadable_dir_entry.name]["decision"] == "preserve"
        assert unattributed.exists() and top_unreadable.exists() and unreadable_dir_entry.exists()
        # The settled recorded task scratch quarantined cleanly in the same sweep; restore and test settled_task_only too.
        assert unattr_rows[entry.name]["decision"] == "quarantined"
        assert unattr_applied["quarantined_entries"] == 1 and not entry.exists()

        held = only(box.entries())
        assert held.intent["recorded_task_scratch"] is True
        assert held.intent["digest_skipped_files"] == 1
        manifest = {item["path"]: item for item in held.intent["manifest"]}
        assert manifest["deep/closed.db"]["digest_skipped_unreadable"] is True
        assert "sha256" not in manifest["deep/closed.db"]
        assert manifest["deep/closed.db"]["mode"] == 0

        # Restore reports exit 3 (unverified_digest_skipped), never falsely byte-verified.
        assert sweep.main(["restore", held.ledger_id]) == 3
        restored = json.loads(capsys.readouterr().out)
        assert restored["restored"] is True
        assert restored["verified"] is False
        assert restored["verification"] == "unverified_digest_skipped"
        assert restored["digest_unverified"] == ["deep/closed.db"]
        assert (entry / "deep" / "closed.db").lstat().st_mode & 0o777 == 0

        # Fail-closed controls on build_manifest(..., allow_unreadable_owner_files=True):
        # foreign owner, owner-readable PermissionError, and ctime change across denied read.
        real_geteuid = os.geteuid
        monkeypatch.setattr(os, "geteuid", lambda: real_geteuid() + 1)
        with pytest.raises(PermissionError):
            ledger_mod.build_manifest(entry, allow_unreadable_owner_files=True)
        monkeypatch.setattr(os, "geteuid", real_geteuid)

        real_read_digest = ledger_mod._read_digest

        def deny_readable(node, info):
            if node.name == "payload":
                raise PermissionError(errno.EACCES, "simulated ACL denial", str(node))
            return real_read_digest(node, info)

        monkeypatch.setattr(ledger_mod, "_read_digest", deny_readable)
        with pytest.raises(PermissionError):
            ledger_mod.build_manifest(entry, allow_unreadable_owner_files=True)

        real_lstat = Path.lstat
        closed_lstats = 0

        def bump_ctime_on_recheck(self):
            nonlocal closed_lstats
            info = real_lstat(self)
            if self.name == "closed.db":
                closed_lstats += 1
                if closed_lstats >= 2:
                    return SimpleNamespace(
                        st_dev=info.st_dev,
                        st_ino=info.st_ino,
                        st_mode=info.st_mode,
                        st_uid=info.st_uid,
                        st_size=info.st_size,
                        st_mtime_ns=info.st_mtime_ns,
                        st_ctime_ns=info.st_ctime_ns + 1,
                    )
            return info

        monkeypatch.setattr(ledger_mod, "_read_digest", real_read_digest)
        monkeypatch.setattr(Path, "lstat", bump_ctime_on_recheck)
        with pytest.raises(PermissionError):
            ledger_mod.build_manifest(entry, allow_unreadable_owner_files=True)
        monkeypatch.setattr(Path, "lstat", real_lstat)

        # Re-quarantine via --settled-task-only; verify dry-run -> apply -> ctime-race refusal -> clean purge.
        dry = box.run(scratch=None, settled_task_only=True)
        dry_rows = {row["name"]: row for row in dry["rows"]}
        assert dry_rows[entry.name]["decision"] == "would_reap"
        assert dry_rows[unattributed.name]["reason"] == "unattributed"

        re_applied = box.run(scratch=None, settled_task_only=True, apply=True)
        assert re_applied["errors"] == 0 and re_applied["quarantined_entries"] == 1
        active = [e for e in box.entries().values() if e.state == "quarantined"]
        assert len(active) == 1

        # Normal purge checks ctime inside build_manifest: an unreadable file whose ctime advances past
        # confirmed after tree_facts() must refuse purge as purge_recent_write.
        box.at(8)
        real_build_manifest = sweep.build_manifest

        def late_ctime_manifest(*args, **kwargs):
            result = real_build_manifest(*args, **kwargs)
            for node in result["manifest"]:
                if node["path"] == "deep/closed.db":
                    node["ctime_ns"] = int((active[0].confirmed_at + 60) * 1e9)
            return result

        monkeypatch.setattr(sweep, "build_manifest", late_ctime_manifest)
        refused = box.run(scratch=None, settled_task_only=True, apply=True)
        refused_row = next(r for r in refused["rows"] if r.get("ledger_id") == active[0].ledger_id)
        assert (refused_row["decision"], refused_row["reason"]) == ("preserve", "purge_recent_write")
        assert active[0].location.is_dir()
        monkeypatch.setattr(sweep, "build_manifest", real_build_manifest)

        purged = box.run(scratch=None, settled_task_only=True, apply=True)
        assert purged["errors"] == 0
        assert purged["purged_entries"] == 1
        assert not active[0].location.exists()
    finally:
        for p, mode in ((closed, 0o600), (unattr_closed, 0o600), (top_unreadable, 0o600), (locked_dir, 0o700)):
            if os.path.lexists(p):
                os.chmod(p, mode)
        for held_entry in box.entries().values():
            q_closed = held_entry.location / "deep" / "closed.db"
            if os.path.lexists(q_closed):
                os.chmod(q_closed, 0o600)


@pytest.fixture
def syncs(monkeypatch):
    """Every ``fsync`` target in call order, with ``rename`` and ``reap`` markers between them."""
    seen: list[str] = []
    real_fsync, real_rename, real_reap = os.fsync, sweep.rename_noreplace, sweep.reap_attributed_temp

    def fsync(fd):
        seen.append(os.readlink(f"/proc/self/fd/{fd}"))
        real_fsync(fd)

    def rename(*args):
        real_rename(*args)
        seen.append("rename")

    def reap(*args, **kwargs):
        real_reap(*args, **kwargs)
        seen.append("reap")

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(sweep, "rename_noreplace", rename)
    monkeypatch.setattr(sweep, "reap_attributed_temp", reap)
    return seen


def state_chain(state: Path) -> list[str]:
    """The ledger directory, then every directory holding an entry this user may have created, bottom up."""
    chain = [state]
    while chain[-1] != chain[-1].parent and chain[-1].lstat().st_uid == os.getuid():
        if chain[-1].lstat().st_dev != chain[-1].parent.lstat().st_dev:
            break
        chain.append(chain[-1].parent)
    return [str(path) for path in chain]


def test_new_state_directories_are_synced_into_their_parents(tmp_path, syncs):
    state = tmp_path / "a" / "b" / "c"
    ledger_mod.Ledger(state).append({"event": "quarantine", "ledger_id": "x"})
    chain = state_chain(state)
    assert chain[:4] == [str(state), str(tmp_path / "a" / "b"), str(tmp_path / "a"), str(tmp_path)]
    assert syncs == [*chain, str(state / "ledger.jsonl"), str(state)]
    assert os.stat(state).st_mode & 0o777 == 0o700


def test_failed_ancestor_sync_is_rerun_before_the_next_record(tmp_path, syncs, monkeypatch):
    """A creation whose parent sync failed exists but may not be durable; the next ledger re-syncs it first."""
    state = tmp_path / "a" / "b" / "c"
    real_sync = ledger_mod.sync_directory

    def failing(directory):
        if directory == tmp_path / "a":
            raise ledger_mod.DurabilityError("directory sync failed: Input/output error")
        real_sync(directory)

    monkeypatch.setattr(ledger_mod, "sync_directory", failing)
    with pytest.raises(ledger_mod.DurabilityError):
        ledger_mod.Ledger(state).append({"event": "quarantine", "ledger_id": "x"})
    # "b" was created, but the sync that makes it durable in "a" failed.
    assert (tmp_path / "a" / "b").is_dir() and not (state / "ledger.jsonl").exists()
    monkeypatch.setattr(ledger_mod, "sync_directory", real_sync)
    syncs.clear()
    ledger_mod.Ledger(state).append({"event": "quarantine", "ledger_id": "x"})
    assert syncs == [*state_chain(state), str(state / "ledger.jsonl"), str(state)]
    assert str(tmp_path / "a") in syncs[: syncs.index(str(state / "ledger.jsonl"))]


def test_quarantine_creation_and_renames_are_synced_before_they_are_recorded(
    box, syncs, isolated_state_home, monkeypatch
):
    box.tree()
    box.tree("second")
    real_problem = sweep.quarantined_problem
    monkeypatch.setattr(
        sweep,
        "quarantined_problem",
        lambda path, *a: "quarantine_write" if path.name == "second" else real_problem(path, *a),
    )
    box.run(apply=True)
    held = next(e for e in box.entries().values() if e.state == "quarantined")
    root, quarantine, ledger = str(box.root), str(held.location.parent), str(box.state / "ledger.jsonl")
    chain = state_chain(box.state)
    assert chain[1:3] == [str(isolated_state_home / "learn-ukrainian"), str(isolated_state_home)]
    assert syncs == [
        *chain,  # the ledger directory and the parents of the ones created
        root,  # quarantine directory created
        ledger,  # "quarantine" record (creates the ledger file)
        str(box.state),
        "rename",  # into quarantine
        root,
        quarantine,
        ledger,  # "quarantine" record of "second", moved in the same batch
        "rename",
        root,
        quarantine,
        ledger,  # "quarantined"
        "rename",  # the re-check of "second" found something: back out
        quarantine,
        root,
        ledger,  # "returned"
    ]


def test_restore_and_purge_are_synced_before_they_are_recorded(box, syncs, capsys):
    box.tree()
    box.tree("second")
    box.run(apply=True)
    first, _second = sorted(box.entries().values(), key=lambda e: e.original.name)
    ledger, root, quarantine = str(box.state / "ledger.jsonl"), str(box.root), str(first.location.parent)
    chain = state_chain(box.state)
    syncs.clear()
    assert sweep.main(["restore", first.ledger_id]) == 0
    capsys.readouterr()
    assert syncs == [*chain, ledger, "rename", quarantine, root, ledger]
    syncs.clear()
    box.at(8)
    assert box.run(apply=True)["purged_entries"] == 1
    # The restored entry is a candidate again and is quarantined afresh after the purge.
    assert syncs[: len(chain) + 4] == [*chain, ledger, "reap", quarantine, ledger]


def test_interrupted_restore_is_resynced_before_reconciliation_confirms_it(box, syncs, monkeypatch, capsys):
    """The review probe: the restore's destination sync fails, so reconciliation must re-run both syncs first."""
    box.tree()
    box.run(apply=True)
    held = only(box.entries())
    ledger, root, quarantine = str(box.state / "ledger.jsonl"), str(box.root), str(held.location.parent)
    real_sync = sweep.sync_directory

    def failing(directory):
        if isinstance(directory, int) and os.readlink(f"/proc/self/fd/{directory}") == root:
            raise ledger_mod.DurabilityError("directory sync failed: Input/output error")
        real_sync(directory)

    monkeypatch.setattr(sweep, "sync_directory", failing)
    assert sweep.main(["restore", held.ledger_id]) == 1
    assert "not durable" in capsys.readouterr().err
    assert box.entries()[held.ledger_id].state == "restoring" and held.original.exists()
    monkeypatch.setattr(sweep, "sync_directory", real_sync)
    chain = state_chain(box.state)
    syncs.clear()
    box.run(apply=True)
    assert syncs[: len(chain) + 3] == [*chain, quarantine, root, ledger]
    restored = [r for r in box.records() if r["ledger_id"] == held.ledger_id][-1]
    assert (restored["event"], restored["reconciled"], restored["verified"]) == ("restored", True, True)


@pytest.mark.parametrize("step", ["quarantine", "purge"])
def test_interrupted_step_is_resynced_before_reconciliation_confirms_it(box, syncs, monkeypatch, step):
    """A quarantine rename or a purge whose sync failed: both directories are synced again before the record."""
    box.tree()
    real_sync = sweep.sync_directory
    if step == "purge":
        box.run(apply=True)
        box.at(8)

    def failing(directory):
        target = os.readlink(f"/proc/self/fd/{directory}") if isinstance(directory, int) else str(directory)
        if Path(target).name.startswith(sweep.QUARANTINE_PREFIX):
            raise ledger_mod.DurabilityError("directory sync failed: Input/output error")
        real_sync(directory)

    monkeypatch.setattr(sweep, "sync_directory", failing)
    with pytest.raises(ledger_mod.DurabilityError):
        box.run(apply=True)
    held = only(box.entries())
    assert held.state == ("pending" if step == "quarantine" else "purging")
    quarantine, root = str(held.location.parent), str(box.root)
    monkeypatch.setattr(sweep, "sync_directory", real_sync)
    chain = state_chain(box.state)
    syncs.clear()
    box.run(apply=True)
    expected = "returned" if step == "quarantine" else "purged"
    last = [r for r in box.records() if r["ledger_id"] == held.ledger_id][-1]
    assert (last["event"], last["outcome"]) == ("reconciled", expected)
    assert syncs[: len(chain) + 2] == [*chain, quarantine, root]


def test_failed_sync_after_rename_stops_the_run_unconfirmed(box, monkeypatch, capsys):
    entry = box.tree()
    real_sync = sweep.sync_directory

    def failing(directory):
        if isinstance(directory, int) and os.readlink(f"/proc/self/fd/{directory}").startswith(
            str(box.root / sweep.QUARANTINE_PREFIX)
        ):
            raise ledger_mod.DurabilityError("directory sync failed: Input/output error")
        real_sync(directory)

    monkeypatch.setattr(sweep, "sync_directory", failing)
    argv = ["--temp-root", str(box.root), "--task-root", str(box.tasks), "--unattributed-scratch", "--apply"]
    assert sweep.main(argv) == 1
    assert "run stopped" in capsys.readouterr().err
    assert only(box.entries()).state == "pending" and not entry.exists()
    pending = only(box.entries())
    monkeypatch.setattr(sweep, "sync_directory", real_sync)
    box.run(apply=True)
    last = [r for r in box.records() if r["ledger_id"] == pending.ledger_id][-1]
    assert (last["event"], last["outcome"]) == ("reconciled", "returned")


def test_ledger_is_append_only(box, capsys):
    box.tree()
    box.tree("second")
    path = box.state / "ledger.jsonl"
    box.run(apply=True)
    history = [path.read_bytes()]
    first, second = sorted(box.entries().values(), key=lambda e: e.original.name)
    assert sweep.main(["restore", first.ledger_id]) == 0
    capsys.readouterr()
    history.append(path.read_bytes())
    # A torn record from a crash is closed off, never merged with the next one or rewritten.
    with path.open("ab") as handle:
        handle.write(b'{"event":"quar')
    history.append(path.read_bytes())
    box.at(8)
    report = box.run(apply=True)
    history.append(path.read_bytes())
    assert report["ledger_malformed_lines"] == 1 and report["purged_entries"] == 1
    for earlier, later in itertools.pairwise(history):
        assert later.startswith(earlier) and len(later) > len(earlier)
    lines = history[-1].decode().splitlines()
    assert lines.count('{"event":"quar') == 1
    assert all(json.loads(line)["schema"] == ledger_mod.SCHEMA for line in lines if line != '{"event":"quar')
    assert box.entries()[second.ledger_id].state == "purged"
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_ledger_survives_the_temp_root_being_cleaned(box, capsys):
    entry = box.tree()
    box.run(apply=True)
    held = only(box.entries())
    shutil.rmtree(box.root)
    box.root.mkdir()
    assert sweep.main(["quarantine", "--json"]) == 0
    [listed] = json.loads(capsys.readouterr().out)
    assert (listed["ledger_id"], listed["present"]) == (held.ledger_id, False)
    report = box.run(apply=True)
    assert next(r for r in report["rows"] if r.get("ledger_id") == held.ledger_id)["reason"] == "ledger_missing"
    assert sweep.main(["ledger", "--path", entry.name, "--json"]) == 0
    events = [(r["event"], r.get("outcome")) for r in json.loads(capsys.readouterr().out)]
    assert events == [("quarantine", None), ("quarantined", None), ("reconciled", "missing")]


def test_ledger_failure_moves_nothing(box, monkeypatch, capsys):
    entry = box.tree()

    def refuse(self, record):
        raise ledger_mod.LedgerError("ledger write failed: fixture")

    monkeypatch.setattr(ledger_mod.Ledger, "append", refuse)
    argv = ["--temp-root", str(box.root), "--task-root", str(box.tasks), "--unattributed-scratch", "--apply"]
    assert sweep.main(argv) == 1
    assert "run stopped" in capsys.readouterr().err
    assert entry.is_dir() and not any((q / entry.name).exists() for q in quarantines(box.root))


def test_state_dir_must_be_outside_temp_root_and_repository(box):
    with pytest.raises(ledger_mod.LedgerError):
        box.run(apply=True, state_dir=box.root / "ledger")
    with pytest.raises(ledger_mod.LedgerError):
        box.run(state_dir=box.tmp / "state")
    assert not (box.root / "ledger").exists()


def test_ledger_and_quarantine_listings(box, capsys):
    entry = box.tree()
    box.tree("other-scratch")
    report = box.run(apply=True)
    held = {e.original.name: e for e in box.entries().values()}
    assert sweep.main(["ledger", "--path", entry.name, "--json"]) == 0
    records = json.loads(capsys.readouterr().out)
    assert {r["ledger_id"] for r in records} == {held[entry.name].ledger_id} and "manifest" not in records[0]
    assert sweep.main(["ledger", "--ledger-id", held[entry.name].ledger_id, "--manifest", "--json"]) == 0
    assert "manifest" in json.loads(capsys.readouterr().out)[0]
    assert sweep.main(["ledger", "--run-id", report["run_id"], "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 4
    assert sweep.main(["ledger", "--run-id", "another-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    day = held[entry.name].intent["at"][:10]
    assert sweep.main(["ledger", "--since", day, "--until", day, "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 4
    assert sweep.main(["ledger", "--until", day + "T00:00:00Z", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert sweep.main(["ledger"]) == 0
    table = capsys.readouterr().out
    assert table.startswith("| at | event | ledger_id |") and table.count("quarantined") == 2
    assert sweep.main(["quarantine"]) == 0
    listing = capsys.readouterr().out
    assert held[entry.name].ledger_id in listing and "| quarantined |" in listing
    with pytest.raises(SystemExit) as exc:
        sweep.main(["ledger", "--since", "yesterday"])
    assert exc.value.code == 2


def test_dry_run_summary_reports_ledger_location_and_quarantine_counts(box, capsys):
    box.tree()
    box.run(apply=True)
    box.tree("newer-scratch")
    argv = ["--temp-root", str(box.root), "--task-root", str(box.tasks), "--unattributed-scratch", "--summary"]
    box.at(8)
    assert sweep.main(argv) == 0
    out = capsys.readouterr().out
    summary = json.loads(out)
    assert summary["ledger_path"].endswith("learn-ukrainian/tmp-sweep/ledger.jsonl")
    assert (summary["quarantine_held_entries"], summary["purgeable_entries"], summary["purged_entries"]) == (1, 1, 0)
    assert summary["by_decision"] == {"would_purge": 1, "would_reap": 1}
    assert "hand-made-scratch" not in out and "newer-scratch" not in out


def test_cli_help_documents_subcommands(capsys):
    for argv in (["--help"], ["ledger", "--help"], ["quarantine", "--help"], ["restore", "--help"]):
        with pytest.raises(SystemExit) as exc:
            sweep.main(argv)
        assert exc.value.code == 0
        text = capsys.readouterr().out
        assert "Example" in text and "Exit codes" in text and "Related:" in text and "Use " in text


def test_sweep_decodes_unchanged_ledger_prefix_once_but_observes_rewrites(box, monkeypatch):
    box.tree()
    assert box.run(apply=True)["quarantined_entries"] == 1
    box.at(8)
    loads = ledger_mod.json_depth.loads
    decoded = []

    def observe(line, **kwargs):
        row = loads(line, **kwargs)
        if isinstance(row, dict) and "ledger_id" in row:
            decoded.append(row["event"])
        return row

    monkeypatch.setattr(ledger_mod.json_depth, "loads", observe)
    assert box.run(apply=True)["purged_entries"] == 1
    assert decoded == [row["event"] for row in box.records()]
    ledger = ledger_mod.Ledger(box.state, prefix=ledger_mod.LedgerPrefix())
    original = ledger.path.read_bytes()
    assert ledger.read() == (box.records(), 0)
    rewritten = original.replace(b'"purged"', b'"failed"')
    assert rewritten != original
    ledger.path.write_bytes(rewritten)
    assert ledger.read()[0][-1]["event"] == "failed"
    ledger.path.write_bytes(original[:-4])
    assert ledger.read()[1] == 1
    ledger.path.write_bytes(original)
    assert ledger.read() == (box.records(), 0)


def test_sweep_limits_decode_size_and_replays_every_manifest_node(tmp_path, monkeypatch):
    writer = ledger_mod.Ledger(tmp_path)
    nodes = [
        {"path": f'{i}/"name\\\u2028', "mtime_ns": i, "size": 1, "type": "file", "sha256": "a" * 64}
        for i in range(5000)
    ]
    writer.append({"event": "quarantine", "ledger_id": "large", "manifest": nodes, "newest_ctime": "old"})
    writer.append({"event": "quarantined", "ledger_id": "large"})
    reader = ledger_mod.Ledger(tmp_path, prefix=ledger_mod.LedgerPrefix())
    decode = ledger_mod.json_depth.loads
    sizes = []

    def observe(data, **options):
        sizes.append(len(data))
        return decode(data, **options)

    monkeypatch.setattr(ledger_mod.json_depth, "loads", observe)
    entries, malformed = reader.entries()
    assert not malformed
    held = entries["large"]
    assert held.state == "quarantined"
    for _ in range(2):  # screening and the final check both need the full manifest
        assert list(held.intent["manifest"]) == nodes
    assert max(sizes) < 128 * 1024

    raw = writer.path.read_bytes()
    writer.path.write_bytes(raw.replace(b'"size":1', b'"size":2'))
    assert list(reader.entries()[0]["large"].intent["manifest"])[-1]["size"] == 2
    writer.path.write_bytes(raw.replace(b'"size":1', b'"size":?', 1))
    assert reader.entries() == ({}, 2)
    writer.path.write_bytes(raw)
    assert reader.read() == ([json.loads(line) for line in raw.split(b"\n") if line], 0)


def test_scheduled_preview_reads_quiet_ledger_once_and_rejects_rewritten_history(tmp_path, monkeypatch, capsys):
    writer = ledger_mod.Ledger(tmp_path)
    writer.append({"event": "quarantine", "ledger_id": "first"})
    monkeypatch.setattr(sweep, "default_state_dir", lambda: tmp_path)
    raw = writer.path.read_bytes()
    original_sha = ledger_mod.hashlib.sha256
    hashed = []

    class Observe:
        def __init__(self):
            self.hasher = original_sha()

        def update(self, block):
            hashed.append(len(block))
            self.hasher.update(block)

        def digest(self):
            return self.hasher.digest()

    monkeypatch.setattr(ledger_mod, "hashlib", SimpleNamespace(sha256=Observe))
    seen = []

    def preview(part, **kwargs):
        reader = ledger_mod.Ledger(tmp_path, prefix=kwargs["_prefix"])
        if part == "batch-scratch":
            writer.path.write_bytes(raw.replace(b"first", b"other"))
        seen.append((list(reader.entries()[0]), sum(hashed)))
        return {"errors": 0, "task_inventory_complete": True, "process_probe_complete": True}

    monkeypatch.setattr(sweep, "_scheduled_summary", preview)
    assert sweep.main(["scheduled", "--worker-scratch-hours", "23"]) == 0
    assert [ids for ids, _ in seen] == [["first"], ["first"], ["other"]]
    assert seen[0][1] == seen[1][1] == len(raw)
    seen.clear()
    writer.path.write_bytes(raw)
    assert sweep.main(["scheduled", "--worker-scratch-hours", "23", "--apply"]) == 0
    assert seen[1][1] - seen[0][1] == len(raw)
    assert seen[2][0] == ["other"]


@pytest.fixture
def tmpfs(box, monkeypatch):
    box.disk = box.tmp / "disk"
    box.disk.mkdir()
    monkeypatch.setattr(sweep, "_VAR_TMP", box.disk)
    monkeypatch.setattr(sweep.topology, "_fs_type_for_path", lambda path: "tmpfs" if path == box.root else "ext4")
    usage = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(path)._replace(free=usage(path).total // 2))
    box.ledger = ledger_mod.Ledger(box.state)
    return box


def test_tmpfs_copy_round_trip_and_worker_pass(tmpfs):
    """Catch the worker sweep stealing disk holds or restore losing bytes, hard links or extended attributes."""
    path = tmpfs.tree()
    os.link(path / "run.sh", path / "second")
    os.setxattr(path / "run.sh", "user.test", b"saved")
    before = snapshot(path)
    preview = tmpfs.run()
    assert preview["bytes_to_disk"] > 0 and not list(tmpfs.disk.iterdir())
    assert preview["projected_free_bytes"] == preview["free_bytes"] + preview["bytes_to_disk"]
    result = tmpfs.run(apply=True)
    entry = only(tmpfs.entries())
    assert result["bytes_to_disk"] == preview["bytes_to_disk"]
    assert entry.location.is_relative_to(tmpfs.disk) and not quarantines(tmpfs.root)
    sweep.sweep(temp_root=tmpfs.disk, task_root=tmpfs.tasks, repo_root=tmpfs.tmp, settled_task_only=True, apply=True)
    assert snapshot(entry.location) == before
    path.mkdir()
    assert not sweep.restore(tmpfs.ledger, entry.ledger_id)["restored"]
    path.rmdir()
    assert sweep.restore(tmpfs.ledger, entry.ledger_id)["verified"]
    assert snapshot(path) == before
    assert (path / "second").samefile(path / "run.sh")
    assert os.getxattr(path / "second", "user.test") == b"saved"
    assert not list(tmpfs.disk.iterdir())


def test_tmpfs_legacy_quarantine_moves_without_resetting_expiry(tmpfs, monkeypatch):
    tmpfs.tree()
    with monkeypatch.context() as old:
        old.setattr(sweep.topology, "_fs_type_for_path", lambda path: "ext4")
        tmpfs.run(apply=True)
    prior = only(tmpfs.entries())
    tmpfs.at(0.75)
    assert tmpfs.run()["bytes_to_disk"] == prior.intent["allocated_bytes"]
    assert prior.location.exists()
    tmpfs.run(apply=True)
    current = only(tmpfs.entries())
    assert current.location.is_relative_to(tmpfs.disk) and not prior.location.exists()
    row, = sweep.quarantine_rows(tmpfs.ledger, now=sweep.time.time(), quarantine_s=None)
    assert row["present"] and sweep.parse_iso(row["purge_after"]) == prior.quarantined_at + DAY
    tmpfs.at(1.1)
    assert tmpfs.run(quarantine_s=7 * DAY)["purgeable_entries"] == 0
    assert tmpfs.run(apply=True)["purged_entries"] == 1
    assert not current.location.exists()


@pytest.mark.parametrize("fault", ["low", "full", "source", "copy"])
def test_tmpfs_copy_refusal_leaves_source(tmpfs, monkeypatch, fault):
    path = tmpfs.tree()
    payload = path / "deep" / "payload"
    expected = payload.read_bytes()
    if fault == "low":
        usage = shutil.disk_usage(tmpfs.disk)
        monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=usage.total * 14 // 100))
    else:
        run = subprocess.run

        def inject(args, **kwargs):
            if args[0] != "cp":
                return run(args, **kwargs)
            done = run(args, **kwargs)
            if fault == "full":
                raise OSError(errno.ENOSPC, "full")
            target = Path(args[-2 if fault == "source" else -1]) / "deep" / "payload"
            stamp = target.stat().st_mtime_ns
            target.write_bytes(b"X" * len(expected))
            os.utime(target, ns=(stamp, stamp))
            return done

        monkeypatch.setattr(subprocess, "run", inject)
    result = tmpfs.run(apply=True, digest_limit=1)
    assert payload.read_bytes() == (b"X" * len(expected) if fault == "source" else expected)
    assert result["rows"][0]["decision"] == "preserve" and not list(tmpfs.disk.iterdir())
    assert result["rows"][0]["reason"] == ("disk_space_low" if fault in {"low", "full"} else "copy_failed")


@pytest.mark.parametrize("point", ["copy", "copied", "removed", "restore", "restore_ready", "published", "returned"])
def test_tmpfs_interrupted_copy_keeps_a_recoverable_tree(tmpfs, monkeypatch, point):
    path = tmpfs.tree()
    before = snapshot(path)
    restoring = point in {"restore", "restore_ready", "published", "returned"}
    if restoring:
        tmpfs.run(apply=True)
        assert only(tmpfs.entries()).location.is_relative_to(tmpfs.disk)
    append, reap, rename = ledger_mod.Ledger.append, sweep.reap_attributed_temp, sweep._rename_path

    class Crash(BaseException):
        pass

    def stop_after_record(self, record):
        value = append(self, record)
        if record["event"] == point:
            raise Crash
        return value

    def stop_after_removal(*args, **kwargs):
        reap(*args, **kwargs)
        if point in {"removed", "returned"}:
            raise Crash

    def stop_after_publish(*args):
        rename(*args)
        if point == "published":
            raise Crash

    with monkeypatch.context() as interrupt:
        interrupt.setattr(ledger_mod.Ledger, "append", stop_after_record)
        interrupt.setattr(sweep, "reap_attributed_temp", stop_after_removal)
        interrupt.setattr(sweep, "_rename_path", stop_after_publish)
        if restoring:
            ledger_id = only(tmpfs.entries()).ledger_id
            with pytest.raises(Crash):
                sweep.restore(tmpfs.ledger, ledger_id)
        else:
            with pytest.raises(Crash):
                tmpfs.run(apply=True)
    tmpfs.run(apply=True, scratch=None)
    entry = only(tmpfs.entries())
    if not path.exists():
        assert entry.location.is_relative_to(tmpfs.disk)
        assert sweep.restore(tmpfs.ledger, entry.ledger_id)["verified"]
    assert snapshot(path) == before
    assert only(tmpfs.entries()).state == "restored"
    assert not list(tmpfs.disk.iterdir()) and list(tmpfs.root.iterdir()) == [path]


def test_tmpfs_interrupted_source_removal_still_restores_complete_copy(tmpfs, monkeypatch):
    path = tmpfs.tree()
    before = snapshot(path)

    def interrupted(source, **kwargs):
        (source / "run.sh").unlink()
        raise OSError(errno.EIO, "interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(sweep, "reap_attributed_temp", interrupted)
        assert tmpfs.run(apply=True)["errors"]
    tmpfs.run(apply=True, scratch=None)
    entry = only(tmpfs.entries())
    assert entry.location.is_relative_to(tmpfs.disk) and not path.exists()
    assert sweep.restore(tmpfs.ledger, entry.ledger_id)["verified"]
    assert snapshot(path) == before


def test_tmpfs_collected_hold_moves_and_remains_protected(tmpfs, monkeypatch):
    path = tmpfs.tree()
    with monkeypatch.context() as old:
        old.setattr(sweep.topology, "_fs_type_for_path", lambda path: "ext4")
        tmpfs.run(apply=True)
    monkeypatch.setattr(sweep, "collected_files", lambda location: 1)
    tmpfs.at(2)
    result = tmpfs.run(apply=True)
    entry = only(tmpfs.entries())
    assert result["purged_entries"] == 0 and entry.location.is_relative_to(tmpfs.disk)
    assert tmpfs.run(apply=True)["rows"][0]["reason"] == "purge_collected_files"
    assert sweep.restore(tmpfs.ledger, entry.ledger_id)["verified"]
    assert (path / "deep" / "payload").exists()


def test_tmpfs_external_link_does_not_trigger_repeated_copy_and_ledger_growth(tmpfs):
    path = tmpfs.tree()
    outside = tmpfs.tmp / "outside"
    os.link(path / "run.sh", outside)
    assert tmpfs.run()["bytes_to_disk"] == 0
    assert tmpfs.run(apply=True)["rows"][0]["decision"] == "preserve"
    assert not tmpfs.entries() and outside.samefile(path / "run.sh")
    outside.unlink()
    assert tmpfs.run(apply=True)["bytes_to_disk"] > 0


def test_compaction_shortens_terminal_entries_and_preserves_held_restore(box, capsys, monkeypatch):
    """Defect class: compaction drops held-entry manifests, breaks restore, or hides compacted entries from readers."""
    held_path = box.tree("held-keep")
    purged_path = box.tree("purged-done")
    restored_path = box.tree("restored-done")
    returned_path = box.tree("returned-done")
    held_before = snapshot(held_path)
    real_problem = sweep.quarantined_problem
    monkeypatch.setattr(
        sweep,
        "quarantined_problem",
        lambda path, *a: "quarantine_write" if path.name == returned_path.name else real_problem(path, *a),
    )
    box.run(apply=True)
    monkeypatch.setattr(sweep, "quarantined_problem", real_problem)
    by_name = {e.original.name: e for e in box.entries().values()}
    assert sweep.main(["restore", by_name[restored_path.name].ledger_id]) == 0
    capsys.readouterr()
    shutil.rmtree(restored_path)
    shutil.rmtree(returned_path)
    # Age only purged-done past the window while keeping held-keep inside the window.
    box.at(8)
    raw_lines = (box.state / "ledger.jsonl").read_bytes().splitlines(keepends=True)
    held_id = by_name[held_path.name].ledger_id
    purged_id = by_name[purged_path.name].ledger_id
    restored_id = by_name[restored_path.name].ledger_id
    returned_id = by_name[returned_path.name].ledger_id
    # Give held-keep a newer quarantine timestamp so purge leaves it held.
    patched = []
    for raw in raw_lines:
        rec = json.loads(raw)
        if rec["ledger_id"] == held_id and rec["event"] == "quarantine":
            rec["at"] = ledger_mod.utc_iso(sweep.time.time() - DAY)
            patched.append((json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode())
        else:
            patched.append(raw)
    (box.state / "ledger.jsonl").write_bytes(b"".join(patched))
    assert box.run(apply=True)["purged_entries"] == 1
    before_raw = (box.state / "ledger.jsonl").read_bytes().splitlines(keepends=True)
    held_raw_before = [ln for ln in before_raw if json.loads(ln)["ledger_id"] == held_id]

    ledger = ledger_mod.Ledger(box.state, prefix=ledger_mod.LedgerPrefix())
    result = ledger.compact(min_reclaim_bytes=0)
    assert result.compacted and result.compacted_entries == 3 and result.kept_entries == 1
    assert result.bytes_after < result.bytes_before and result.damaged_lines == ()
    assert ledger.compact(min_reclaim_bytes=0).compacted is False  # idempotent on second run

    after_raw = (box.state / "ledger.jsonl").read_bytes().splitlines(keepends=True)
    assert [ln for ln in after_raw if json.loads(ln)["ledger_id"] == held_id] == held_raw_before
    for tid, expected_outcome in ((purged_id, "purged"), (restored_id, "restored"), (returned_id, "returned")):
        rows = [json.loads(ln) for ln in after_raw if json.loads(ln)["ledger_id"] == tid]
        assert len(rows) == 1
        row = rows[0]
        assert (row["compacted"], row["outcome"]) == (True, expected_outcome)
        assert "manifest" not in row and "xattr_paths" not in row
        assert {"original_path", "kind", "owner_uid", "task", "at", "outcome_at", "allocated_bytes", "total_bytes", "file_count", "reason"} <= set(row)

    # Readers still find compacted entries by --path, --run-id (both quarantine and outcome), and --since/--until.
    assert sweep.main(["ledger", "--path", purged_path.name, "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["ledger_id"] == purged_id and listed[0]["outcome"] == "purged"
    outcome_run = listed[0]["outcome_run_id"]
    outcome_day = listed[0]["outcome_at"][:10]
    assert outcome_run != listed[0]["run_id"] and outcome_day != listed[0]["at"][:10]
    assert sweep.main(["ledger", "--run-id", outcome_run, "--json"]) == 0
    assert [r["ledger_id"] for r in json.loads(capsys.readouterr().out)] == [purged_id]
    assert sweep.main(["ledger", "--since", outcome_day, "--until", outcome_day, "--ledger-id", purged_id, "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert sweep.main(["quarantine", "--json"]) == 0
    assert [r["ledger_id"] for r in json.loads(capsys.readouterr().out)] == [held_id]
    assert sweep.main(["restore", purged_id]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "state_purged"
    assert sweep.main(["restore", held_id]) == 0
    assert json.loads(capsys.readouterr().out)["verified"] is True
    assert snapshot(held_path) == held_before


def test_compacted_table_shows_matching_purge_and_original_quarantine(box, capsys):
    ledger = ledger_mod.Ledger(box.state)
    intent = dict(ledger_id="both", event="quarantine", run_id="first", at="2026-01-02T03:04:05Z")
    outcome = dict(ledger_id="both", event="purged", run_id="later", at="2026-01-10T12:34:56Z")
    ledger.append(intent)
    ledger.append(outcome)
    assert ledger.compact().compacted
    assert sweep.main(["ledger", "--run-id", "later", "--since", "2026-01-10"]) == 0
    table = capsys.readouterr().out
    for row in (intent, outcome):
        assert row["run_id"] in table and row["at"] in table
    assert sweep.ledger_rows(ledger, run_id="first", since=ledger_mod.parse_iso(outcome["at"])) == []


@pytest.mark.parametrize("damage", [{}, {"at": []}])
def test_missing_timestamp_keeps_unbounded_audit_and_never_proves_a_date(box, capsys, damage):
    ledger = ledger_mod.Ledger(box.state)
    intent = ledger.append(dict(ledger_id="bad", event="quarantine", original_path="original", **damage))
    outcome = ledger.append(dict(ledger_id="bad", event="purged", at="2026-03-08T00:00:00Z"))
    original = ledger.path.read_bytes()
    assert sweep.main(["ledger", "--json"]) == 0
    captured = capsys.readouterr()
    assert "timestamp" in captured.err
    assert json.loads(captured.out)[0] == intent
    assert sweep.main(["ledger", "--since", "2026-03-08", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [outcome | {"original_path": "original"}]
    assert ledger.compact().damaged_lines == (1,)
    assert ledger.path.read_bytes() == original


def test_list_event_reports_damage_and_preserves_entire_history(box, capsys):
    ledger = ledger_mod.Ledger(box.state, prefix=ledger_mod.LedgerPrefix())
    for name in ("bad", "good"):
        for event in ("quarantine", "purged"):
            ledger.append(dict(ledger_id=name, event=event, at="2026-02-01T00:00:00Z"))
        if name == "bad":
            ledger.append(dict(ledger_id=name, event=["restored"], at="2026-02-02T00:00:00Z"))
            original = ledger.path.read_bytes()
    result = ledger.compact()
    assert result.damaged_lines == (3,) and result.compacted_entries == 1
    assert ledger.path.read_bytes().startswith(original)
    assert ledger.read()[1] == ledger.entries()[1] == 1
    assert not ledger.compact().compacted
    capsys.readouterr()
    assert sweep.main(["ledger", "--json"]) == 0
    captured = capsys.readouterr()
    assert "damaged" in captured.err
    assert [r["ledger_id"] for r in json.loads(captured.out)] == ["bad", "bad", "good"]


@pytest.mark.parametrize("damage", ["event", "at"])
def test_damaged_held_evidence_refuses_apply_even_after_preview(box, damage):
    box.tree()
    box.run(apply=True)
    entry = only(box.entries())
    prefix = ledger_mod.LedgerPrefix()
    ledger = ledger_mod.Ledger(box.state, prefix=prefix)
    records = box.records()
    if damage == "at":
        del records[0]["at"]
    else:
        records.append(dict(ledger_id=entry.ledger_id, event=["purged"], at=records[0]["at"]))
    original = b"".join((json.dumps(row) + "\n").encode() for row in records)
    ledger.path.write_bytes(original)
    ledger.entries()
    box.at(8)
    with pytest.raises(ledger_mod.LedgerError, match="damaged"):
        box.run(apply=True, _prefix=prefix)
    assert ledger.path.read_bytes() == original and entry.location.exists()


def test_full_disk_during_auto_compaction_keeps_completed_pass_and_journal(box, monkeypatch, capsys):
    ledger = ledger_mod.Ledger(box.state)
    ledger.append(dict(ledger_id="done", event="quarantine", at="2026-01-01T00:00:00Z",
                       original_path=str(box.root / "old"), manifest=[{"path": "x" * 2048}]))
    ledger.append(dict(ledger_id="done", event="purged", at="2026-01-10T00:00:00Z"))
    original = ledger.path.read_bytes()
    monkeypatch.setattr(ledger_mod, "COMPACT_RECLAIM_BYTES", 1)
    write = os.write

    def full(fd, data):
        if Path(os.readlink(f"/proc/self/fd/{fd}")).name.startswith(ledger_mod.COMPACT_TMP_PREFIX):
            raise OSError(errno.ENOSPC, "full")
        return write(fd, data)

    monkeypatch.setattr(os, "write", full)
    (box.root / "fresh").mkdir()
    options = dict(temp_root=box.root, task_root=box.tasks, repo_root=box.tmp, settled_task_only=True, apply=True)
    prefix = ledger_mod.LedgerPrefix()
    for _ in range(2):
        report = sweep._scheduled_summary("worker-scratch", _prefix=prefix, **options)
        assert report["directories"] == 1 and report["purged_entries"] == 0
        assert report["errors"] == 1 and report["ledger_compaction_error"] == "ENOSPC"
        assert ledger.path.read_bytes() == original and only(box.entries()).state == "purged"
        assert not list(box.state.glob(ledger_mod.COMPACT_TMP_PREFIX + "*"))
    assert sweep.main(["--apply", "--temp-root", str(box.root), "--task-root", str(box.tasks), "--settled-task-only"]) == 1
    captured = capsys.readouterr()
    assert "directories=1" in captured.out and "ENOSPC" in captured.err
    monkeypatch.setattr(os, "write", write)
    assert sweep.sweep(_prefix=prefix, **options)["errors"] == 0
    assert only(box.entries()).intent["compacted"] is True


def test_compaction_stopped_halfway_leaves_original_ledger_intact(box, monkeypatch):
    """Defect class: interrupted compaction corrupts ledger.jsonl, leaks temp files, or leaves a stale prefix cache."""
    held_path = box.tree("held-item")
    box.tree("purged-item")
    held_before = snapshot(held_path)
    box.run(apply=True)
    by_name = {e.original.name: e for e in box.entries().values()}
    held_id = by_name[held_path.name].ledger_id
    # Purge only purged-item by marking held-item newer.
    box.at(8)
    raw = (box.state / "ledger.jsonl").read_bytes().splitlines(keepends=True)
    patched = []
    for ln in raw:
        rec = json.loads(ln)
        if rec["ledger_id"] == held_id and rec["event"] == "quarantine":
            rec["at"] = ledger_mod.utc_iso(sweep.time.time() - DAY)
            patched.append((json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode())
        else:
            patched.append(ln)
    (box.state / "ledger.jsonl").write_bytes(b"".join(patched))
    assert box.run(apply=True)["purged_entries"] == 1

    path = box.state / "ledger.jsonl"
    original_bytes = path.read_bytes()
    original_ino = path.stat().st_ino
    real_fsync = os.fsync

    def fail_tmp_fsync(fd):
        if Path(os.readlink(f"/proc/self/fd/{fd}")).name.startswith(ledger_mod.COMPACT_TMP_PREFIX):
            raise OSError(errno.ENOSPC, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_tmp_fsync)
    with pytest.raises(ledger_mod.LedgerError, match="compaction failed"):
        ledger_mod.Ledger(box.state).compact(min_reclaim_bytes=0)
    assert path.read_bytes() == original_bytes and path.stat().st_ino == original_ino
    assert not list(box.state.glob(ledger_mod.COMPACT_TMP_PREFIX + "*"))

    # Simulate a SIGKILL orphan temp file plus a failed directory sync after atomic replace.
    monkeypatch.setattr(os, "fsync", real_fsync)
    stale = box.state / f"{ledger_mod.COMPACT_TMP_PREFIX}99999.deadbeef.tmp"
    stale.write_bytes(b"partial")
    prefix = ledger_mod.LedgerPrefix()
    ledger = ledger_mod.Ledger(box.state, prefix=prefix)
    ledger.ensure_directory()
    ledger.entries()
    assert prefix.size == len(original_bytes)
    real_sync = ledger_mod.sync_directory

    def fail_dir_sync(directory):
        if directory == box.state:
            raise ledger_mod.DurabilityError("directory sync failed: EIO")
        real_sync(directory)

    monkeypatch.setattr(ledger_mod, "sync_directory", fail_dir_sync)
    with pytest.raises(ledger_mod.DurabilityError):
        ledger.compact(min_reclaim_bytes=0)
    assert not stale.exists()
    assert path.stat().st_ino != original_ino and os.stat(path).st_mode & 0o777 == 0o600
    assert prefix.size == 0  # prefix reset even when directory sync failed
    monkeypatch.setattr(ledger_mod, "sync_directory", real_sync)
    assert sweep.restore(ledger, held_id)["verified"] is True
    assert snapshot(held_path) == held_before


def test_compaction_serializes_concurrent_runs_and_keeps_open_readers_consistent(box, tmp_path):
    """Defect class: concurrent runs race on ledger.jsonl or readers observe a partial rewrite during compaction."""
    box.tree("to-purge")
    box.run(apply=True)
    box.at(8)
    assert box.run(apply=True)["purged_entries"] == 1
    path = box.state / "ledger.jsonl"
    before_bytes = path.read_bytes()

    # Non-blocking compact refuses while another writer holds the lock.
    with ledger_mod.Ledger(box.state).exclusive(wait=False), pytest.raises(ledger_mod.LedgerError, match="holds the ledger"):
        ledger_mod.Ledger(box.state).compact(min_reclaim_bytes=0, wait=False)
    assert path.read_bytes() == before_bytes

    # Child process holds lock, signals ready, waits for go, then compacts atomically.
    child_code = "\n".join([
        "import sys",
        "from pathlib import Path",
        "from lu_machinery.hygiene import tmp_sweep_ledger as m",
        "ledger = m.Ledger(Path(sys.argv[1]))",
        "with ledger.exclusive(wait=True):",
        "    sys.stdout.write('locked\\n')",
        "    sys.stdout.flush()",
        "    sys.stdin.readline()",
        "    res = ledger.compact(min_reclaim_bytes=0)",
        "    assert res.compacted",
    ])
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(box.state)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=REPO_ROOT,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline() == "locked\n"
        # An open reader holding the old fd stays consistent across atomic os.replace.
        old_reader = path.open("rb")
        try:
            with pytest.raises(ledger_mod.LedgerError, match="holds the ledger"):
                ledger_mod.Ledger(box.state).compact(min_reclaim_bytes=0, wait=False)
            proc.stdin.write("go\n")
            proc.stdin.flush()
            assert proc.wait(timeout=30) == 0, proc.stderr.read() if proc.stderr else ""
            assert old_reader.read() == before_bytes
        finally:
            old_reader.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    entries, malformed = ledger_mod.Ledger(box.state).entries()
    assert malformed == 0 and len(entries) == 1 and next(iter(entries.values())).state == "purged"
    assert path.stat().st_size < len(before_bytes)


def test_compaction_keeps_and_names_damaged_lines_without_dropping(box, capsys):
    """Defect class: damaged or invalid lines are silently dropped during compaction or break held entries."""
    held_path = box.tree("held-ok")
    box.tree("purged-ok")
    held_before = snapshot(held_path)
    box.run(apply=True)
    by_name = {e.original.name: e for e in box.entries().values()}
    held_id, purged_id = by_name[held_path.name].ledger_id, by_name["purged-ok"].ledger_id
    box.at(8)
    raw = (box.state / "ledger.jsonl").read_bytes().splitlines(keepends=True)
    patched = []
    for ln in raw:
        rec = json.loads(ln)
        if rec["ledger_id"] == held_id and rec["event"] == "quarantine":
            rec["at"] = ledger_mod.utc_iso(sweep.time.time() - DAY)
            patched.append((json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode())
        else:
            patched.append(ln)
    (box.state / "ledger.jsonl").write_bytes(b"".join(patched))
    assert box.run(apply=True)["purged_entries"] == 1

    path = box.state / "ledger.jsonl"
    # Append damaged lines of every class, including a >4 KiB line with broken JSON inside its manifest.
    big_broken = (
        b'{"event":"quarantine","ledger_id":"badbig","manifest":['
        + b'{"path":"a","type":"file","size":1},' * 200
        + b'{"path":"broken","size":?}],"newest_ctime":"old"}\n'
    )
    damaged_payloads = [
        b"[1,2,3]\n",
        b'{"event":"purged","ledger_id":"orphan000001"}\n',
        b'{"event":"quarantine","compacted":true,"ledger_id":"badcomp","outcome":"quarantined"}\n',
        b'{"event":"quarantine","compacted":true,"ledger_id":"badlist","outcome":["purged"]}\n',
        b'{"event":"quarantine","ledger_id":"tainted00001","at":"2026-03-03T00:00:00Z","original_path":"/tmp/t"}\n',
        b'{"event":"purged","ledger_id":"tainted00001","at":"2026-03-03T00:00:00Z"}\n',
        b'{"event":"mystery_event","ledger_id":"tainted00001","at":"2026-03-03T00:00:00Z"}\n',
        b'{"event":"quarantine","ledger_id":"badrec000001","at":"2026-03-03T00:00:00Z","original_path":"/tmp/r"}\n',
        b'{"event":"purged","ledger_id":"badrec000001","at":"2026-03-03T00:00:00Z"}\n',
        b'{"event":"reconciled","ledger_id":"badrec000001","at":"2026-03-03T00:00:00Z","outcome":["missing"]}\n',
        b'{"event":"quarantine","ledger_id":"badutf000001","original_path":"/tmp/u\xff"}\n',
        b'{"event":"purged","ledger_id":"badutf000001"}\n',
        b'{"event":"quarantine","ledger_id":"undated","original_path":"undated"}\n',
        big_broken,
        b"\xff\xfe not utf8\n",
        *(b"bad-extra\n" for _ in range(5)),
        b'{"event":"quar',  # torn last line without newline
    ]
    with path.open("ab") as handle:
        for line in damaged_payloads:
            handle.write(line)
    before_entries, before_malformed = ledger_mod.Ledger(box.state).entries()
    assert before_malformed == 14  # badutf parses via errors="replace" in entries(); all other 14 fail

    capsys.readouterr()
    result = ledger_mod.Ledger(box.state).compact(min_reclaim_bytes=0)
    err = capsys.readouterr().err
    assert result.compacted and result.compacted_entries == 1
    assert len(result.damaged_lines) == 17  # strict UTF-8, orphaned purged and undated intent
    assert "kept 17 damaged line(s)" in err and "..." not in err
    assert str(result.damaged_lines[-1]) in err and "purged-ok" not in err and "held-ok" not in err
    after_bytes = path.read_bytes()
    for expected in (
        b"[1,2,3]\n",
        b'{"event":"purged","ledger_id":"orphan000001"}\n',
        b'{"event":"quarantine","compacted":true,"ledger_id":"badcomp","outcome":"quarantined"}\n',
        b'{"event":"quarantine","compacted":true,"ledger_id":"badlist","outcome":["purged"]}\n',
        b'{"event":"mystery_event","ledger_id":"tainted00001","at":"2026-03-03T00:00:00Z"}\n',
        b'{"event":"reconciled","ledger_id":"badrec000001","at":"2026-03-03T00:00:00Z","outcome":["missing"]}\n',
        b'{"event":"quarantine","ledger_id":"badutf000001","original_path":"/tmp/u\xff"}\n',
        big_broken,
        b"\xff\xfe not utf8\n",
    ):
        assert expected in after_bytes
    assert after_bytes.endswith(b'{"event":"quar')  # torn suffix kept byte-for-byte verbatim
    after_entries, after_malformed = ledger_mod.Ledger(box.state).entries()
    assert after_malformed == before_malformed
    assert set(after_entries) == set(before_entries)
    assert after_entries[purged_id].intent["compacted"] is True and after_entries[purged_id].state == "purged"
    assert after_entries["tainted00001"].intent.get("compacted") is not True
    assert after_entries["badrec000001"].intent.get("compacted") is not True
    assert after_entries["badutf000001"].intent.get("compacted") is not True
    assert sweep.restore(ledger_mod.Ledger(box.state), held_id)["verified"] is True
    assert snapshot(held_path) == held_before


def test_compaction_auto_triggers_on_apply_lock_exit_and_refuses_unsafe_inputs(box, tmp_path, monkeypatch):
    """Defect class: auto-compaction skips apply lock exit, runs on failed/non-blocking locks, or follows symlinks."""
    # Missing and empty ledgers are safe no-ops.
    empty_dir = tmp_path / "empty_state"
    assert ledger_mod.Ledger(empty_dir).compact().compacted is False
    (empty_dir / "ledger.jsonl").write_bytes(b"")
    assert ledger_mod.Ledger(empty_dir).compact().compacted is False

    # Symlinked ledger and FIFO are refused immediately without blocking or touching targets.
    sym_dir = tmp_path / "sym_state"
    sym_dir.mkdir(mode=0o700)
    target = tmp_path / "outside.jsonl"
    target.write_text('{"event":"quarantine","ledger_id":"x"}\n{"event":"purged","ledger_id":"x"}\n')
    (sym_dir / "ledger.jsonl").symlink_to(target)
    with pytest.raises(ledger_mod.LedgerError, match="not readable"):
        ledger_mod.Ledger(sym_dir).compact()
    assert target.read_text().count("\n") == 2

    fifo_dir = tmp_path / "fifo_state"
    fifo_dir.mkdir(mode=0o700)
    os.mkfifo(fifo_dir / "ledger.jsonl", 0o600)
    with pytest.raises(ledger_mod.LedgerError, match="regular file"):
        ledger_mod.Ledger(fifo_dir).compact()
    with pytest.raises(ledger_mod.LedgerError, match="regular file"):
        ledger_mod.Ledger(fifo_dir).read()

    # Auto-compaction runs only on clean exclusive(wait=True), never on wait=False or exception.
    box.tree("auto-purge")
    box.run(apply=True)
    box.at(8)
    assert box.run(apply=True)["purged_entries"] == 1
    monkeypatch.setattr(ledger_mod, "COMPACT_RECLAIM_BYTES", 100)
    with ledger_mod.Ledger(box.state).exclusive(wait=False):
        pass
    assert len(box.records()) == 4  # wait=False did not compact
    with pytest.raises(RuntimeError), ledger_mod.Ledger(box.state).exclusive(wait=True):
        raise RuntimeError("abort")
    assert len(box.records()) == 4  # exception did not compact
    assert box.run(apply=True)["errors"] == 0
    records = box.records()
    assert len(records) == 1 and records[0]["compacted"] is True and records[0]["outcome"] == "purged"
    # A bogus record appended after a compacted entry is rejected as malformed, never flipping state back to held.
    ledger_mod.Ledger(box.state).append({"event": "quarantined", "ledger_id": records[0]["ledger_id"]})
    entries, malformed = ledger_mod.Ledger(box.state).entries()
    assert malformed == 1 and entries[records[0]["ledger_id"]].state == "purged"


def test_compaction_keeps_relocated_residue_protected_after_disk_purge(tmpfs, monkeypatch):
    """Defect class (F1): compacting a purged disk copy drops relocation residue so the next sweep restores partial data."""
    path = tmpfs.tree()

    def interrupted(source, **kwargs):
        (source / "run.sh").unlink()
        raise OSError(errno.EIO, "interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(sweep, "reap_attributed_temp", interrupted)
        assert tmpfs.run(apply=True)["errors"]
    tmpfs.run(apply=True, scratch=None)
    entry = only(tmpfs.entries())
    assert entry.relocation and entry.relocation.get("residue") is True
    partial_source = Path(entry.intent["quarantine_path"])
    assert partial_source.is_dir() and not path.exists()
    monkeypatch.setattr(ledger_mod, "COMPACT_RECLAIM_BYTES", 1)
    tmpfs.at(2)
    purged = tmpfs.run(apply=True, scratch=None)
    assert purged["purged_entries"] == 1
    assert only(tmpfs.entries()).state == "purged"
    assert only(tmpfs.entries()).relocation and only(tmpfs.entries()).relocation.get("residue") is True
    follow_up = tmpfs.run(apply=True, scratch=None)
    assert not path.exists() and partial_source.is_dir()
    assert any(r["reason"] == "copy_residue" for r in follow_up["rows"])
