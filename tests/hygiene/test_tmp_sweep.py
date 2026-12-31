from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.hygiene import tmp_sweep as sweep
from lu_machinery.hygiene.retention_engine import reap_attributed_temp
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")
_REAL_PROCESS_SNAPSHOT = sweep.process_snapshot


# Literal containment expectations: task, process, bidirectional protection.
RELATIONSHIPS = [
    ("equal", True, True, True),
    ("deep_descendant", True, True, True),
    ("immediate_parent", True, False, True),
    ("distant_ancestor", False, False, True),
    ("sibling", False, False, False),
    ("prefix_lookalike", False, False, False),
    ("empty", False, False, False),
    ("mixed", True, True, True),
]


def relationship_references(path, relationship):
    """Construct lexical inputs, independently of the containment predicates."""
    return {
        "equal": [path],
        "deep_descendant": [path.joinpath(*(["nested"] * 32), "held")],
        "immediate_parent": [path.parent],
        "distant_ancestor": [path.parent.parent],
        "sibling": [path.with_name("sibling")],
        "prefix_lookalike": [path.with_name(path.name + "-lookalike") / "held"],
        "empty": [],
        "mixed": [path.with_name("sibling"), path / "nested" / "held"],
    }[relationship]


@pytest.mark.parametrize("relationship,task,process,bidirectional", RELATIONSHIPS)
def test_task_reference_relationships(tmp_path, relationship, task, process, bidirectional):
    path = tmp_path / "root" / "entry"
    assert sweep.task_referenced(path, frozenset(relationship_references(path, relationship))) is task


@pytest.mark.parametrize(
    "path,reference,expected",
    [
        ("root/entry", "root/entry/../sibling", True),
        ("root/entry", "root/./entry/held", True),
        ("root/entry", "root/other/../entry", False),
        ("root/entry", "/root/entry/held", False),
        ("/root/entry", "root/entry/held", False),
        (".", "relative/held", True),
        (".", "/absolute/held", False),
        ("/", "relative/held", False),
        ("/", "/absolute/held", True),
        ("//", "/absolute/held", False),
        ("/", "//absolute/held", False),
    ],
)
def test_task_reference_preserves_lexical_paths(path, reference, expected):
    assert sweep.task_referenced(Path(path), frozenset({Path(reference)})) is expected


@pytest.fixture
def classification_input(tmp_path):
    path = tmp_path / "root" / "impl-8755-probe"
    path.mkdir(parents=True)
    (path / "payload").write_bytes(b"fixture payload")
    for node in (path, path / "payload"):
        os.utime(node, (1_600_000_000, 1_600_000_000))
    info = path.stat()
    now = max(info.st_ctime, (path / "payload").stat().st_ctime) + 3 * 86400
    record = {"status": "done", "finished_at": "2020-01-01T00:00:00Z", "record_sha256": "frozen-record"}
    return path, dict(
        tasks=sweep.TaskInventory({"impl-8755": record}, frozenset(), True),
        references=[],
        process_complete=True,
        worktrees=set(),
        managed=set(),
        now=now,
        min_age_s=86400,
    )


def expected_classification_row(path, inputs, reason, *, early=False, live_pids=()):
    """Expected public fields from fixture stat facts and literal decisions."""
    info = path.stat()
    row = {
        "name": path.name,
        "decision": "would_reap" if reason in {"dead_attributed_task", "unattributed_scratch"} else "preserve",
        "bytes": None,
        "task": None,
        "live_pids": [],
        "identity": [info.st_dev, info.st_ino, info.st_uid],
        "kind": "directory",
    }
    if not early:
        facts = [node.stat() for node in [path, *path.iterdir()]]
        newest = max(info.st_mtime for info in facts)
        row.update(
            bytes=sum(info.st_blocks * 512 for info in facts),
            newest_mtime=newest,
            newest_change=max(max(info.st_ctime, info.st_mtime) for info in facts),
            age_hours=round(max(0, inputs["now"] - newest) / 3600, 2),
            live_pids=list(live_pids),
        )
        if inputs["tasks"].records:
            row.update(task="impl-8755", task_record=inputs["tasks"].records["impl-8755"])
    return row | {"reason": reason}


def assert_classification_row(path, inputs, reason, *, early=False, live_pids=()):
    expected = expected_classification_row(path, inputs, reason, early=early, live_pids=live_pids)
    row = sweep.classify_path(path, **inputs)
    assert row == expected
    proof = {key: value for key, value in expected.items() if key != "age_hours"}
    expected_digest = hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert sweep.proof_digest(row) == expected_digest


@pytest.mark.parametrize("mode", ["attributed", "scratch"])
@pytest.mark.parametrize("source", ["task", "process", "managed", "worktree"])
@pytest.mark.parametrize("relationship,task,process,bidirectional", RELATIONSHIPS)
def test_classification_containment_rows_and_proofs(
    classification_input, mode, source, relationship, task, process, bidirectional
):
    path, inputs = classification_input
    if mode == "scratch":
        inputs.update(tasks=sweep.TaskInventory({}, frozenset(), True), scratch=sweep.ScratchPolicy())
    refs = relationship_references(path, relationship)
    live_pids = []
    protected = {"task": task, "process": process, "managed": bidirectional, "worktree": bidirectional}[source]
    if source == "task":
        inputs["tasks"] = sweep.TaskInventory(inputs["tasks"].records, frozenset(refs), True)
    elif source == "process":
        # Duplicate holders and multiple references must still report sorted unique PIDs.
        inputs["references"] = [(pid, ref) for pid in (9, 3, 9) for ref in refs]
        live_pids = [3, 9] if protected else []
    else:
        inputs["managed" if source == "managed" else "worktrees"] = set(refs)
    reasons = {"task": "task_reference", "process": "live_process", "managed": "managed_scratch",
               "worktree": "registered_worktree"}
    reason = reasons[source] if protected else "dead_attributed_task" if mode == "attributed" else "unattributed_scratch"
    assert_classification_row(path, inputs, reason, early=source == "managed" and protected, live_pids=live_pids)


@pytest.mark.parametrize("mode", ["attributed", "scratch"])
@pytest.mark.parametrize(
    "case,reason",
    [
        ("process_unknown", "liveness_unknown"),
        ("task_unknown", "task_inventory_unknown"),
        ("malformed_task", "task_not_settled"),
        ("completion_unknown", "task_completion_unknown"),
        ("known_holder_unknown_probe", "live_process"),
        ("task_before_unknown_probe", "task_reference"),
        ("managed_before_registration", "managed_scratch"),
        ("registration_before_holder", "git_registration_unknown"),
        ("worktree_before_holder", "registered_worktree"),
        ("foreign_before_holder", "foreign_owner"),
        ("tree_before_holder", "git_metadata"),
        ("holder_before_task", "live_process"),
        ("young_before_task_unknown", "too_young"),
        ("unsettled_before_age", "task_not_settled"),
    ],
)
def test_classification_refusal_precedence(classification_input, monkeypatch, mode, case, reason):
    path, inputs = classification_input
    records = inputs["tasks"].records
    if mode == "scratch":
        records = {}
        inputs.update(tasks=sweep.TaskInventory(records, frozenset(), True), scratch=sweep.ScratchPolicy())
    if case in {"process_unknown", "known_holder_unknown_probe", "task_before_unknown_probe"}:
        inputs["process_complete"] = False
    if case in {"task_unknown", "young_before_task_unknown"}:
        inputs["tasks"] = sweep.TaskInventory(records, frozenset(), False)
    if case in {"malformed_task", "completion_unknown", "unsettled_before_age"}:
        record = {"status": None if case != "completion_unknown" else "done", "finished_at": None,
                  "record_sha256": None}
        inputs["tasks"] = sweep.TaskInventory({"impl-8755": record}, frozenset(), case != "malformed_task")
    if case in {"known_holder_unknown_probe", "registration_before_holder", "worktree_before_holder",
                "foreign_before_holder", "tree_before_holder", "holder_before_task"}:
        inputs["references"] = [(9, path / "payload"), (3, path), (9, path)]
    if case in {"holder_before_task", "task_before_unknown_probe"}:
        inputs["tasks"] = sweep.TaskInventory(records, frozenset({path / "nested" / "held"}), False)
    if case in {"managed_before_registration", "registration_before_holder"}:
        inputs["worktrees"] = None
    if case == "managed_before_registration":
        inputs["managed"] = {path / "managed"}
    if case == "worktree_before_holder":
        inputs["worktrees"] = {path.parent}
    if case == "foreign_before_holder":
        monkeypatch.setattr(sweep.os, "geteuid", lambda: path.stat().st_uid + 1)
    if case == "tree_before_holder":
        (path / ".git").write_text("fixture metadata")
    if case in {"young_before_task_unknown", "unsettled_before_age"}:
        inputs["now"] = path.stat().st_mtime
    assert_classification_row(
        path, inputs, reason, early=case == "managed_before_registration",
        live_pids=[3, 9] if inputs["references"] else [],
    )


@pytest.mark.parametrize("mode", ["attributed", "scratch"])
@pytest.mark.parametrize("source", ["managed", "worktree", "task"])
@pytest.mark.parametrize("relationship", ["immediate_parent", "deep_descendant"])
def test_fresh_apply_reloads_containment_protection(inventory, monkeypatch, mode, source, relationship):
    path = inventory.make()
    kwargs = {}
    if mode == "scratch":
        (inventory.tasks / "impl-8755.json").unlink()
        kwargs["scratch"] = sweep.ScratchPolicy()
        # Fixture ctime is current; move only the sweep clock beyond both age gates.
        monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: path.stat().st_ctime + 3 * 86400))
    [reference] = relationship_references(path, relationship)
    calls = 0

    def changed_roots(*_args):
        nonlocal calls
        calls += 1
        # Managed roots are also read once to validate the synthetic scan root.
        initial_calls = 2 if source == "managed" else 1
        return set() if calls <= initial_calls else {reference}

    if source == "managed":
        monkeypatch.setattr(sweep, "protected_roots", changed_roots)
    elif source == "worktree":
        monkeypatch.setattr(sweep, "registered_worktrees", changed_roots)
    else:
        def changed_tasks():
            nonlocal calls
            calls += 1
            if calls == 2:
                (inventory.tasks / "running.json").write_text(json.dumps({
                    "task_id": "running", "status": "running", "cwd": str(reference),
                }))
            return [], True

        monkeypatch.setattr(sweep, "process_snapshot", changed_tasks)
    row = inventory.run(apply=True, **kwargs)["rows"][0]
    assert (row["decision"], row["reason"]) == ("preserve", "proof_changed")
    assert (path / "payload").read_bytes() == b"x" * 8192
    assert not list(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*"))


@pytest.mark.parametrize("consumer", ["post_rename", "purge"])
@pytest.mark.parametrize("location", ["original", "quarantined"])
@pytest.mark.parametrize("relationship", ["immediate_parent", "deep_descendant"])
def test_shared_task_predicate_at_retention_boundaries(inventory, consumer, location, relationship):
    original = inventory.make()
    row = inventory.run()["rows"][0]
    quarantined = inventory.root / "holding" / original.name
    quarantined.parent.mkdir()
    original.rename(quarantined)
    [reference] = relationship_references(original if location == "original" else quarantined, relationship)
    (inventory.tasks / "running.json").write_text(json.dumps({
        "task_id": "running", "status": "running", "cwd": str(reference),
    }))
    if consumer == "post_rename":
        reason = sweep.quarantined_task_problem(quarantined, original, row, inventory.tasks)
        assert reason == "quarantine_task_reference"
    else:
        entry = SimpleNamespace(original=original, location=quarantined)
        assert sweep.purge_problem(entry, inventory.tasks) == "purge_task_reference"
    assert (quarantined / "payload").read_bytes() == b"x" * 8192
    assert not original.exists()


@pytest.fixture
def inventory(tmp_path, tmp_path_factory, monkeypatch):
    # The pre-push gate runs pytest with a basetemp outside /tmp. The sweep
    # only accepts a real system temp, so the fixture root cannot be tmp_path.
    root = Path(tempfile.mkdtemp(prefix="impl-8755-temp-", dir="/tmp"))
    # Default to disk even on tmpfs hosts. The filesystem cases override this probe.
    monkeypatch.setattr(sweep.topology, "_fs_type_for_path", lambda _: "ext4")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    # Never the user's real ledger (#9887).
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("xdg-state")))
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], True))
    monkeypatch.setattr(sweep, "registered_worktrees", lambda _: set())
    monkeypatch.setattr(sweep, "protected_roots", lambda: set())
    monkeypatch.delenv(sweep.HOLDER_PROBE_ENV, raising=False)

    def make(name="impl-8755-probe", status="done", finished="2020-01-01T00:00:00Z"):
        path = root / name
        path.mkdir()
        (path / "payload").write_bytes(b"x" * 8192)
        for entry in (path / "payload", path):
            os.utime(entry, (time.time() - 86400, time.time() - 86400))
        (tasks / "impl-8755.json").write_text(
            json.dumps({"task_id": "impl-8755", "status": status, "finished_at": finished})
        )
        return path

    def run(**kwargs):
        return sweep.sweep(temp_root=root, task_root=tasks, repo_root=tmp_path, **kwargs)

    try:
        yield SimpleNamespace(root=root, tasks=tasks, make=make, run=run)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_dead_task_dry_run_and_common_reap(inventory):
    path = inventory.make()
    before = path.stat()
    report = inventory.run()
    assert path.is_dir()
    assert report["mode"] == "dry-run" and report["bytes_reclaimed"] == 0
    assert report["rows"][0]["decision"] == "would_reap"
    assert report["bytes_reclaimable"] > 0
    assert report["projected_free_bytes"] == report["free_bytes"] + report["bytes_purgeable"]
    assert report["rows"][0]["identity"][:2] == [before.st_dev, before.st_ino]
    applied = inventory.run(apply=True)
    assert applied["errors"] == 0
    # Retained in quarantine (#9887): gone from its path, nothing reclaimed until the purge.
    assert applied["rows"][0]["decision"] == "quarantined" and not path.exists()
    assert applied["bytes_quarantined"] == report["bytes_reclaimable"] and applied["bytes_reclaimed"] == 0
    purged = inventory.run(apply=True, quarantine_s=1e-6)
    assert [row["decision"] for row in purged["rows"]] == ["purged"]
    assert purged["bytes_reclaimed"] == report["bytes_reclaimable"]
    assert not list(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*"))


def test_purge_keeps_thinned_directory_after_its_last_xattr_was_removed(inventory, monkeypatch):
    path = inventory.make()
    os.setxattr(path, "user.note", b"before")
    # Put confirmation safely before the filesystem change, even on coarse clocks.
    with monkeypatch.context() as clock:
        clock.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() - 60))
        [row] = inventory.run(apply=True)["rows"]
    assert row["decision"] == "quarantined"
    held = inventory.root / row["quarantine"] / path.name
    before = held.stat()
    (held / "payload").unlink()
    os.utime(held, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.removexattr(held, "user.note")

    report = inventory.run(apply=True, quarantine_s=1)
    assert report["purged_entries"] == 0
    assert held.is_dir()


@pytest.mark.parametrize("status", ["running", None])
def test_unsettled_tasks_preserved(inventory, status):
    path = inventory.make(status=status)
    report = inventory.run(apply=True)
    assert path.exists() and report["rows"][0]["reason"] == "task_not_settled"


@pytest.mark.parametrize("finished", [None, "bad", "2039-01-01T00:00:00Z", "2020-01-01T00:00:00"])
def test_unknown_completion_preserved(inventory, finished):
    path = inventory.make(finished=finished)
    assert inventory.run(apply=True)["rows"][0]["reason"] == "task_completion_unknown"
    assert path.exists()


def test_prefix_or_issue_number_is_not_attribution(inventory):
    path = inventory.make(name="impl8755-probe")
    assert inventory.run(apply=True)["rows"][0]["reason"] == "unattributed"
    assert path.exists()
    assert sweep.task_attribution("impl-87550", {"impl-8755": {}}) == []
    assert sweep.task_attribution("impl-8755-r2-probe", {"impl-8755": {}, "impl-8755-r2": {}}) == ["impl-8755-r2"]


def test_latest_descendant_write_is_age_gate(inventory):
    path = inventory.make()
    os.utime(path / "payload", None)
    assert inventory.run(apply=True)["rows"][0]["reason"] == "too_young"
    assert path.exists()


@pytest.mark.parametrize(
    "kind",
    ["live", "unknown", "registered", "registration_unknown", "managed", "harness", "git", "mount_unknown", "mount"],
)
def test_protected_paths_never_reaped(inventory, monkeypatch, kind):
    path = inventory.make(name="claude-123" if kind == "harness" else "impl-8755-probe")
    if kind == "live":
        monkeypatch.setattr(sweep, "process_snapshot", lambda: ([(99, path / "payload")], True))
    elif kind == "unknown":
        monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], False))
    elif kind.startswith("registration") or kind == "registered":
        monkeypatch.setattr(
            sweep, "registered_worktrees", lambda _: {path / "nested"} if kind == "registered" else None
        )
    elif kind == "managed":
        monkeypatch.setattr(sweep, "protected_roots", lambda: {path / "task-scratch"})
    elif kind == "git":
        (path / ".git").write_text("gitdir: elsewhere")
    elif kind == "mount_unknown":
        monkeypatch.setattr(sweep, "mount_points", lambda: None)
    elif kind == "mount":
        monkeypatch.setattr(sweep, "mount_points", lambda: frozenset({str(path)}))
    report = inventory.run(apply=True)
    assert report["rows"][0]["decision"] == "preserve" and path.exists()
    assert report["bytes_reclaimed"] == 0
    if kind == "live":
        assert report["rows"][0]["live_pids"] == [99]


def test_symlink_is_not_followed(inventory):
    target = inventory.make()
    link = inventory.root / "impl-8755-link"
    link.symlink_to(target, target_is_directory=True)
    report = inventory.run()
    row = next(row for row in report["rows"] if row["name"] == link.name)
    assert row["reason"] == "symlink_or_not_directory" and row["bytes"] is None


def test_apply_rechecks_live_process_and_task_record(inventory, monkeypatch):
    path = inventory.make()
    probes = iter([([], True), ([(10, path)], True)])
    monkeypatch.setattr(sweep, "process_snapshot", lambda: next(probes))
    assert inventory.run(apply=True)["rows"][0]["reason"] == "proof_changed"
    assert path.exists()
    calls = 0

    def change_task():
        nonlocal calls
        calls += 1
        if calls == 2:
            (inventory.tasks / "impl-8755.json").write_text(json.dumps({"task_id": "impl-8755", "status": "running"}))
        return [], True

    monkeypatch.setattr(sweep, "process_snapshot", change_task)
    assert inventory.run(apply=True)["rows"][0]["reason"] == "proof_changed"
    assert path.exists()


def test_identity_swap_rejected_by_common_reaper(inventory):
    path = inventory.make()
    old = path.stat()
    path.rename(inventory.root / "retained")
    path.mkdir()
    (path / "sentinel").write_text("keep")
    with pytest.raises(Exception, match="device/inode"):
        reap_attributed_temp(
            path,
            temp_root=inventory.root,
            repo_root=inventory.root.parent,
            expected_dev=old.st_dev,
            expected_ino=old.st_ino,
        )
    assert (path / "sentinel").exists()


def test_reaper_refuses_symlink_or_nonchild(inventory):
    path = inventory.make()
    link = inventory.root / "link"
    link.symlink_to(path)
    info = path.stat()
    for target in (link, path / "payload"):
        with pytest.raises(ValueError, match="direct child"):
            reap_attributed_temp(
                target,
                temp_root=inventory.root,
                repo_root=inventory.root.parent,
                expected_dev=info.st_dev,
                expected_ino=info.st_ino,
            )


def test_scan_error_and_reap_error_are_reported(inventory, monkeypatch):
    path = inventory.make()

    def broken(*args, **kwargs):
        raise OSError("fixture error")

    monkeypatch.setattr(sweep, "reap_attributed_temp", broken)
    assert inventory.run(apply=True)["errors"] == 0 and not path.exists()
    # The common reaper runs at purge; its failure keeps the entry and is ledgered.
    report = inventory.run(apply=True, quarantine_s=1e-6)
    assert report["errors"] == 1 and [row["reason"] for row in report["rows"]] == ["purge_refused"]
    [quarantine] = inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")
    assert (quarantine / path.name / "payload").exists()
    inventory.make(name="impl-8755-again")
    monkeypatch.setattr(sweep, "tree_facts", lambda _: (0, 0, 0, "tree_unknown"))
    assert inventory.run()["rows"][0]["reason"] == "tree_unknown"


def test_reference_forms_follow_a_symlink_before_a_later_dotdot(tmp_path):
    """Defect class: folding ``..`` first resolves ``alias/../x`` beside the alias, not where the kernel goes."""
    target = tmp_path / "deep" / "ns"
    target.mkdir(parents=True)
    (tmp_path / "alias").symlink_to(target, target_is_directory=True)
    forms = sweep._reference_forms(f"{tmp_path}/alias/../ns/entry")
    assert target / "entry" in forms
    assert sweep.task_referenced(target / "entry", frozenset(forms)) is True


def test_task_loader_rejects_malformed_or_mismatched_records(tmp_path):
    """Defect classes: a damaged or misnamed record read as complete, or non-record JSON read as damaged."""
    # Dispatch receipts and JSON without a task identity are not records: they shadow their name only.
    receipt = {"schema": "receipt", "task_id": "impl-1", "scratch": "/tmp/boundary-held"}
    (tmp_path / "impl-1.write-boundary.json").write_text(json.dumps(receipt))
    (tmp_path / "impl-1.sandbox.json").write_text(json.dumps({"schema": "sandbox", "task_id": "impl-1"}))
    (tmp_path / "impl-1.review.json").write_text(json.dumps({"findings": [], "target": "/tmp/held"}))
    (tmp_path / "result.json").write_text(json.dumps({"schema_version": "findings.v1", "overall": {}}))
    (tmp_path / "list.json").write_text("[]")
    inventory = sweep.load_tasks(tmp_path)
    # A receipt's paths protect while its owner's record is missing or unsettled, never after it settles.
    assert inventory.complete is True and Path("/tmp/boundary-held") in inventory.references
    assert Path("/tmp/held") not in inventory.references
    names = {"impl-1.write-boundary", "impl-1.sandbox", "impl-1.review", "result", "list"}
    assert set(inventory.records) == names
    assert all(record["status"] is None for record in inventory.records.values())
    (tmp_path / "impl-1.json").write_text(json.dumps({"task_id": "impl-1", "status": "done"}))
    inventory = sweep.load_tasks(tmp_path)
    assert inventory.complete is True and not inventory.references
    (tmp_path / "impl-1.json").unlink()
    # A task whose own ID ends in a receipt suffix is a record, and its paths still protect.
    own = {"task_id": "own.sandbox", "status": "running", "cwd": "/tmp/own-held"}
    (tmp_path / "own.sandbox.json").write_text(json.dumps(own))
    inventory = sweep.load_tasks(tmp_path)
    assert inventory.records["own.sandbox"]["status"] == "running" and Path("/tmp/own-held") in inventory.references
    (tmp_path / "own.sandbox.json").unlink()
    for name, raw in (
        ("wrong.json", json.dumps({"task_id": "someone-else"})),
        # Text that is not JSON may hold bare record members (#1440).
        ("notes.json", "not json"),
        ("cut.json", '{"task_id": "cut", "status": "runn'),
        ("blank.json", "\0\0"),
        ("future.json", json.dumps({"task_id": "future", "schema_version": 9})),
        # Task claims the shared reader calls foreign: a receipt-shaped record and a damaged legacy one.
        ("shaped.json", json.dumps({"schema": "task.v1", "task_id": "live", "status": "running", "runtime_tmp_root": "/x"})),
        ("legacy.json", json.dumps({"schema_version": "9", "agent": "codex", "status": "running", "cwd": "/tmp/x"})),
        ("impl-1.sandbox.json", "{not json"),
        # Record-shaped damage under a receipt name: unknown schema and a misnamed v2 record.
        ("impl-1.write-boundary.json", json.dumps({"task_id": "impl-1", "schema_version": 9})),
        ("impl-1.tool-results.json", json.dumps({"task_id": "impl-1", "schema_version": 2, "status": "running"})),
        ("impl-1.sandbox.json", json.dumps({"task_id": "impl-1", "agent": "codex", "status": "running"})),
    ):
        (tmp_path / name).write_text(raw)
        inventory = sweep.load_tasks(tmp_path)
        assert inventory.complete is False, name
        assert inventory.records[name.removesuffix(".json")]["status"] is None
        (tmp_path / name).unlink()
    assert sweep.load_tasks(tmp_path).complete is True
    assert sweep.load_tasks(tmp_path / "absent").complete is False


def test_task_loader_rereads_a_root_that_names_another_directory(tmp_path):
    """Defect class: a cached task inventory served after its root names another directory."""
    stores = {}
    for name in ("first", "second"):
        store = tmp_path / name
        store.mkdir()
        record = {"task_id": f"{name}-1", "status": "running", "cwd": f"/tmp/{name}-held"}
        (store / f"{name}-1.json").write_text(json.dumps(record))
        stores[name] = store
    root = tmp_path / "tasks"
    root.symlink_to(stores["first"])
    assert Path("/tmp/first-held") in sweep.load_tasks(root).references
    # Retargeting the symlink raises no event in either store.
    (tmp_path / "tasks.next").symlink_to(stores["second"])
    os.rename(tmp_path / "tasks.next", root)
    inventory = sweep.load_tasks(root)
    assert inventory.complete is True and set(inventory.records) == {"second-1"}
    assert Path("/tmp/second-held") in inventory.references
    assert Path("/tmp/first-held") not in inventory.references


@pytest.mark.parametrize("watch", [True, False])
@pytest.mark.parametrize("move", ["retarget", "unlink"])
def test_task_loader_fails_closed_when_the_root_moves_mid_scan(tmp_path, monkeypatch, move, watch):
    """Defect class: a cold task load read through two directories reported as complete."""
    old, new = tmp_path / "old", tmp_path / "new"
    for store, name in ((old, "old-1"), (new, "new-1")):
        store.mkdir()
        record = {"task_id": name, "status": "running", "cwd": f"/tmp/{name}-held"}
        (store / f"{name}.json").write_text(json.dumps(record))
    root = tmp_path / "tasks"
    root.symlink_to(old)
    if not watch:

        def no_watch(_root):
            raise OSError(errno.EMFILE, "no inotify instance")

        monkeypatch.setattr(sweep, "_StoreWatch", no_watch)
    real_scandir = os.scandir

    @contextlib.contextmanager
    def list_then_move(path):
        with real_scandir(path) as entries:
            listed = list(entries)
        if Path(path) == root and root.resolve() == old.resolve():
            # Neither change raises an event on the listed directory.
            if move == "retarget":
                (tmp_path / "tasks.next").symlink_to(new)
                os.rename(tmp_path / "tasks.next", root)
            else:
                root.unlink()
        yield iter(listed)

    monkeypatch.setattr(sweep.os, "scandir", list_then_move)
    assert sweep.load_tasks(root).complete is False
    monkeypatch.setattr(sweep.os, "scandir", real_scandir)
    again = sweep.load_tasks(root)
    if move == "retarget":
        assert again.complete is True and set(again.records) == {"new-1"}
    else:
        assert again.complete is False


def test_process_snapshot_cwd_fd_zombie_and_unknown(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    live = proc / "11"
    live.mkdir()
    (live / "stat").write_text("11 (fixture) S 0")
    (live / "cwd").symlink_to(tmp_path)
    (live / "fd").mkdir()
    (live / "fd" / "4").symlink_to(tmp_path / "held")
    (live / "maps").write_text(
        f"7f00-7f01 r--s 00000000 08:01 42                     {tmp_path / 'mapped file'}\n"
        f"7f02-7f03 r--p 00000000 08:01 43                     {tmp_path / 'unlinked'} (deleted)\n"
        "7f04-7f05 rw-p 00000000 00:00 0                      [heap]\n"
        "7f06-7f07 rw-p 00000000 00:00 0\n"
    )
    zombie = proc / "12"
    zombie.mkdir()
    (zombie / "stat").write_text("12 (fixture) Z 0")
    refs, complete = sweep.process_snapshot(proc)
    assert complete and (11, tmp_path) in refs and (11, tmp_path / "held") in refs
    assert (11, tmp_path / "mapped file") in refs and (11, tmp_path / "unlinked") in refs
    assert all(ref.is_absolute() for _, ref in refs)
    unknown = proc / "13"
    unknown.mkdir()
    assert sweep.process_snapshot(proc)[1] is False
    assert sweep.process_snapshot(tmp_path / "absent") == ([], False)


def test_real_process_fd_and_cwd_are_seen(tmp_path):
    # Held by this test process: the sweep must include its own caller too.
    with (tmp_path / "held").open("w"):
        refs, _ = sweep.process_snapshot()
        assert (os.getpid(), tmp_path / "held") in refs
        assert (os.getpid(), Path.cwd()) in refs


def test_registration_probe_preserves_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=b"worktree /generic/fixture\0HEAD abc\0\0"),
    )
    assert sweep.registered_worktrees(tmp_path) == {Path("/generic/fixture")}
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    assert sweep.registered_worktrees(tmp_path) is None


def test_protected_root_includes_dispatch_and_managed_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "managed"))
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_path / "base"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "lease"))
    roots = sweep.protected_roots()
    assert {tmp_path / "managed", tmp_path / "base", tmp_path / "lease"} <= roots


@pytest.mark.parametrize("age", [0, float("nan"), float("inf")])
def test_invalid_age_refused(inventory, age):
    with pytest.raises(ValueError):
        inventory.run(min_age_s=age)


def test_cli_dry_run_json_table_and_errors(inventory, capsys):
    inventory.make()
    argv = ["--temp-root", str(inventory.root), "--task-root", str(inventory.tasks)]
    assert sweep.main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["bytes_reclaimed"] == 0
    assert sweep.main(argv) == 0
    assert "| Entry |" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        sweep.main([*argv, "--min-age-hours", "0"])
    assert exc.value.code == 2


def test_hardlinks_in_directory_reclaim_while_preserving_outside_link(inventory):
    """Defect class (#3198): hard-linked files inside ended scratch blocked reclamation."""
    path, outside = inventory.make(), inventory.root.parent / f"outside-hl-{inventory.root.name}"
    try:
        for dst in (path / "second-link", outside):
            os.link(path / "payload", dst)
        os.utime(path, (time.time() - 86400, time.time() - 86400))
        assert inventory.run(apply=True)["rows"][0]["decision"] == "quarantined" and not path.exists()
        assert inventory.run(apply=True, quarantine_s=1e-6)["purged_entries"] == 1 and outside.read_bytes() == b"x" * 8192
    finally:
        outside.unlink(missing_ok=True)


def test_foreign_ownership_is_preserved(inventory, monkeypatch):
    path = inventory.make()
    real_uid = os.geteuid()
    monkeypatch.setattr(sweep.os, "geteuid", lambda: real_uid + 1)
    report = inventory.run(apply=True)
    assert path.exists() and report["rows"][0]["reason"] == "foreign_owner"


def test_tree_read_error_is_unknown(inventory, monkeypatch):
    path = inventory.make()
    original = os.listdir

    def unreadable(directory):
        if directory == str(path):
            raise PermissionError("fixture")
        return original(directory)

    monkeypatch.setattr(sweep.os, "listdir", unreadable)
    assert sweep.tree_facts(path)[3] == "tree_unknown"


def test_common_reaper_refuses_unknown_mounts(inventory, monkeypatch):
    from lu_machinery.common import task_scratch

    path = inventory.make()
    info = path.stat()
    monkeypatch.setattr(task_scratch, "mount_points", lambda: None)
    with pytest.raises(task_scratch.ContainmentError, match="mount information unavailable"):
        reap_attributed_temp(
            path,
            temp_root=inventory.root,
            repo_root=inventory.root.parent,
            expected_dev=info.st_dev,
            expected_ino=info.st_ino,
        )
    assert path.exists()


def test_apply_recheck_blocks_directory_replacement(inventory, monkeypatch):
    path = inventory.make()
    calls = 0

    def swap():
        nonlocal calls
        calls += 1
        if calls == 2:
            path.rename(inventory.root / "preserved-original")
            path.mkdir()
            (path / "sentinel").write_text("unrelated data")
        return [], True

    monkeypatch.setattr(sweep, "process_snapshot", swap)
    assert inventory.run(apply=True)["rows"][0]["reason"] == "proof_changed"
    assert (path / "sentinel").exists()


def test_process_snapshot_keeps_known_cwd_when_fds_unknown(tmp_path):
    entry = tmp_path / "14"
    entry.mkdir()
    (entry / "stat").write_text("14 (fixture) S 0")
    (entry / "cwd").symlink_to(tmp_path / "held")
    refs, complete = sweep.process_snapshot(tmp_path)
    assert (14, tmp_path / "held") in refs and not complete


def test_post_rename_process_probe_blocks_reap_and_restores(inventory, monkeypatch):
    path = inventory.make()
    probes = iter([([], True), ([], True)])

    def probe():
        # Third probe: after the rename, a holder shows the quarantined path.
        for result in probes:
            return result
        [quarantine] = inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")
        return [(16, quarantine / path.name / "payload")], True

    monkeypatch.setattr(sweep, "process_snapshot", probe)
    report = inventory.run(apply=True)
    assert report["rows"][0]["reason"] == "quarantine_live_process" and report["rows"][0]["decision"] == "preserve"
    assert (path / "payload").exists() and not list(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*"))


def _fake_holder_probe(tmp_path, monkeypatch, *, output=b"", status=0, sleep=0.0):
    script = tmp_path / "fake-holder-probe.py"
    script.write_text(f"import sys, time\ntime.sleep({sleep!r})\nsys.stdout.buffer.write({output!r})\nsys.exit({status})\n")
    monkeypatch.setenv(sweep.HOLDER_PROBE_ENV, shlex.join([sys.executable, "-I", str(script)]))


@pytest.mark.parametrize(
    "scenario,decision,probe",
    [
        ("holders", "preserve", {"outcome": "complete", "reason": None, "records": 18}),
        ("no_holders", "quarantined", {"outcome": "complete", "reason": None, "records": 16}),
        ("exit_2", "preserve", {"outcome": "failed", "reason": "exit_status_2", "records": 0}),
        ("timeout", "preserve", {"outcome": "failed", "reason": "timeout", "records": 0}),
        ("malformed", "preserve", {"outcome": "failed", "reason": "malformed_output", "records": 0}),
        ("out_of_scope", "preserve", {"outcome": "out_of_scope", "reason": "location_outside_probe_areas", "records": 0}),
        ("whole_host", "quarantined", {"outcome": "complete", "reason": None, "records": 16}),
        ("whole_host_holders", "preserve", {"outcome": "complete", "reason": None, "records": 18}),
        ("unset", "preserve", {"outcome": "unset", "reason": None, "records": 0}),
    ],
)
def test_holder_probe_completes_liveness_only_on_a_clean_run(inventory, tmp_path, monkeypatch, scenario, decision, probe):
    """Defect class: a failed, hung, garbled or out-of-area privileged probe authorizes deletion, or a clean probe's holder is ignored."""
    path = inventory.make()
    # The host's own scan: some process could not be read.
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], False))
    held = f"{path}/a\tb\nc".encode()  # a path splits on the first two tabs only
    # The installed helper emits all five kinds, including paths outside the sweep areas.
    host_records = (
        b"1\troot\t/\0"
        b"1\tcwd\t/opt/example/checkout\0"
        b"1\texe\t/usr/bin/example\0"
        b"1\tfd\t/opt/example/output\0"
        + b"".join(f"1\tmap\t/usr/lib/libexample{i}.so\0".encode() for i in range(12))
    )
    outputs = {
        "holders": b"4242\tfd\t" + held + b"\0" + b"7\tcwd\t/tmp\0" + host_records,
        "no_holders": host_records,
        "malformed": b"4242\tfd\t" + held + b"\0" + b"0\troot\t/\0",
        "out_of_scope": f"4242\tcwd\t{sweep.HOLDER_PROBE_AREAS[1]}/x\0".encode(),  # first helper version: temp paths only
    }
    outputs |= {"whole_host": outputs["no_holders"], "whole_host_holders": outputs["holders"]}
    if scenario != "unset":
        _fake_holder_probe(
            tmp_path, monkeypatch, output=outputs.get(scenario, b""),
            status=2 if scenario == "exit_2" else 0, sleep=30.0 if scenario == "timeout" else 0.0,
        )
    if scenario == "timeout":
        monkeypatch.setattr(sweep, "HOLDER_PROBE_TIMEOUT_S", 0.5)
    if scenario in {"out_of_scope", "whole_host", "whole_host_holders"}:  # as for batch_state
        monkeypatch.setattr(sweep, "HOLDER_PROBE_AREAS", (Path("/var/tmp"),))
    report = inventory.run(apply=True)
    row = report["rows"][0]
    complete = probe["outcome"] == "complete"
    assert report["holder_probe"] == probe and report["process_probe_complete"] is complete
    reason = {
        "holders": "live_process", "whole_host_holders": "live_process",
        "no_holders": "dead_attributed_task", "whole_host": "dead_attributed_task",
    }.get(scenario, "liveness_unknown")
    assert (row["decision"], row["reason"]) == (decision, reason)
    assert row["live_pids"] == ([4242] if reason == "live_process" else [])
    assert path.exists() is (decision == "preserve")


@pytest.mark.parametrize(
    "output",
    [
        b"4242\tfd\t/tmp/x",
        b"4242\t/tmp/x\0",
        b"4242\tsocket\t/tmp/x\0",
        b"+42\tfd\t/tmp/x\0",
        b"0\tfd\t/tmp/x\0",
        b"9" * 5000 + b"\tfd\t/tmp/x\0",
        b"4242\tfd\ttmp/x\0",
        b"4242\tfd\t/tmp/../etc\0",
        b"4242\tfd\t//tmp/x\0",
        b"4242\tfd\t/tmp/x\0\0",
    ],
)
def test_holder_records_refuse_malformed_output(output):
    """Defect class: a garbled or out-of-contract record parsed as a clean (holder-free) probe."""
    assert sweep._holder_records(output) is None


def test_malformed_specific_run_never_falls_back_to_finished_parent(inventory):
    path = inventory.make(name="impl-8755-r2-probe")
    (inventory.tasks / "impl-8755-r2.json").write_text("incomplete state")
    row = inventory.run(apply=True)["rows"][0]
    assert row["task"] == "impl-8755-r2" and row["reason"] == "task_not_settled"
    assert path.exists()


def test_socket_endpoint_is_preserved_even_without_fd_path_reference(inventory, monkeypatch):
    path = inventory.make()
    monkeypatch.chdir(path)
    try:
        endpoint = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except PermissionError as error:
        pytest.skip(f"this sandbox forbids AF_UNIX socket creation: {error}")
    with endpoint:
        endpoint.bind("endpoint")
        report = inventory.run(apply=True)
        assert path.exists() and report["rows"][0]["reason"] == "special_file"
        assert report["bytes_reclaimed"] == 0


def test_live_listener_is_named_and_a_closed_one_reclaims(inventory, monkeypatch):
    """A listening socket is reported as live_socket; once closed, its leftover dead socket no longer pins ended scratch."""
    path = inventory.make()
    try:
        endpoint = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except PermissionError as error:
        pytest.skip(f"this sandbox forbids AF_UNIX socket creation: {error}")
    try:
        endpoint.bind(str(path / "s"))
    except OSError:  # path longer than sun_path
        monkeypatch.chdir(path)
        endpoint.bind("s")
    endpoint.listen()
    try:
        report = inventory.run(apply=True)
        assert path.exists() and report["rows"][0]["reason"] == "live_socket"
        assert report["bytes_reclaimed"] == 0
    finally:
        endpoint.close()
    old = time.time() - 86400
    for node in (path / "s", path):
        os.utime(node, (old, old), follow_symlinks=False)
    report = inventory.run(apply=True)
    assert not path.exists() and report["rows"][0]["decision"] == "quarantined"
    assert report["rows"][0]["reason"] == "dead_attributed_task"


def test_unreadable_listener_table_keeps_a_socket_tree_held(inventory, monkeypatch, tmp_path):
    path = inventory.make()
    try:
        endpoint = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except PermissionError as error:
        pytest.skip(f"this sandbox forbids AF_UNIX socket creation: {error}")
    monkeypatch.chdir(path)
    with endpoint:
        endpoint.bind("endpoint")
        endpoint.listen()
        monkeypatch.setattr("lu_machinery.hygiene.tmp_sweep._NET_UNIX", tmp_path / "missing")
        report = inventory.run(apply=True)
        assert path.exists() and report["rows"][0]["reason"] == "special_file"


def _bind(path: Path, kind: int) -> socket.socket:
    """A Unix socket bound at ``path``, reached by a short name (``sun_path`` is limited)."""
    endpoint = socket.socket(socket.AF_UNIX, kind)
    here = os.open(".", os.O_RDONLY)
    try:
        os.chdir(path.parent)
        endpoint.bind(path.name)
    finally:
        os.fchdir(here)
        os.close(here)
    return endpoint


def test_settled_task_scratch_is_not_pinned_by_dead_endpoints(inventory, monkeypatch):
    """Defect class (#3080): a closed socket or an idle FIFO kept a settled task's scratch forever."""

    def scratch(task_id: str) -> Path:
        path = inventory.root / task_id
        path.mkdir()
        info = path.lstat()
        (inventory.tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "status": "done", "finished_at": "2020-01-01T00:00:00Z",
            "task_scratch": {"path": str(path), "dev": info.st_dev, "ino": info.st_ino},
        }))
        return path

    dead = scratch("task-dead")
    os.mkfifo(dead / "pipe")
    _bind(dead / "closed", socket.SOCK_STREAM).close()
    # Bound but not listening: the listener table alone would call this one dead.
    bound = scratch("task-bound")
    stream = scratch("task-stream")
    with _bind(bound / "datagram", socket.SOCK_DGRAM), _bind(stream / "stream", socket.SOCK_STREAM):
        old = time.time() - 86400
        for node in inventory.root.rglob("*"):
            os.utime(node, (old, old), follow_symlinks=False)

        def decisions(**kwargs):
            report = inventory.run(settled_task_only=True, **kwargs)
            return {row["name"]: (row["decision"], row["reason"]) for row in report["rows"]}

        kept = ("preserve", "special_file")
        with monkeypatch.context() as unknown:
            unknown.setattr(sweep, "socket_unbound", lambda _node: False)
            assert decisions(apply=True) == {"task-dead": kept, "task-bound": kept, "task-stream": kept}
        assert decisions(apply=True) == {
            "task-dead": ("quarantined", "dead_attributed_task"), "task-bound": kept, "task-stream": kept,
        }
        assert bound.is_dir() and not dead.exists()

        real_time = time.time
        monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: real_time() + 8 * 86400))
        assert inventory.run(settled_task_only=True, apply=True)["purged_entries"] == 1


def test_settled_task_scratch_skips_the_quarantine_window_and_collected_files_stay(inventory, monkeypatch):
    """Defect class (#3169): a finished task's scratch filled the disk for 7 more days in quarantine.

    Only the recorded scratch loses that window, and one with audio, PDFs or e-books is kept for its owner. The
    12-hour floor stays: right after its end a task is not settled yet, and settlement still reads the scratch.
    """

    def scratch(task_id: str, name: str, size: int, *, recorded: bool = True, hours: int = 13) -> Path:
        path = inventory.root / task_id
        (path / name).parent.mkdir(parents=True)
        (path / name).write_bytes(b"x" * size)
        info = path.lstat()
        (inventory.tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "status": "done", "finished_at": "2020-01-01T00:00:00Z",
            **({"task_scratch": {"path": str(path), "dev": info.st_dev, "ino": info.st_ino}} if recorded else {}),
        }))
        for entry in (*path.rglob("*"), path):
            os.utime(entry, (time.time() - hours * 3600,) * 2)
        return path

    plain = scratch("task-plain", "log.txt", 8192)
    fixture = scratch("task-fixture", "run/book.pdf", 8)
    package = scratch("task-package", "venv/site-packages/plot/home.pdf", 8192)
    audio = scratch("task-audio", "clips/One.MP3", 8192)
    unrecorded = scratch("task-unrecorded", "log.txt", 8192, recorded=False)
    unsettled = scratch("task-unsettled", "task-services.txt", 8192, hours=11)

    first = inventory.run(settled_task_only=True, apply=True)
    assert {row["name"]: (row["decision"], row["reason"]) for row in first["rows"]} == {
        "task-plain": ("quarantined", "dead_attributed_task"),
        "task-fixture": ("quarantined", "dead_attributed_task"),
        "task-package": ("quarantined", "dead_attributed_task"),
        "task-audio": ("preserve", "collected_files"),
        "task-unrecorded": ("quarantined", "dead_attributed_task"),
        "task-unsettled": ("preserve", "too_young"),
    }
    [kept] = sweep.summarize(first)["collected_files"]
    assert kept["task"] == "task-audio" and kept["bytes"] >= 8192

    # The next run, still far inside the seven days.
    real_time = time.time
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: real_time() + 1800))
    second = inventory.run(settled_task_only=True, apply=True)
    assert second["purged_entries"] == 3 and second["errors"] == 0
    assert second["quarantine_held_entries"] == 1  # the one without a recorded scratch
    assert not any(path.exists() for path in (plain, fixture, package))
    assert (audio / "clips/One.MP3").stat().st_size == 8192 and unsettled.is_dir() and not unrecorded.exists()


def test_scratch_taken_by_a_shorter_manual_age_keeps_the_quarantine_window(inventory, monkeypatch):
    """Defect class (#3169): a manual run with a shorter age deletes scratch that was not quiet for 12 hours."""
    path = inventory.root / "task-recent"
    path.mkdir()
    (path / "task-services.txt").write_text("unit.service\n")
    info = path.lstat()
    (inventory.tasks / "task-recent.json").write_text(json.dumps({
        "task_id": "task-recent", "status": "done", "finished_at": "2020-01-01T00:00:00Z",
        "task_scratch": {"path": str(path), "dev": info.st_dev, "ino": info.st_ino},
    }))
    for entry in (path / "task-services.txt", path):
        os.utime(entry, (time.time() - 2 * 3600,) * 2)
    [row] = inventory.run(settled_task_only=True, apply=True, min_age_s=3600)["rows"]
    assert row["decision"] == "quarantined"

    real_time = time.time
    for days, purged in ((1, 0), (8, 1)):
        monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda days=days: real_time() + days * 86400))
        assert inventory.run(settled_task_only=True, apply=True)["purged_entries"] == purged


def test_entry_quarantined_before_the_rule_keeps_its_window_and_its_collected_files(inventory, monkeypatch):
    """Defect class (#3169): new retention code deletes, unseen, what an older sweep promised to hold for days."""
    path = inventory.root / "task-old"
    path.mkdir()
    (path / "clip.wav").write_bytes(b"x" * 8192)
    info = path.lstat()
    (inventory.tasks / "task-old.json").write_text(json.dumps({
        "task_id": "task-old", "status": "done", "finished_at": "2020-01-01T00:00:00Z",
        "task_scratch": {"path": str(path), "dev": info.st_dev, "ino": info.st_ino},
    }))
    for entry in (path / "clip.wav", path):
        os.utime(entry, (time.time() - 13 * 3600,) * 2)
    with monkeypatch.context() as older:  # the sweep before the rule: no look at the files, no key in its record
        older.setattr(sweep, "collected_files", lambda _path: 0)
        append = sweep.Ledger.append
        older.setattr(sweep.Ledger, "append", lambda self, record: append(
            self, {key: value for key, value in record.items() if key != "purge_next_run"}))
        [row] = inventory.run(settled_task_only=True, apply=True)["rows"]
    assert row["decision"] == "quarantined"

    real_time = time.time
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: real_time() + 6 * 86400))
    assert inventory.run(settled_task_only=True, apply=True)["rows"] == []
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: real_time() + 8 * 86400))
    [row] = inventory.run(settled_task_only=True, apply=True)["rows"]
    assert (row["decision"], row["reason"], row["task"]) == ("preserve", "purge_collected_files", "task-old")
    assert (inventory.root / row["quarantine"] / "task-old" / "clip.wav").is_file()


def test_recorded_task_scratch_reclaims_fixture_git_and_hardlinks_while_preserving_guards(
    inventory, monkeypatch, tmp_path
):
    """Defect class: settled dispatcher-recorded task scratch holding pytest .git fixtures or hardlinks is never reclaimed."""

    def make_task_dir(task_id: str, *, record_scratch: bool = True, ino_offset: int = 0) -> Path:
        path = inventory.root / task_id
        path.mkdir()
        (path / "payload").write_bytes(b"x" * 8192)
        old = time.time() - 86400
        for node in (path / "payload", path):
            os.utime(node, (old, old))
        info = path.lstat()
        record: dict[str, object] = {
            "task_id": task_id,
            "status": "done",
            "finished_at": "2020-01-01T00:00:00Z",
        }
        if record_scratch:
            record["task_scratch"] = {
                "path": str(path),
                "dev": info.st_dev,
                "ino": info.st_ino + ino_offset,
            }
        (inventory.tasks / f"{task_id}.json").write_text(json.dumps(record))
        return path

    def age_tree(root: Path) -> None:
        old = time.time() - 86400
        for node in [*sorted(root.rglob("*"), reverse=True), root]:
            os.utime(node, (old, old), follow_symlinks=False)

    outside_dir = Path(tempfile.mkdtemp(prefix="impl-8755-outside-", dir=inventory.root.parent))
    outside_link = outside_dir / "outside-hardlink"
    try:
        # Defect case: matching recorded task_scratch with fixture .git + hardlinks (internal and outside).
        reclaimable = make_task_dir("task-reclaimable")
        (reclaimable / "pytest-of-ops" / "fixture" / ".git").mkdir(parents=True)
        (reclaimable / "pytest-of-ops" / "fixture" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        os.link(reclaimable / "payload", reclaimable / "internal-link")
        os.link(reclaimable / "payload", outside_link)
        age_tree(reclaimable)

        # Control 1: inode mismatch in recorded task_scratch must preserve git_metadata.
        mismatched = make_task_dir("task-mismatched", ino_offset=1)
        (mismatched / ".git").mkdir()
        age_tree(mismatched)

        # Control 2: unrecorded task dir (no task_scratch metadata) must preserve git_metadata.
        unrecorded = make_task_dir("task-unrecorded", record_scratch=False)
        (unrecorded / ".git").mkdir()
        age_tree(unrecorded)

        # Control 3: recorded task_scratch that holds a registered Git worktree must preserve.
        registered = make_task_dir("task-registered")
        (registered / "linked").mkdir()
        age_tree(registered)
        monkeypatch.setattr(sweep, "registered_worktrees", lambda _: {(registered / "linked").resolve()})

        # Control 4: a bound socket in an unrecorded task dir still preserves as special_file.
        with_bound = make_task_dir("task-bound-socket", record_scratch=False)
        bound_sock = _bind(with_bound / "bound.sock", socket.SOCK_STREAM)
        age_tree(with_bound)

        # Control 5: a dead FIFO and closed socket in unrecorded ended task dirs now reclaim.
        with_fifo = make_task_dir("task-fifo", record_scratch=False)
        os.mkfifo(with_fifo / "pipe")
        age_tree(with_fifo)

        with_socket = make_task_dir("task-socket", record_scratch=False)
        _bind(with_socket / "dead.sock", socket.SOCK_STREAM).close()
        age_tree(with_socket)

        try:
            dry = inventory.run(settled_task_only=True)
            dry_rows = {row["name"]: row for row in dry["rows"]}
            assert (dry_rows["task-reclaimable"]["decision"], dry_rows["task-reclaimable"]["reason"]) == (
                "would_reap",
                "dead_attributed_task",
            )
            assert dry_rows["task-reclaimable"]["recorded_task_scratch"] is True
            assert dry_rows["task-mismatched"]["reason"] == "git_metadata"
            assert dry_rows["task-unrecorded"]["reason"] == "git_metadata"
            assert dry_rows["task-registered"]["reason"] == "registered_worktree"
            assert dry_rows["task-bound-socket"]["reason"] == "special_file"
            assert dry_rows["task-fifo"]["decision"] == "would_reap"
            assert dry_rows["task-socket"]["decision"] == "would_reap"

            applied = inventory.run(settled_task_only=True, apply=True)
            applied_rows = {row["name"]: row for row in applied["rows"]}
            assert applied["errors"] == 0
            assert applied_rows["task-reclaimable"]["decision"] == "quarantined"
            assert applied_rows["task-fifo"]["decision"] == "quarantined"
            assert applied_rows["task-socket"]["decision"] == "quarantined"
            assert not reclaimable.exists() and not with_fifo.exists() and not with_socket.exists()
            assert all(p.is_dir() for p in (mismatched, unrecorded, registered, with_bound))

            purged = inventory.run(settled_task_only=True, apply=True, quarantine_s=1e-6)
            purged_rows = {row["name"]: row for row in purged["rows"] if row.get("ledger_id")}
            assert purged["errors"] == 0
            assert purged_rows["task-reclaimable"]["decision"] == "purged"
            assert purged["purged_entries"] == 3
            assert outside_link.read_bytes() == b"x" * 8192
        finally:
            bound_sock.close()
    finally:
        shutil.rmtree(outside_dir, ignore_errors=True)


def test_alternates_walk_skips_file_stats_but_reads_nested_borrowers(tmp_path, monkeypatch):
    objects = tmp_path / "nested" / ".git" / "objects"
    (objects / "info").mkdir(parents=True)
    target = tmp_path / "donor"
    alt = objects / "info" / "alternates"
    alt.write_text(f"{target}\n")
    payload = tmp_path / "nested" / "payload"
    payload.touch()
    original = os.DirEntry.stat
    stats = []

    def observe(entry, **kwargs):
        stats.append(entry.name)
        return original(entry, **kwargs)

    monkeypatch.setattr(os.DirEntry, "stat", observe)
    assert sweep.borrowed_object_targets(tmp_path) == ([(alt, target)], True)
    assert payload.name not in stats
    alt.unlink()
    alt.symlink_to(payload)
    assert sweep.borrowed_object_targets(tmp_path) == ([], False)


def test_process_snapshot_collapses_repeated_mappings_per_holder(tmp_path):
    held = tmp_path / "mapped"
    for pid in (11, 12):
        proc = tmp_path / str(pid)
        (proc / "fd").mkdir(parents=True)
        (proc / "stat").write_text(f"{pid} (fixture) S 0")
        (proc / "cwd").symlink_to(tmp_path)
        (proc / "fd" / "3").symlink_to(held)
        (proc / "maps").write_text(f"7f00-7f01 r--s 00000000 08:01 42 {held}\n" * 10)
    refs, complete = sweep.process_snapshot(tmp_path)
    assert complete
    assert sorted(pid for pid, path in refs if path == held) == [11, 12]


def test_purge_checks_borrowers_once_without_a_second_walk_for_empty_discovery(inventory, monkeypatch):
    inventory.make()
    assert inventory.run(apply=True)["quarantined_entries"] == 1
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
    scans = []
    original = sweep.borrowed_object_targets

    def observe(root, extra_roots):
        scans.append(root)
        return original(root, extra_roots)

    monkeypatch.setattr(sweep, "borrowed_object_targets", observe)
    assert inventory.run()["purgeable_entries"] == 1
    assert scans == [inventory.root]
    scans.clear()
    assert inventory.run(apply=True)["purged_entries"] == 1
    assert scans == [inventory.root]


def test_scheduled_sweep_keeps_all_four_results_after_failure(monkeypatch, capsys):
    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise OSError("private name")
        return {"process_probe_complete": True, "task_inventory_complete": True, "errors": 0}

    monkeypatch.setattr(sweep, "sweep", run)
    monkeypatch.setattr(sweep, "summarize", lambda report: report)
    assert sweep.main(["scheduled", "--apply"]) == 1
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["part"] for row in rows] == ["temp", "worker-scratch", "worker-scratch-preview", "batch-scratch"]
    assert [row["process_probe_complete"] and row["task_inventory_complete"] for row in rows] == [False, True, True, True]
    assert [call["apply"] for call in calls] == [True, True, False, True]
    assert calls[0]["agy"] and calls[0]["scratch"] == sweep.ScratchPolicy()
    assert calls[1]["settled_task_only"] and calls[1]["temp_root"] == calls[2]["temp_root"] == Path("/var/tmp")
    assert calls[2]["scratch"] == sweep.ScratchPolicy(7 * 86400, 7 * 86400)
    assert calls[3]["batch_state"]


def test_no_borrower_scan_for_held_tree_but_apply_checks_plain_donor_after_fingerprint(inventory, monkeypatch):
    donor = inventory.make()
    held = [(1, donor)]
    monkeypatch.setattr(sweep, "process_snapshot", lambda: (list(held), True))
    scans = []
    original = sweep.borrowed_object_targets
    borrower = inventory.root / "borrower" / "objects" / "info" / "alternates"

    def observe(root, extra_roots):
        scans.append(root)
        return original(root, extra_roots)

    monkeypatch.setattr(sweep, "borrowed_object_targets", observe)
    assert inventory.run()["rows"][0]["reason"] == "live_process"
    assert scans == []
    held.clear()
    fingerprint = sweep.tree_fingerprint

    def start_borrowing(path):
        result = fingerprint(path)
        borrower.parent.mkdir(parents=True, exist_ok=True)
        borrower.write_text(str(donor) + "\n")
        return result

    monkeypatch.setattr(sweep, "tree_fingerprint", start_borrowing)
    assert inventory.run(apply=True)["rows"][0]["reason"] == "borrowed_git_objects"
    assert donor.is_dir() and scans == [inventory.root]


@pytest.mark.parametrize("reason", ["too_young", "live_process", "task_reference", "task_not_settled", "unattributed"])
def test_scheduled_holds_skip_tree_and_git(inventory, monkeypatch, reason):
    path = inventory.make(status="running" if reason == "task_not_settled" else "done")
    if reason == "too_young":
        os.utime(path, None)
    if reason == "live_process":
        monkeypatch.setattr(sweep, "process_snapshot", lambda: ([(42, path)], True))
    if reason == "task_reference":
        (inventory.tasks / "active.json").write_text(json.dumps({
            "task_id": "active", "status": "running", "cwd": str(path),
        }))
    if reason == "unattributed":
        (inventory.tasks / "impl-8755.json").unlink()

    def unexpected(*args, **kwargs):
        pytest.fail("walked a held directory")

    monkeypatch.setattr(sweep, "tree_facts", unexpected)
    monkeypatch.setattr(sweep, "borrowed_object_targets", unexpected)
    result = inventory.run(settled_task_only=True, _skip_held_trees=True)
    assert [(row["decision"], row["reason"]) for row in result["rows"]] == [("preserve", reason)]


def test_purge_recent_write_skips_borrower_scan(inventory, monkeypatch):
    path = inventory.make()
    with monkeypatch.context() as clock:
        clock.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() - 60))
        assert inventory.run(apply=True)["quarantined_entries"] == 1
    held = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")) / path.name
    (held / "new").write_text("changed")
    monkeypatch.setattr(sweep, "borrowed_object_targets", lambda *_: pytest.fail("walked borrowers"))
    row = inventory.run(apply=True, quarantine_s=1)["rows"][0]
    assert row["reason"] == "purge_recent_write" and held.is_dir()


def test_purge_rechecks_borrower_created_during_tree_scan(inventory, monkeypatch):
    path = inventory.make()
    assert inventory.run(apply=True)["quarantined_entries"] == 1
    held = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")) / path.name
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
    facts = sweep.tree_facts

    def start_borrowing(location, **kwargs):
        result = facts(location, **kwargs)
        if location == held:
            alt = inventory.root / "borrower" / "objects" / "info" / "alternates"
            alt.parent.mkdir(parents=True, exist_ok=True)
            alt.write_text(str(held) + "\n")
        return result

    monkeypatch.setattr(sweep, "tree_facts", start_borrowing)
    report = inventory.run(apply=True)
    assert held.is_dir() and report["rows"][0]["reason"] == "purge_borrowed_git_objects"


def test_deep_write_in_quarantine_vetoes_before_git(inventory, monkeypatch):
    held = inventory.make()
    (held / ".git").mkdir()
    intent = sweep.build_manifest(held, digest_limit=8192) | {"git_checked": True, "kind": "directory"}
    entry = SimpleNamespace(
        state="quarantined", location=held, original=held.with_name("before"),
        intent=intent, confirmed_at=time.time() - 60,
    )
    (held / "payload").write_text("new bytes")
    monkeypatch.setattr(sweep, "_find_git_repos", lambda *a, **k: pytest.fail("walked Git repositories"))
    assert sweep.purge_problem(entry, inventory.tasks) == "purge_recent_write"


def test_purge_rechecks_holder_after_borrower_scan(inventory, monkeypatch):
    path = inventory.make()
    assert inventory.run(apply=True)["quarantined_entries"] == 1
    held = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")) / path.name
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
    holders = []
    monkeypatch.setattr(sweep, "process_snapshot", lambda: (list(holders), True))
    manifest = sweep.build_manifest

    def start_using(location, **kwargs):
        result = manifest(location, **kwargs)
        holders.append((42, held / "payload"))
        return result

    monkeypatch.setattr(sweep, "build_manifest", start_using)
    result = inventory.run(apply=True)
    assert held.is_dir() and result["rows"][0]["reason"] == "purge_live_process"


@pytest.mark.parametrize("event", ["one_batch", "late_borrower", "expired_batch"])
def test_due_purges_share_only_a_fresh_batch_of_borrower_and_holder_proofs(inventory, monkeypatch, event):
    for index in range(20):
        inventory.make(f"impl-8755-{index:02}")
    assert inventory.run(apply=True)["quarantined_entries"] == 20
    directory = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*"))
    held = sorted(directory.iterdir())
    clock = [0]
    monkeypatch.setattr(sweep, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
    facts, reap = sweep.tree_facts, sweep.reap_attributed_temp
    visits, walks, probes = [], [], []

    def observe_tree(path, **kwargs):
        if path.parent == directory:
            visits.append(path)
        return facts(path, **kwargs)

    def borrowers(*args):
        walks.append(clock[0])
        if event == "late_borrower" and len(visits) == len(held):
            return [(inventory.root / "borrower", visits[0])], True
        return [], True

    def snapshot(path):
        if path.parent == directory:
            probes.append(clock[0])
        holders = [(42, held[-1])] if clock[0] > 600 else []
        return holders, True, sweep.HolderProbe("unset")

    def delete(path, **kwargs):
        reap(path, **kwargs)
        if event == "expired_batch":
            clock[0] = 599 if not clock[0] else 601

    monkeypatch.setattr(sweep, "tree_facts", observe_tree)
    monkeypatch.setattr(sweep, "borrowed_object_targets", borrowers)
    monkeypatch.setattr(sweep, "liveness_snapshot", snapshot)
    monkeypatch.setattr(sweep, "reap_attributed_temp", delete)
    report = inventory.run(apply=True)
    if event == "late_borrower":
        assert visits[0].is_dir() and report["rows"][0]["reason"] == "purge_borrowed_git_objects"
    if event == "expired_batch":
        assert held[-1].is_dir() and report["rows"][-1]["reason"] == "purge_live_process"
    assert report["purged_entries"] == (20 if event == "one_batch" else 19)
    assert walks == probes == ([0, 601] if event == "expired_batch" else [0])


def test_purge_keeps_write_during_borrower_refresh_after_slow_manifest(inventory, monkeypatch):
    path = inventory.make()
    assert inventory.run(apply=True)["quarantined_entries"] == 1
    held = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")) / path.name
    clock = 0
    manifest = sweep.build_manifest

    def slow_manifest(location, **kwargs):
        nonlocal clock
        result = manifest(location, **kwargs)
        clock = 601
        return result

    def borrowers(*args):
        if clock:
            (held / "payload").write_text("new work")
        return [], True

    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
    monkeypatch.setattr(sweep, "monotonic", lambda: clock)
    monkeypatch.setattr(sweep, "build_manifest", slow_manifest)
    monkeypatch.setattr(sweep, "borrowed_object_targets", borrowers)
    report = inventory.run(apply=True)
    assert report["purged_entries"] == 0
    assert (held / "payload").read_text() == "new work"
    assert report["rows"][0]["reason"] in {"purge_recent_write", "purge_manifest_changed"}


@pytest.mark.parametrize("filesystem,days", [("tmpfs", 1), ("ext4", 7), (None, 7)])
def test_quarantine_at_25_hours_uses_its_filesystem(inventory, monkeypatch, capsys, filesystem, days):
    from lu_machinery.storage import topology

    inventory.make()
    assert inventory.run(apply=True)["quarantined_entries"] == 1
    monkeypatch.setattr(topology, "_fs_type_for_path", lambda root: filesystem if root == inventory.root else None)
    now = time.time() + 25 * 3600
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now))
    assert sweep.main(["quarantine", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)
    assert sweep.parse_iso(row["purge_after"]) - sweep.parse_iso(row["quarantined_at"]) == days * 86400
    assert inventory.run(quarantine_s=7 * 86400)["purgeable_entries"] == 0
    preview = inventory.run()
    assert preview["quarantine_days"] == days
    assert preview["purgeable_entries"] == (1 if days == 1 else 0)
    assert inventory.run(apply=True)["purged_entries"] == preview["purgeable_entries"]


def test_scheduled_worker_matches_full_scan_and_inspects_held_tree_at_three(tmp_path, monkeypatch, capsys):
    """The worker policy must keep both thresholds and revisit hourly holds during the full inventory."""
    from datetime import UTC, datetime

    from lu_machinery.dispatcher import session_retention
    from lu_machinery.hygiene import pytest_retention

    root = tmp_path / "worker"
    root.mkdir()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    held = root / "held"
    held.mkdir()
    (held / "nested").mkdir()
    (root / "old").mkdir()
    (root / "ssh-protected").mkdir()
    for i in range(381):
        name = f"job-{i}"
        (root / name).mkdir()
        (tasks / f"{name}.json").write_text(json.dumps({"task_id": name, "status": "running"}))
    monkeypatch.setattr(pytest_retention, "scratch_scan_roots", list)
    monkeypatch.setattr(session_retention, "expire_kept_sessions_dir", lambda **kwargs: {"errors": 0})
    clock = datetime.fromtimestamp(held.stat().st_ctime, UTC).replace(hour=3).timestamp() + 3 * 86400
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: clock))
    monkeypatch.setattr(sweep, "_VAR_TMP", root)
    monkeypatch.setattr(sweep, "SYSTEM_TEMP_AREAS", (root,))
    monkeypatch.setattr(sweep, "protected_roots", set)
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([(42, held)], True))
    monkeypatch.setattr(sweep, "registered_worktrees", lambda _: set())
    monkeypatch.setattr(sweep, "state_root", lambda: tmp_path)
    monkeypatch.delenv(sweep.HOLDER_PROBE_ENV, raising=False)

    def inventory(**kwargs):
        report = sweep.sweep(task_root=tasks, repo_root=tmp_path, **kwargs)
        return {r["name"]: (r["decision"], r["reason"]) for r in report["rows"]}

    expected = inventory(temp_root=root, scratch=sweep.ScratchPolicy(23 * 3600, 23 * 3600))
    assert len(expected) == 384
    assert expected["old"] == ("would_reap", "unattributed_scratch")
    assert expected["held"] == ("preserve", "live_process")
    seen = []
    facts = sweep.tree_facts

    def trace(path, **kwargs):
        seen.append(path)
        return facts(path, **kwargs)

    def run(part, **kwargs):
        if part == "worker-scratch":
            assert kwargs["temp_root"] == root
            assert kwargs["scratch"] == sweep.ScratchPolicy(23 * 3600, 23 * 3600)
            assert inventory(**kwargs) == expected
        return {"errors": 0, "task_inventory_complete": True, "process_probe_complete": True}

    monkeypatch.setattr(sweep, "tree_facts", trace)
    monkeypatch.setattr(sweep, "_scheduled_summary", run)
    for hour in (4, 3):
        clock += (hour - datetime.fromtimestamp(clock, UTC).hour) * 3600
        seen.clear()
        assert sweep.main(["scheduled", "--worker-scratch-hours", "23"]) == 0
        parts = [json.loads(line)["part"] for line in capsys.readouterr().out.splitlines()]
        assert parts == ["temp", "worker-scratch", "batch-scratch"]
        assert (held in seen) == (hour == 3)


def test_incomplete_process_probe_holds_before_git_walk(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    visits = []
    monkeypatch.setattr(sweep, "_find_git_repos", lambda path, **kwargs: (visits.append(path) or [], None))
    row = sweep.classify_path(
        tmp_path, tasks=sweep.TaskInventory({}, frozenset(), True), references=[], process_complete=False,
        managed=set(), worktrees=set(), now=tmp_path.stat().st_ctime + 86400 * 3, min_age_s=3600,
        scratch=sweep.ScratchPolicy(), skip_held_trees=True,
    )
    assert (row["decision"], row["reason"]) == ("preserve", "liveness_unknown")
    assert visits == []


def test_receipt_paths_need_one_decode_but_still_protect_an_unsettled_task(tmp_path, monkeypatch):
    receipt = tmp_path / "example.write-boundary.json"
    held = tmp_path / "held"
    receipt.write_text(json.dumps({"schema": "receipt", "task_id": "example", "path": str(held)}))
    decode = sweep.json_depth.loads
    parsed = []

    def observe(data, **options):
        record = decode(data, **options)
        parsed.append(record)
        return record

    monkeypatch.setattr(sweep.json_depth, "loads", observe)
    inventory = sweep.load_tasks(tmp_path)
    assert inventory.complete and held in inventory.references
    assert len(parsed) == 1
    receipt.write_text('{"schema":"receipt","task_id":"example","bad":NaN}')
    assert not sweep.load_tasks(tmp_path).complete


def test_three_part_command_withholds_success_on_each_incomplete_probe(monkeypatch, capsys):
    """The unit uses exit zero to mark all three parts, so a failed probe must block the marks."""
    for field in ("process_probe_complete", "task_inventory_complete"):
        def incomplete(part, *, missing=field, **kwargs):
            result = {"errors": 0, "task_inventory_complete": True, "process_probe_complete": True}
            if part == "worker-scratch":
                result[missing] = False
            return result

        monkeypatch.setattr(sweep, "_scheduled_summary", incomplete)
        assert sweep.main(["scheduled", "--worker-scratch-hours", "23", "--apply"]) == 1
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [row["part"] for row in rows] == ["temp", "worker-scratch", "batch-scratch"]
        assert [row[field] for row in rows] == [True, False, True]


def test_task_refresh_coalesces_log_and_record_without_missing_a_new_hold(tmp_path, monkeypatch):
    record = tmp_path / "changing.json"
    record.write_text(json.dumps({"task_id": "changing", "agent": "agy", "status": "done", "session_id": "prior"}))
    assert sweep.load_tasks(tmp_path).complete
    changed = {"task_id": "changing", "agent": "agy", "status": "running", "session_id": "now", "cwd": "/tmp/new-hold"}
    reads = []
    original = Path.read_bytes

    def observe(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", observe)
    record.write_text(json.dumps(changed))
    (tmp_path / "changing.log").write_text("changed")
    current = sweep.load_tasks(tmp_path)
    assert current.complete and Path("/tmp/new-hold") in current.references
    assert current.records["changing"]["agy_session"] == "now" and reads == [record]


def test_hourly_collected_hold_stops_hashing_and_keeps_git_precedence(inventory, monkeypatch):
    path = inventory.make()
    for i in range(12):
        (path / f"{i}.pdf").write_bytes(b"z" * 2048)
    git = path / ".git"
    git.mkdir()
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 3 * 86400))
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [])
    read = sweep._git_blob_sha1_fd
    hashed = []

    def observe(fd, name, dev):
        hashed.append(name)
        return read(fd, name, dev)

    monkeypatch.setattr(sweep, "_git_blob_sha1_fd", observe)
    assert inventory.run(_skip_held_trees=True)["rows"][0]["reason"] == "git_metadata"
    assert not hashed
    git.rmdir()
    held = inventory.run(_skip_held_trees=True)["rows"][0]
    assert (held["decision"], held["reason"]) == ("preserve", "collected_files")
    assert len(hashed) == 1
    assert sweep.collected_files(path) == 12
    monkeypatch.setattr(sweep, "_git_blob_in_clones", lambda oids, clones: oids)
    assert inventory.run(_skip_held_trees=True)["rows"][0]["decision"] == "would_reap"


def test_unborn_git_fixture_needs_one_head_probe_and_still_checks_worktrees(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", "--template=", str(tmp_path)], check=True)
    calls = []
    run = sweep._git_run

    def observe(path, *args):
        calls.append(args[0])
        return run(path, *args)

    monkeypatch.setattr(sweep, "_git_run", observe)
    assert sweep._find_git_repos(tmp_path) == ([tmp_path], None)
    assert calls.count("worktree") == 1 and len(calls) == 2
    (tmp_path / ".git" / "HEAD").write_text("invalid\n")
    assert sweep._find_git_repos(tmp_path) == ([], "git_metadata")


def test_scheduled_holds_batch_git_blob_checks_without_probing_each_fixture(inventory, monkeypatch):
    paths = [inventory.make(name=f"impl-8755-{i}") for i in range(3)]
    for i, path in enumerate(paths):
        subprocess.run(["git", "init", "-q", "--template=", str(path)], check=True)
        (path / "media").mkdir()
        (path / "media" / "collected.pdf").write_bytes(bytes([i]) * 2048)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 3 * 86400))
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [])
    queries, commands = [], []
    run = sweep._git_run

    def observe(path, *args):
        commands.append(path)
        return run(path, *args)

    monkeypatch.setattr(sweep, "_git_run", observe)
    monkeypatch.setattr(sweep, "_git_blob_in_clones", lambda oids, clones: queries.append(set(oids)) or set())
    reference = [(row["decision"], row["reason"]) for row in inventory.run()["rows"]]
    queries.clear()
    commands.clear()
    result = inventory.run(_skip_held_trees=True)
    assert [(row["decision"], row["reason"]) for row in result["rows"]] == reference == [
        ("preserve", "collected_files")
    ] * 3
    assert len(queries) == 1 and len(queries[0]) == 3 and not commands
    config = paths[0] / ".git" / "config"
    original = config.read_bytes()
    config.write_bytes(original + b"bad config line!\n")
    assert inventory.run(_skip_held_trees=True)["rows"][0]["reason"] == "git_metadata"
    config.write_bytes(original)
    commands.clear()
    for path in paths:
        (path / "media" / "collected.pdf").unlink()
    allowed = inventory.run(_skip_held_trees=True)
    assert all(row["decision"] == "would_reap" for row in allowed["rows"])
    assert set(commands) == set(paths)


def test_incomplete_borrower_scan_holds_plain_bare_repos_without_git(inventory, monkeypatch):
    path = inventory.make()
    bare = path / "nested.git"
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(bare)], check=True)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 3 * 86400))
    monkeypatch.setattr(sweep, "borrowed_object_targets", lambda *args: ([], False))
    calls = []
    run = sweep._git_run

    def observe(path, *args):
        calls.append(path)
        return run(path, *args)

    monkeypatch.setattr(sweep, "_git_run", observe)
    for apply in (False, True):
        held = inventory.run(_skip_held_trees=True, apply=apply)["rows"][0]
        assert (held["decision"], held["reason"]) == ("preserve", "borrowed_objects_unknown")
        assert not calls and bare.is_dir()


_NET_UNIX_HEADER = "Num       RefCount Protocol Flags    Type St Inode Path\n"


def _net_unix_row(flags: int, inode: int, path: str | None) -> str:
    """One /proc/net/unix row as the kernel prints it."""
    row = f"0000000000000000: 00000002 00000000 {flags:08X} 0001 01 {inode:5d}"
    return row + (f" {path}" if path is not None else "") + "\n"


@pytest.mark.parametrize(
    "table",
    [
        "",
        "not a header\n",
        "Num\n",
        _NET_UNIX_HEADER + "0000: 00000002 00000000 zzzz 0001 01 1 /x\n",
        _NET_UNIX_HEADER + "short line\n",
        _NET_UNIX_HEADER,
        _NET_UNIX_HEADER.rstrip("\n"),
        _NET_UNIX_HEADER + "0000000000000000: 00000002 00000000 00010000 0001 01 12345",
        _NET_UNIX_HEADER + _net_unix_row(0, 1, "/run/a") + "0000000000000000: 00000002 00000000 00010000 0001 01 12",
        _NET_UNIX_HEADER + _net_unix_row(0x10000, 1, "/run/a").rstrip("\n"),
        _NET_UNIX_HEADER + "0000000000000000: 00000002 00000000 00010000 0001 01 /srv/review-4004/s\n",
        _NET_UNIX_HEADER + _net_unix_row(0x10000, 1, "/run/a\nb"),
    ],
)
def test_malformed_listener_table_is_unknown(tmp_path: Path, table: str) -> None:
    """Defect class: truncated or malformed /proc/net/unix parsed as an empty listener set."""
    net_unix = tmp_path / "unix"
    net_unix.write_text(table, encoding="utf-8")
    assert sweep.listening_socket_paths(net_unix) is None


def test_listener_table_parsing_keeps_only_bound_listening_paths(tmp_path: Path) -> None:
    """Defect class: non-listening sockets misclassified as listeners or valid bound paths dropped."""
    net_unix = tmp_path / "unix"
    net_unix.write_text(
        _NET_UNIX_HEADER
        + _net_unix_row(0x10000, 1, "/run/a b/listen")
        + _net_unix_row(0, 2, "/run/connected")
        + _net_unix_row(0x10000, 3, "@abstract")
        + _net_unix_row(0x10000, 4, None)
        + _net_unix_row(0x10000, 5, "rel/sock")
        + _net_unix_row(0x10000, 6, " lead")
        + _net_unix_row(0x10001, 7, "/run/flagged"),
        encoding="utf-8",
    )
    paths = sweep.listening_socket_paths(net_unix)
    assert paths is not None
    assert {"/run/a b/listen", "@abstract", "rel/sock", " lead", "/run/flagged"} <= paths
    assert "/run/connected" not in paths


@pytest.mark.parametrize(
    "bound",
    ["s", "./s", "deep/../s", "deep//s", "../review-4004/s", "/srv/../srv/review-4004/s", " s", "@s"],
)
def test_equivalent_spellings_of_a_listener_path_hold_the_node(tmp_path: Path, bound: str) -> None:
    """Defect class: relative or non-canonical listener spellings miss a bound socket node."""
    node = tmp_path / "review-4004" / bound.rpartition("/")[2]
    net_unix = tmp_path / "unix"
    net_unix.write_text(_NET_UNIX_HEADER + _net_unix_row(0x10000, 1, bound), encoding="utf-8")
    listeners = sweep.listening_socket_paths(net_unix)
    assert listeners is not None
    if bound.startswith("/"):
        node = Path(os.path.realpath(bound))
    assert sweep.socket_node_listening(node, listeners)
    assert not sweep.socket_node_listening(node.with_name("other"), listeners)


def test_dead_socket_and_pipe_reclaim_while_held_device_collected_and_unclear_stay(inventory, monkeypatch, tmp_path):
    """Defect class (#3198 AC-01): dead sockets/FIFOs pinned ended scratch, while held, device, collected or unclear entries must stay."""
    policy = sweep.ScratchPolicy(min_age_s=3600, quiet_s=3600)
    old = time.time() - 7200

    def make_dir(name: str) -> Path:
        path = inventory.root / name
        path.mkdir()
        (path / "payload").write_bytes(b"p" * 4096)
        return path

    def age_all() -> None:
        for node in [*sorted(inventory.root.rglob("*"), reverse=True), inventory.root]:
            if node != inventory.root:
                os.utime(node, (old, old), follow_symlinks=False)

    dead_sock = make_dir("unattr-dead-sock")
    _bind(dead_sock / "s", socket.SOCK_STREAM).close()

    dead_pipe = make_dir("unattr-dead-pipe")
    os.mkfifo(dead_pipe / "p")

    held_listen = make_dir("unattr-held-listen")
    held_dgram = make_dir("unattr-held-dgram")
    held_conn = make_dir("unattr-held-connected")
    held_rel_conn = make_dir("unattr-held-rel-connected")
    held_pipe = make_dir("unattr-held-pipe")
    os.mkfifo(held_pipe / "p")

    linked_pipe = make_dir("unattr-linked-pipe")
    os.mkfifo(linked_pipe / "p")
    os.link(linked_pipe / "p", linked_pipe / "p2")

    device_dir = make_dir("unattr-device")
    device_marker = device_dir / "devnode"
    device_marker.write_bytes(b"")

    collected_dead = make_dir("unattr-dead-with-pdf")
    _bind(collected_dead / "s", socket.SOCK_STREAM).close()
    (collected_dead / "book.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 2048)

    real_lstat = os.lstat

    def lstat_with_device(p, *args, **kwargs):
        st = real_lstat(p, *args, **kwargs)
        if str(p) == str(device_marker):
            return SimpleNamespace(
                st_mode=stat.S_IFCHR | 0o600, st_dev=st.st_dev, st_ino=st.st_ino, st_nlink=st.st_nlink,
                st_uid=st.st_uid, st_mtime=st.st_mtime, st_ctime=st.st_ctime, st_blocks=0,
            )
        return st

    monkeypatch.setattr(sweep.os, "lstat", lstat_with_device)
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [])

    # Real held sockets: listening stream, bound datagram, and accepted connection whose listener closed.
    s_listen = _bind(held_listen / "listen.sock", socket.SOCK_STREAM)
    s_listen.listen(1)
    s_dgram = _bind(held_dgram / "dgram.sock", socket.SOCK_DGRAM)
    s_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s_srv.bind(str(held_conn / "conn.sock"))
    s_srv.listen(1)
    s_cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s_cli.connect(str(held_conn / "conn.sock"))
    s_acc, _ = s_srv.accept()
    s_srv.close()

    # Relative-bound connected socket whose listener closed: still listed in /proc/net/unix by relative name.
    s_rel_srv = _bind(held_rel_conn / "rel-conn.sock", socket.SOCK_STREAM)
    s_rel_srv.listen(1)
    s_rel_cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s_rel_cli.connect(str(held_rel_conn / "rel-conn.sock"))
    s_rel_acc, _ = s_rel_srv.accept()
    s_rel_srv.close()

    # Real held pipe: opened in this process and discovered via the real /proc/<pid>/fd scan.
    pipe_fd = os.open(held_pipe / "p", os.O_RDONLY | os.O_NONBLOCK)
    try:
        age_all()
        # Use the real /proc/<pid>/fd scan for own processes (complete=True) so the held FIFO is proven from kernel /proc.
        monkeypatch.setattr(sweep, "process_snapshot", lambda: (_REAL_PROCESS_SNAPSHOT()[0], True))
        # Clock past scratch age/quiet even though ctime is fresh.
        now = time.time() + 7200
        monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now))

        # Unreadable process (fake /proc with an unreadable PID dir) keeps dead socket and dead pipe as liveness_unknown.
        bad_proc = tmp_path / "bad-proc"
        (bad_proc / "99999").mkdir(parents=True)
        with monkeypatch.context() as unclear:
            unclear.setattr(sweep, "process_snapshot", lambda: _REAL_PROCESS_SNAPSHOT(bad_proc))
            unclear_rows = {r["name"]: r for r in inventory.run(scratch=policy)["rows"]}
            assert unclear_rows["unattr-dead-sock"]["reason"] == "liveness_unknown"
            assert unclear_rows["unattr-dead-pipe"]["reason"] == "liveness_unknown"

        # Unreadable /proc/net/unix keeps dead socket as special_file.
        with monkeypatch.context() as bad_unix:
            bad_unix.setattr(sweep, "_NET_UNIX", tmp_path / "missing-net-unix")
            bad_rows = {r["name"]: r for r in inventory.run(scratch=policy)["rows"]}
            assert bad_rows["unattr-dead-sock"]["reason"] == "special_file"

        dry = inventory.run(scratch=policy)
        dry_rows = {r["name"]: (r["decision"], r["reason"]) for r in dry["rows"]}
        assert dry_rows["unattr-dead-sock"] == ("would_reap", "unattributed_scratch")
        assert dry_rows["unattr-dead-pipe"] == ("would_reap", "unattributed_scratch")
        assert dry_rows["unattr-held-listen"] == ("preserve", "live_socket")
        assert dry_rows["unattr-held-dgram"] == ("preserve", "special_file")
        assert dry_rows["unattr-held-connected"] == ("preserve", "special_file")
        assert dry_rows["unattr-held-rel-connected"] == ("preserve", "special_file")
        assert dry_rows["unattr-held-pipe"] == ("preserve", "live_process")
        assert os.getpid() in next(r["live_pids"] for r in dry["rows"] if r["name"] == "unattr-held-pipe")
        assert dry_rows["unattr-linked-pipe"] == ("preserve", "special_file")
        assert dry_rows["unattr-device"] == ("preserve", "special_file")
        assert dry_rows["unattr-dead-with-pdf"] == ("preserve", "collected_files")

        applied = inventory.run(scratch=policy, apply=True)
        assert applied["errors"] == 0
        assert applied["quarantined_entries"] == 2
        assert not dead_sock.exists() and not dead_pipe.exists()
        assert all(p.is_dir() for p in (held_listen, held_dgram, held_conn, held_rel_conn, held_pipe, linked_pipe, device_dir, collected_dead))

        # Restore verifies cleanly on a quarantined unattributed folder with a dead socket, then re-quarantine & purge.
        sock_lid = next(r["ledger_id"] for r in applied["rows"] if r["name"] == "unattr-dead-sock")
        restored = sweep.restore(sweep.Ledger(sweep.default_state_dir()), sock_lid)
        assert restored["restored"] is True and restored["verified"] is True and dead_sock.is_dir()

        monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now + 8 * 86400))
        purged = inventory.run(scratch=policy, apply=True)
        assert purged["errors"] == 0 and purged["purged_entries"] == 1 and not dead_pipe.exists()
    finally:
        os.close(pipe_fd)
        for sock in (s_listen, s_dgram, s_acc, s_cli, s_rel_acc, s_rel_cli):
            sock.close()


def test_socket_or_pipe_opened_between_listing_and_removal_stays(inventory, monkeypatch, tmp_path):
    """Defect class (#3198 AC-01): a socket bound or pipe opened between listing and removal must veto quarantine or purge."""
    # Phase 1: socket opened between listing and quarantine apply recheck.
    path = inventory.make(name="impl-8755-race")
    _bind(path / "s", socket.SOCK_STREAM).close()
    old = time.time() - 86400
    for node in (path / "s", path):
        os.utime(node, (old, old), follow_symlinks=False)
    late_sock: list[socket.socket] = []
    calls = 0

    def open_socket_before_apply():
        nonlocal calls
        calls += 1
        if calls == 2:
            (path / "s").unlink()
            sock = _bind(path / "s", socket.SOCK_STREAM)
            sock.listen(1)
            late_sock.append(sock)
        return [], True

    monkeypatch.setattr(sweep, "process_snapshot", open_socket_before_apply)
    try:
        report = inventory.run(apply=True)
        assert report["rows"][0]["decision"] == "preserve"
        assert report["rows"][0]["reason"] == "proof_changed"
        assert path.is_dir()
    finally:
        for sock in late_sock:
            sock.close()

    # Phase 2: pipe opened after a purge batch already populated holders, or /proc/net/unix unreadable before purge.
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], True))
    first = inventory.make(name="impl-8755-aaa")
    second = inventory.make(name="impl-8755-zzz")
    os.mkfifo(second / "p")
    _bind(second / "s", socket.SOCK_STREAM).close()
    for d in (first, second):
        for node in (*d.iterdir(), d):
            os.utime(node, (old, old), follow_symlinks=False)
    # Remove the earlier race folder so only first and second are quarantined.
    shutil.rmtree(path)
    assert inventory.run(apply=True)["quarantined_entries"] == 2
    qdir = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*"))
    held_second = qdir / second.name

    # Open the quarantined FIFO right when the first entry is deleted, after batch.holders is already cached!
    opened_pipe: list[int] = []
    real_reap = sweep.reap_attributed_temp

    def reap_and_open_fifo(target, **kwargs):
        real_reap(target, **kwargs)
        if target.name == first.name and not opened_pipe:
            opened_pipe.append(os.open(held_second / "p", os.O_RDONLY | os.O_NONBLOCK))

    monkeypatch.setattr(sweep, "reap_attributed_temp", reap_and_open_fifo)
    monkeypatch.setattr(sweep, "process_snapshot", lambda: (_REAL_PROCESS_SNAPSHOT()[0], True))
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
    try:
        purged = inventory.run(apply=True)
        rows = {r["name"]: r for r in purged["rows"]}
        assert rows[first.name]["decision"] == "purged"
        assert rows[second.name]["decision"] == "preserve"
        assert rows[second.name]["reason"] == "purge_live_process"
        assert held_second.is_dir()
    finally:
        for fd in opened_pipe:
            os.close(fd)

    # Now close the pipe, but make /proc/net/unix unreadable before purge: dead socket must NOT be purged!
    monkeypatch.setattr(sweep, "reap_attributed_temp", real_reap)
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], True))
    with monkeypatch.context() as bad_unix:
        bad_unix.setattr(sweep, "_NET_UNIX", tmp_path / "missing-unix")
        blocked = inventory.run(apply=True)
        assert blocked["purged_entries"] == 0 and held_second.is_dir()
        assert blocked["rows"][0]["reason"] == "purge_special_file"
    # With /proc/net/unix readable and pipe closed, purge succeeds.
    assert inventory.run(apply=True)["purged_entries"] == 1 and not held_second.exists()


def test_socket_unbound_rejects_non_socket_and_missing(tmp_path):
    """Defect class: AF_UNIX connect returns ECONNREFUSED on regular files and FIFOs too, so socket_unbound must check S_ISSOCK."""
    reg = tmp_path / "regular"
    reg.write_text("not a socket")
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert sweep.socket_unbound(reg) is False
    assert sweep.socket_unbound(fifo) is False
    assert sweep.socket_unbound(tmp_path / "missing") is False
    dead = tmp_path / "dead.sock"
    _bind(dead, socket.SOCK_STREAM).close()
    assert sweep.socket_unbound(dead) is True
    with _bind(tmp_path / "live.sock", socket.SOCK_STREAM), _bind(tmp_path / "dgram.sock", socket.SOCK_DGRAM):
        assert sweep.socket_unbound(tmp_path / "live.sock") is False
        assert sweep.socket_unbound(tmp_path / "dgram.sock") is False


def test_uv_cache_empty_git_marker_reclaims_while_other_git_and_running_workers_stay(inventory, monkeypatch, tmp_path):
    """Defect class (#3198): uv's empty sdists-v<N>/.git marker pinned ended scratch as git_metadata, while real/ambiguous .git and running workers must stay."""
    policy = sweep.ScratchPolicy(min_age_s=3600, quiet_s=3600)
    old = time.time() - 7200
    tag_bytes = b"Signature: 8a477f597d28d172789f06886806bc55\n"

    def make_uv(name: str, *, bucket: str = "sdists-v11", tag: bytes | None = tag_bytes, git_kind: str = "empty") -> Path:
        path = inventory.root / name
        cache = path / "uv-cache"
        sdist = cache / bucket
        sdist.mkdir(parents=True)
        (path / "payload").write_bytes(b"p" * 4096)
        if tag is not None:
            (cache / "CACHEDIR.TAG").write_bytes(tag)
        dot_git = sdist / ".git"
        if git_kind == "empty":
            dot_git.write_bytes(b"")
        elif git_kind == "nonempty":
            dot_git.write_bytes(b"gitdir: /nonexistent\n")
        elif git_kind == "dir":
            dot_git.mkdir()
        elif git_kind == "symlink":
            target = path / "empty-target"
            target.write_bytes(b"")
            dot_git.symlink_to(target)
        return path

    # Reclaimable: valid uv-cache/sdists-v11/.git empty marker (unattributed and alongside a real git repo).
    uv_only = make_uv("uv-only")
    uv_with_repo = make_uv("uv-with-repo")
    repo = uv_with_repo / "version-fixture"
    subprocess.run(["git", "init", "-q", "--template=", str(repo)], check=True, timeout=30)
    (repo / "work.txt").write_text("unpublished\n")

    # Controls that MUST keep git_metadata:
    uv_nonempty = make_uv("uv-nonempty", git_kind="nonempty")
    uv_dir = make_uv("uv-dir", git_kind="dir")
    uv_symlink = make_uv("uv-symlink", git_kind="symlink")
    uv_no_tag = make_uv("uv-no-tag", tag=None)
    uv_bad_tag = make_uv("uv-bad-tag", tag=b"Signature: 00000000000000000000000000000000\n")
    uv_symlink_tag = make_uv("uv-symlink-tag", tag=None)
    (uv_symlink_tag / "real-tag").write_bytes(tag_bytes)
    (uv_symlink_tag / "uv-cache" / "CACHEDIR.TAG").symlink_to(uv_symlink_tag / "real-tag")
    uv_wrong_bucket = make_uv("uv-wrong-bucket", bucket="other-dir")
    outside_empty = inventory.root / "outside-empty-git"
    (outside_empty / "version-fixture").mkdir(parents=True)
    (outside_empty / "version-fixture" / ".git").write_bytes(b"")
    nested_bad_git = make_uv("uv-nested-bad-git")
    (nested_bad_git / "uv-cache" / "sdists-v11" / "pkg" / ".git").mkdir(parents=True)
    # Outer CACHEDIR.TAG above candidate root must never authorize a top-level sdists-v11 folder.
    outer_tag = inventory.root / "CACHEDIR.TAG"
    outer_tag.write_bytes(tag_bytes)
    top_sdist = inventory.root / "sdists-v11"
    top_sdist.mkdir()
    (top_sdist / ".git").write_bytes(b"")

    # Secondary hold: uv marker + unbacked collected file stays collected_files.
    uv_with_pdf = make_uv("uv-with-pdf")
    (uv_with_pdf / "clip.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 2048)

    # Running worker controls (nothing under a running worker's folder is touched):
    running_task = make_uv("running-worker-task")
    (inventory.tasks / "running-worker-task.json").write_text(
        json.dumps({"task_id": "running-worker-task", "status": "running"})
    )
    live_proc_worker = make_uv("live-proc-worker")
    young_worker = make_uv("young-worker")

    for node in [*sorted(inventory.root.rglob("*"), reverse=True)]:
        if young_worker not in (node, *node.parents):
            os.utime(node, (old, old), follow_symlinks=False)

    now = time.time() + 7200
    os.utime(outer_tag, (now - 60, now - 60))
    os.utime(young_worker / "payload", (now - 60, now - 60))
    os.utime(young_worker, (now - 60, now - 60))
    recovery = tmp_path / "recovery"

    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(sweep, "local_git_clones", lambda: [])
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([(4242, live_proc_worker / "payload")], True))

    dry = inventory.run(scratch=policy, recovery_dir=recovery)
    rows = {r["name"]: (r["decision"], r["reason"]) for r in dry["rows"]}
    assert rows["uv-only"] == ("would_reap", "unattributed_scratch")
    assert rows["uv-with-repo"] == ("would_reap", "unattributed_scratch")
    for kept_git in (
        "uv-nonempty", "uv-dir", "uv-symlink", "uv-no-tag", "uv-bad-tag",
        "uv-symlink-tag", "uv-wrong-bucket", "outside-empty-git", "uv-nested-bad-git", "sdists-v11",
    ):
        assert rows[kept_git] == ("preserve", "git_metadata"), kept_git
    assert rows["uv-with-pdf"] == ("preserve", "collected_files")
    assert rows["running-worker-task"] == ("preserve", "task_not_settled")
    assert rows["live-proc-worker"] == ("preserve", "live_process")
    assert rows["young-worker"] == ("preserve", "too_young")

    applied = inventory.run(scratch=policy, recovery_dir=recovery, apply=True)
    assert applied["errors"] == 0 and applied["quarantined_entries"] == 2
    assert not uv_only.exists() and not uv_with_repo.exists()
    # Unpublished work in uv-with-repo/version-fixture was saved to recovery_dir before quarantine.
    assert any(recovery.rglob("manifest.json"))
    # Running workers and all non-uv .git folders stay untouched on disk.
    for untouched in (
        uv_nonempty, uv_dir, uv_symlink, uv_no_tag, uv_bad_tag, uv_symlink_tag, uv_wrong_bucket,
        outside_empty, nested_bad_git, top_sdist, uv_with_pdf, running_task, live_proc_worker, young_worker,
    ):
        assert untouched.is_dir(), untouched.name

    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now + 8 * 86400))
    purged = inventory.run(scratch=policy, recovery_dir=recovery, apply=True)
    assert purged["errors"] == 0 and purged["purged_entries"] == 2


def test_uv_cache_git_marker_mutated_before_apply_stays(inventory, monkeypatch):
    """Defect class (#3198): an empty uv .git marker written between listing and quarantine must veto removal."""
    path = inventory.make(name="impl-8755-uv-race")
    sdist = path / "uv-cache" / "sdists-v11"
    sdist.mkdir(parents=True)
    (path / "uv-cache" / "CACHEDIR.TAG").write_bytes(b"Signature: 8a477f597d28d172789f06886806bc55\n")
    (sdist / ".git").write_bytes(b"")
    old = time.time() - 86400
    for node in [*sorted(path.rglob("*"), reverse=True), path]:
        os.utime(node, (old, old), follow_symlinks=False)
    calls = 0

    def mutate_before_apply():
        nonlocal calls
        calls += 1
        if calls == 2:
            (sdist / ".git").write_bytes(b"gitdir: /outside\n")
        return [], True

    monkeypatch.setattr(sweep, "process_snapshot", mutate_before_apply)
    report = inventory.run(apply=True)
    assert report["rows"][0]["decision"] == "preserve"
    assert report["rows"][0]["reason"] == "proof_changed"
    assert path.is_dir()


def test_borrowed_object_targets_skips_provably_empty_unreadable_dir_and_names_others(inventory, monkeypatch):
    """Defect class (#3198): an empty mode-0000 dir on ext4/xfs/tmpfs spoils borrower discovery, or non-empty/other unreadable dirs go unnamed."""
    donor = inventory.make(name="impl-8755-donor")
    bare = donor / "nested.git"
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(bare)], check=True)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 3 * 86400))
    blocked_empty = inventory.root / "blocked-empty"
    blocked_empty.mkdir()
    blocked_nonempty = inventory.root / "blocked-nonempty"
    (blocked_nonempty / "sub").mkdir(parents=True)
    blocked_objects = inventory.root / "repo-dir" / "objects"
    blocked_objects.mkdir(parents=True)
    blocked_info = inventory.root / "other-dir" / "info"
    blocked_info.mkdir(parents=True)
    try:
        # 1. Empty mode-0000 dir (st_nlink == 2) on ext4/xfs/tmpfs does not spoil completeness.
        os.chmod(blocked_empty, 0o000)
        for fs_type in ("ext4", "xfs", "tmpfs"):
            monkeypatch.setattr(sweep.topology, "_fs_type_for_path", lambda _p, t=fs_type: t)
            pairs, complete = sweep.borrowed_object_targets(inventory.root)
            assert complete is True and pairs == []
            assert sweep._BORROWER_UNREADABLE == []

        # 2. Same empty dir on unsupported or unknown filesystem still fails closed and is named in report + summary.
        for fs_type in ("btrfs", None):
            monkeypatch.setattr(sweep.topology, "_fs_type_for_path", lambda _p, t=fs_type: t)
            report = inventory.run(apply=False)
            row = next(r for r in report["rows"] if r["name"] == donor.name)
            assert row["reason"] == "borrowed_objects_unknown"
            assert str(blocked_empty) in report["borrowed_objects_unreadable"]
            assert str(blocked_empty) in sweep.summarize(report)["borrowed_objects_unreadable"]

        # 3. Unreadable dir with a subdirectory (st_nlink == 3) fails closed even on ext4 and is named.
        monkeypatch.setattr(sweep.topology, "_fs_type_for_path", lambda _p: "ext4")
        os.chmod(blocked_nonempty, 0o000)
        report = inventory.run(apply=False)
        assert str(blocked_nonempty) in report["borrowed_objects_unreadable"]
        assert str(blocked_empty) not in report["borrowed_objects_unreadable"]
        os.chmod(blocked_nonempty, 0o700)

        # 4. Unreadable 'objects' or 'info' dir (even with st_nlink == 2) fails closed on ext4 and is named.
        os.chmod(blocked_objects, 0o000)
        pairs, complete = sweep.borrowed_object_targets(inventory.root)
        assert complete is False and str(blocked_objects / "info" / "alternates") in sweep._BORROWER_UNREADABLE
        os.chmod(blocked_objects, 0o700)

        os.chmod(blocked_info, 0o000)
        pairs, complete = sweep.borrowed_object_targets(inventory.root)
        assert complete is False and str(blocked_info) in sweep._BORROWER_UNREADABLE
        os.chmod(blocked_info, 0o700)

        # 5. Searchable, unlistable mode-0100 dir (st_nlink == 2 with symlinked objects) fails closed and is named (F3).
        searchable = inventory.root / "searchable-repo"
        searchable.mkdir()
        target_objects = inventory.root / "external-objects"
        (target_objects / "info").mkdir(parents=True)
        (searchable / "objects").symlink_to(target_objects)
        try:
            os.chmod(searchable, 0o100)
            for fs_type in ("ext4", "tmpfs"):
                monkeypatch.setattr(sweep.topology, "_fs_type_for_path", lambda _p, t=fs_type: t)
                pairs, complete = sweep.borrowed_object_targets(inventory.root)
                assert complete is False and str(searchable) in sweep._BORROWER_UNREADABLE
        finally:
            os.chmod(searchable, 0o700)
    finally:
        for d in (blocked_empty, blocked_nonempty, blocked_objects, blocked_info):
            if d.exists():
                os.chmod(d, 0o700)


def test_apply_reuses_borrower_walk_across_batches_and_rechecks_alternates_before_removal(inventory, monkeypatch):
    """Defect class (#3198): apply repeats full borrower walks per batch or misses an alternates update made between batches."""
    c1 = inventory.make(name="impl-batch-1")
    c2 = inventory.make(name="impl-batch-2")
    c3 = inventory.make(name="impl-batch-3")
    for task_id in ("impl-batch-1", "impl-batch-2", "impl-batch-3"):
        (inventory.tasks / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
        )
    # Pre-existing borrower whose alternates file initially points to an unrelated path.
    borrower_alt = inventory.root / "borrower-repo" / "objects" / "info" / "alternates"
    borrower_alt.parent.mkdir(parents=True)
    borrower_alt.write_text("/nonexistent/unrelated\n")
    monkeypatch.setattr(sweep, "BATCH_ENTRIES", 1)
    monkeypatch.setattr(sweep, "monotonic", lambda: 100.0)

    walks = []
    real_borrowers = sweep.borrowed_object_targets

    def observe(root, extra_roots=()):
        walks.append(root)
        return real_borrowers(root, extra_roots)

    real_move = sweep.move_entry

    def edit_alternates_after_batch1(path, *args, **kwargs):
        result = real_move(path, *args, **kwargs)
        if path == c1:
            borrower_alt.write_text(f"/nonexistent/unrelated\n{c2}\n")
        return result

    monkeypatch.setattr(sweep, "borrowed_object_targets", observe)
    monkeypatch.setattr(sweep, "move_entry", edit_alternates_after_batch1)
    report = inventory.run(apply=True)
    by_name = {r["name"]: r for r in report["rows"]}
    assert walks == [inventory.root]  # 1 full walk across all 3 batches
    assert by_name[c1.name]["decision"] == "quarantined"
    assert by_name[c2.name]["decision"] == "preserve" and by_name[c2.name]["reason"] == "borrowed_git_objects"
    assert by_name[c3.name]["decision"] == "quarantined"
    assert c2.is_dir() and not c1.exists() and not c3.exists()


def test_shared_borrower_cache_reuses_apply_walk_until_window_expires(inventory, monkeypatch):
    """Defect class (#3198): consecutive apply passes sharing one root set repeat full borrower walks inside PURGE_BATCH_S."""
    inventory.make(name="impl-cache-1")
    (inventory.tasks / "impl-cache-1.json").write_text(
        json.dumps({"task_id": "impl-cache-1", "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
    )
    clock = [100.0]
    monkeypatch.setattr(sweep, "monotonic", lambda: clock[0])
    walks = []
    real_borrowers = sweep.borrowed_object_targets

    def observe(root, extra_roots=()):
        walks.append(clock[0])
        return real_borrowers(root, extra_roots)

    monkeypatch.setattr(sweep, "borrowed_object_targets", observe)
    shared: dict = {}
    assert inventory.run(apply=True, _preview=shared)["quarantined_entries"] == 1
    assert walks == [100.0]
    # Second apply pass inside the 10-minute window reuses the cached walk.
    inventory.make(name="impl-cache-2")
    (inventory.tasks / "impl-cache-2.json").write_text(
        json.dumps({"task_id": "impl-cache-2", "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
    )
    clock[0] = 200.0
    assert inventory.run(apply=True, _preview=shared)["quarantined_entries"] == 1
    assert walks == [100.0]
    # Past PURGE_BATCH_S, a fresh walk runs.
    inventory.make(name="impl-cache-3")
    (inventory.tasks / "impl-cache-3.json").write_text(
        json.dumps({"task_id": "impl-cache-3", "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
    )
    clock[0] = 100.0 + sweep.PURGE_BATCH_S + 1
    assert inventory.run(apply=True, _preview=shared)["quarantined_entries"] == 1
    assert walks == [100.0, 100.0 + sweep.PURGE_BATCH_S + 1]


def test_recheck_borrowers_fails_closed_and_names_unreadable_alternates_before_removal(inventory, monkeypatch):
    """Defect class (#3198): an alternates file becoming unreadable or non-regular before removal fails to protect even a standalone object pool."""
    c1 = inventory.make(name="impl-unr-1")
    c2 = inventory.make(name="impl-unr-2")  # plain standalone object pool (no .git markers, F4)
    for task_id in ("impl-unr-1", "impl-unr-2"):
        (inventory.tasks / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
        )
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 3 * 86400))
    borrower_alt = inventory.root / "borrower-repo" / "objects" / "info" / "alternates"
    borrower_alt.parent.mkdir(parents=True)
    borrower_alt.write_text("/nonexistent/unrelated\n")
    symlink_target = inventory.root / "real-alt-list"
    symlink_target.write_text(f"{c2}\n")
    monkeypatch.setattr(sweep, "BATCH_ENTRIES", 1)
    monkeypatch.setattr(sweep, "monotonic", lambda: 100.0)
    real_move = sweep.move_entry

    def break_alternates_after_first(path, *args, **kwargs):
        result = real_move(path, *args, **kwargs)
        if path == c1:
            borrower_alt.unlink()
            borrower_alt.symlink_to(symlink_target)
        return result

    monkeypatch.setattr(sweep, "move_entry", break_alternates_after_first)
    report = inventory.run(apply=True)
    by_name = {r["name"]: r for r in report["rows"]}
    assert by_name[c1.name]["decision"] == "quarantined"
    assert by_name[c2.name]["decision"] == "preserve"
    assert by_name[c2.name]["reason"] == "borrowed_objects_unknown"
    assert str(borrower_alt) in report["borrowed_objects_unreadable"]
    assert c2.is_dir()
    # Purge of already-quarantined plain directory c1 also fails closed when alternates is a symlink.
    with monkeypatch.context() as mp:
        mp.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 12 * 86400))
        purge_report = inventory.run(apply=True)
    assert purge_report["purged_entries"] == 0
    assert any(r["name"] == c1.name and r["reason"] == "purge_borrowed_objects_unknown" for r in purge_report["rows"])
    assert str(borrower_alt) in purge_report["borrowed_objects_unreadable"]


def test_recheck_tracks_empty_alternates_and_new_shared_clone_between_batches(inventory, monkeypatch):
    """Defect class (#3198 F1): initially empty alternates or a git clone --shared under an existing nested dir is missed by cached walks."""
    c1 = inventory.make(name="impl-f1-1")
    c2 = inventory.make(name="impl-f1-2")
    c3 = inventory.make(name="impl-f1-3")
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(c3 / "repo.git")], check=True)
    for task_id in ("impl-f1-1", "impl-f1-2", "impl-f1-3"):
        (inventory.tasks / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
        )
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 3 * 86400))
    empty_alt = inventory.root / "empty-borrower" / "objects" / "info" / "alternates"
    empty_alt.parent.mkdir(parents=True)
    empty_alt.write_text("")
    nested_top = inventory.root / "nested-ws"
    nested_parent = nested_top / "level2"
    nested_parent.mkdir(parents=True)
    top_mtime_before = nested_top.lstat().st_mtime_ns
    monkeypatch.setattr(sweep, "BATCH_ENTRIES", 1)
    monkeypatch.setattr(sweep, "monotonic", lambda: 100.0)
    walks = []
    real_borrowers = sweep.borrowed_object_targets

    def observe(root, extra_roots=()):
        walks.append(root)
        return real_borrowers(root, extra_roots)

    real_move = sweep.move_entry

    def mutate_after_first(path, *args, **kwargs):
        result = real_move(path, *args, **kwargs)
        if path == c1:
            empty_alt.write_text(f"{c2}\n")
            subprocess.run(
                ["git", "clone", "-q", "--shared", str(c3 / "repo.git"), str(nested_parent / "late-clone")],
                check=True,
            )
        return result

    monkeypatch.setattr(sweep, "borrowed_object_targets", observe)
    monkeypatch.setattr(sweep, "move_entry", mutate_after_first)
    report = inventory.run(apply=True)
    by_name = {r["name"]: r for r in report["rows"]}
    assert nested_top.lstat().st_mtime_ns == top_mtime_before
    assert walks == [inventory.root]
    assert by_name[c1.name]["decision"] == "quarantined"
    assert by_name[c2.name]["decision"] == "preserve" and by_name[c2.name]["reason"] == "borrowed_git_objects"
    assert by_name[c3.name]["decision"] == "preserve" and by_name[c3.name]["reason"] == "borrowed_git_objects"
    assert c2.is_dir() and c3.is_dir()


def test_borrower_recheck_runs_at_apply_purge_and_offload_removal_boundaries(inventory, monkeypatch, tmp_path):
    """Defect class (#3198 F2): borrower appearing during quarantine/purge intent write or final offload copy proof removes a borrowed path."""
    # 1. Apply boundary: borrower appears during Ledger.append("quarantine") right before rename.
    c1 = inventory.make(name="impl-f2-apply")
    (inventory.tasks / "impl-f2-apply.json").write_text(
        json.dumps({"task_id": "impl-f2-apply", "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
    )
    alt = inventory.root / "borrower-f2" / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True)
    alt.write_text("")
    real_append = sweep.Ledger.append
    events: list[str] = []

    def borrow_on_quarantine_intent(self, record):
        res = real_append(self, record)
        events.append(record["event"])
        if record["event"] == "quarantine" and record.get("original_path") == str(c1):
            alt.write_text(f"{c1}\n")
        return res

    with monkeypatch.context() as mp:
        mp.setattr(sweep.Ledger, "append", borrow_on_quarantine_intent)
        report = inventory.run(apply=True)
    by_name = {r["name"]: r for r in report["rows"]}
    assert by_name[c1.name]["decision"] == "preserve" and by_name[c1.name]["reason"] == "borrowed_git_objects"
    assert c1.is_dir() and "quarantine_failed" in events

    # 2. Purge boundary: borrower appears during Ledger.append("purge") right before deletion.
    alt.write_text("")
    assert inventory.run(apply=True)["quarantined_entries"] == 1
    held = next(inventory.root.glob(sweep.QUARANTINE_PREFIX + "*")) / c1.name
    events.clear()

    def borrow_on_purge_intent(self, record):
        res = real_append(self, record)
        events.append(record["event"])
        if record["event"] == "purge":
            alt.write_text(f"{held}\n")
        return res

    with monkeypatch.context() as mp:
        mp.setattr(sweep, "time", SimpleNamespace(time=lambda: time.time() + 8 * 86400))
        mp.setattr(sweep.Ledger, "append", borrow_on_purge_intent)
        report = inventory.run(apply=True)
    assert report["purged_entries"] == 0
    assert report["rows"][0]["reason"] == "purge_borrowed_git_objects"
    assert held.is_dir() and events[-2:] == ["purge", "purge_vetoed"]

    # 3. Offload boundary (fresh entry): borrower appears during final _copy_digest(target) AFTER Ledger.append("copied").
    # Keep c1 borrowed so the offload pass cannot move that hold as well.
    c2 = inventory.make(name="impl-f2-offload")
    (inventory.tasks / "impl-f2-offload.json").write_text(
        json.dumps({"task_id": "impl-f2-offload", "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
    )
    disk_dest = tmp_path / "var-tmp-dest"
    disk_dest.mkdir()
    real_copy_digest = sweep._copy_digest
    offload_held_path: list[Path] = []
    copied_seen = [False]
    events.clear()

    def track_copied(self, record):
        res = real_append(self, record)
        events.append(record["event"])
        if record["event"] == "copied":
            copied_seen[0] = True
        return res

    def borrow_on_final_offload_digest(path, **kwargs):
        res = real_copy_digest(path, **kwargs)
        if path.name == c2.name and sweep.QUARANTINE_PREFIX in str(path):
            offload_held_path.append(path)
        if copied_seen[0] and path.name == c2.name and sweep._TRANSFER_PREFIX in str(path) and offload_held_path:
            alt.write_text(f"{offload_held_path[0]}\n")
        return res

    with monkeypatch.context() as mp:
        mp.setattr(sweep.topology, "_fs_type_for_path", lambda p: "tmpfs" if p == inventory.root else "ext4")
        mp.setattr(sweep, "_VAR_TMP", disk_dest)
        mp.setattr(sweep, "_disk_problem", lambda _: None)
        mp.setattr(sweep.Ledger, "append", track_copied)
        mp.setattr(sweep, "_copy_digest", borrow_on_final_offload_digest)
        report = inventory.run(apply=True)
    by_name = {r["name"]: r for r in report["rows"]}
    assert by_name[c2.name]["decision"] == "preserve" and by_name[c2.name]["reason"] == "purge_borrowed_git_objects"
    assert copied_seen[0] and "copy_failed" in events
    assert offload_held_path and offload_held_path[0].is_dir()
    assert not list(disk_dest.iterdir())


def test_failed_incremental_rescan_stays_incomplete_for_consecutive_candidates(inventory, monkeypatch):
    """Defect class (#3198 R3 F1): failed incremental rescan publishes child dir_sigs and lets the next candidate move a borrowed donor."""
    c1 = inventory.make(name="impl-r3-1")
    c2 = inventory.make(name="impl-r3-2")
    c3 = inventory.make(name="impl-r3-3")
    for task_id in ("impl-r3-1", "impl-r3-2", "impl-r3-3"):
        (inventory.tasks / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "status": "done", "finished_at": "2020-01-01T00:00:00Z"})
        )
    monkeypatch.setattr(sweep, "BATCH_ENTRIES", 1)
    monkeypatch.setattr(sweep, "monotonic", lambda: 100.0)
    hidden = inventory.root / "late-searchable"
    real_move = sweep.move_entry

    def create_unlistable_after_first(path, *args, **kwargs):
        res = real_move(path, *args, **kwargs)
        if path == c1:
            hidden.mkdir()
            os.chmod(hidden, 0o100)
        return res

    monkeypatch.setattr(sweep, "move_entry", create_unlistable_after_first)
    try:
        report = inventory.run(apply=True)
        by_name = {r["name"]: r for r in report["rows"]}
        assert by_name[c1.name]["decision"] == "quarantined"
        assert by_name[c2.name]["decision"] == "preserve" and by_name[c2.name]["reason"] == "borrowed_objects_unknown"
        assert by_name[c3.name]["decision"] == "preserve" and by_name[c3.name]["reason"] == "borrowed_objects_unknown"
        assert str(hidden) in report["borrowed_objects_unreadable"]
        assert c2.is_dir() and c3.is_dir()
    finally:
        if hidden.exists():
            os.chmod(hidden, 0o700)
