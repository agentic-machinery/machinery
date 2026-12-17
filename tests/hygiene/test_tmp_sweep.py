from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.dispatcher import environment, worker
from lu_machinery.hygiene import tmp_sweep as sweep
from lu_machinery.hygiene.retention_engine import reap_attributed_temp
from lu_machinery.orchestration import dead_worker_state, dispatch_isolation, release_pause
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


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
    before = sweep.tree_fingerprint(original)
    quarantined = inventory.root / "holding" / original.name
    quarantined.parent.mkdir()
    original.rename(quarantined)
    [reference] = relationship_references(original if location == "original" else quarantined, relationship)
    (inventory.tasks / "running.json").write_text(json.dumps({
        "task_id": "running", "status": "running", "cwd": str(reference),
    }))
    if consumer == "post_rename":
        reason = sweep.quarantined_problem(quarantined, original, row, before, inventory.tasks)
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
    for truncated in (b"", b"worktree /generic/fixture\0", b"worktree relative\0\0"):
        monkeypatch.setattr(subprocess, "run", lambda *a, out=truncated, **kw: SimpleNamespace(returncode=0, stdout=out))
        assert sweep.registered_worktrees(tmp_path) is None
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


def test_hardlinks_are_preserved_without_overstating_reclaim(inventory):
    path = inventory.make()
    os.link(path / "payload", path / "second-link")
    report = inventory.run(apply=True)
    assert path.exists() and report["rows"][0]["reason"] == "hardlinked_content"
    assert report["bytes_reclaimed"] == 0


def test_foreign_ownership_is_preserved(inventory, monkeypatch):
    path = inventory.make()
    real_uid = os.geteuid()
    monkeypatch.setattr(sweep.os, "geteuid", lambda: real_uid + 1)
    report = inventory.run(apply=True)
    assert path.exists() and report["rows"][0]["reason"] == "foreign_owner"


def test_tree_read_error_is_unknown(inventory, monkeypatch):
    path = inventory.make()
    original = Path.iterdir

    def unreadable(self):
        if self == path:
            raise PermissionError("fixture")
        return original(self)

    monkeypatch.setattr(Path, "iterdir", unreadable)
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
    }
    if scenario != "unset":
        _fake_holder_probe(
            tmp_path, monkeypatch, output=outputs.get(scenario, b""),
            status=2 if scenario == "exit_2" else 0, sleep=30.0 if scenario == "timeout" else 0.0,
        )
    if scenario == "timeout":
        monkeypatch.setattr(sweep, "HOLDER_PROBE_TIMEOUT_S", 0.5)
    if scenario == "out_of_scope":
        monkeypatch.setattr(sweep, "HOLDER_PROBE_AREAS", (Path("/var/tmp"),))
    report = inventory.run(apply=True)
    row = report["rows"][0]
    complete = probe["outcome"] == "complete"
    assert report["holder_probe"] == probe and report["process_probe_complete"] is complete
    reason = {"holders": "live_process", "no_holders": "dead_attributed_task"}.get(scenario, "liveness_unknown")
    assert (row["decision"], row["reason"]) == (decision, reason)
    assert row["live_pids"] == ([4242] if scenario == "holders" else [])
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


def test_live_listener_is_named_and_a_closed_one_stays_held(inventory, monkeypatch):
    """A listening socket is reported as such; its leftover file keeps the tree held (the ledger cannot manifest it)."""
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
    report = inventory.run(apply=True)
    assert path.exists() and report["rows"][0]["reason"] == "special_file"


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
        monkeypatch.setattr("lu_machinery.orchestration.tmp_leak_sweep._NET_UNIX", tmp_path / "missing")
        report = inventory.run(apply=True)
        assert path.exists() and report["rows"][0]["reason"] == "special_file"


@pytest.mark.parametrize("policy", [{}, {"settled_task_only": True}, {"settled_task_only": True, "min_age_s": 48 * 3600}])
def test_recorded_task_scratch_reclaims_fixture_git_and_hardlinks_while_preserving_guards(
    inventory, monkeypatch, tmp_path, policy
):
    """Defect class: settled dispatcher-recorded task scratch holding pytest .git fixtures or hardlinks is never reclaimed."""

    def make_task_dir(task_id: str, *, record_scratch: bool = True, ino_offset: int = 0) -> Path:
        path = inventory.root / task_id
        path.mkdir()
        (path / "payload").write_bytes(b"x" * 8192)
        old = time.time() - 3 * 86400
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
        old = time.time() - 3 * 86400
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

        unknown_links = make_task_dir("task-links", record_scratch=False)
        os.link(unknown_links / "payload", unknown_links / "linked")
        age_tree(unknown_links)

        # Control 3: recorded task_scratch that holds a registered Git worktree must preserve.
        registered = make_task_dir("task-registered")
        (registered / "linked").mkdir()
        age_tree(registered)
        monkeypatch.setattr(sweep, "registered_worktrees", lambda _: {(registered / "linked").resolve()})

        # A recorded FIFO without a complete holder probe is always held.
        with_fifo = make_task_dir("task-fifo")
        os.mkfifo(with_fifo / "pipe")
        age_tree(with_fifo)

        # Control 5: recorded task_scratch holding a closed Unix socket must preserve as special_file.
        with_socket = make_task_dir("task-socket")
        socket_created = False
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except PermissionError:
            sock = None
        if sock is not None:
            with sock:
                try:
                    sock.bind(str(with_socket / "sock"))
                    socket_created = True
                except OSError:
                    pass
        if socket_created:
            age_tree(with_socket)

        dry = inventory.run(**policy)
        dry_rows = {row["name"]: row for row in dry["rows"]}
        assert (dry_rows["task-reclaimable"]["decision"], dry_rows["task-reclaimable"]["reason"]) == (
            "would_reap",
            "dead_attributed_task",
        )
        assert dry_rows["task-reclaimable"]["recorded_task_scratch"] is True
        assert dry_rows["task-mismatched"]["reason"] == "git_metadata"
        assert dry_rows["task-unrecorded"]["reason"] == "git_metadata"
        assert dry_rows["task-links"]["reason"] == "hardlinked_content"
        assert dry_rows["task-registered"]["reason"] == "registered_worktree"
        assert dry_rows["task-fifo"]["reason"] == ("holder_probe_required" if policy else "special_file")
        if socket_created:
            assert dry_rows["task-socket"]["reason"] == "special_file"

        applied = inventory.run(**policy, apply=True)
        applied_rows = {row["name"]: row for row in applied["rows"]}
        assert applied["errors"] == 0
        assert applied_rows["task-reclaimable"]["decision"] == "quarantined"
        assert not reclaimable.exists()
        assert all(p.is_dir() for p in (mismatched, unrecorded, registered, with_fifo, unknown_links))
        ledger = sweep.Ledger(sweep.default_state_dir())
        [entry] = ledger.entries()[0].values()
        assert entry.intent["recorded_task_scratch"] is True
        assert "fifo_sha256" not in entry.intent and "task_record" not in entry.intent
        assert (entry.location / "internal-link").samefile(outside_link)
        assert (entry.location / "pytest-of-ops/fixture/.git/HEAD").read_text() == "ref: refs/heads/main\n"
        if socket_created:
            assert with_socket.is_dir()

        purged = inventory.run(**policy, apply=True, quarantine_s=1e-6)
        purged_rows = {row["name"]: row for row in purged["rows"] if row.get("ledger_id")}
        assert purged["errors"] == 0
        assert purged_rows["task-reclaimable"]["decision"] == "purged"
        assert purged["purged_entries"] == 1
        assert outside_link.read_bytes() == b"x" * 8192
    finally:
        shutil.rmtree(outside_dir, ignore_errors=True)


@pytest.fixture
def settled_fifo(inventory, monkeypatch, tmp_path):
    """Real named pipe, task file, holder protocol, sweep and recoverable ledger."""
    path = inventory.root / "settled-pipe"
    path.mkdir(mode=0o700)
    pipe = path / "events"
    os.mkfifo(pipe)
    (path / "payload").write_bytes(b"fixture")
    info = path.stat()
    task_file = inventory.tasks / f"{path.name}.json"
    nonce = "a" * 32
    unit = dispatch_isolation.scope_unit_name(path.name, nonce)
    branch = f"codex/{path.name}"
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", inventory.root)
    monkeypatch.setattr(sweep, "tasks_dir", lambda: inventory.tasks)
    monkeypatch.setattr(worker, "_provider_alive", lambda _: False)
    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _: False)
    task_file.write_text(json.dumps({
        "schema_version": 2, "task_id": path.name, "run_nonce": nonce, "mode": "workspace-write",
        "options": {"task_id": path.name, "mode": "workspace-write"},
        "server": "main", "placement": {"server": "main"},
        "status": "done", "started_at": "2019-12-31T23:00:00Z", "finished_at": "2020-01-01T00:00:00Z",
        "pid": 123, "process_start": "00000000-0000-0000-0000-000000000001:123",
        "launch_mode": "scope", "launch_unit": unit,
        "launch_cgroup": dispatch_isolation.scope_cgroup(unit, uid=os.getuid()),
        "worktree_branch": branch, "worktree_dirty_on_exit": False, "commits_ahead": 1,
        "worktree_disposition": "removed", "worktree_disposition_reason": "clean",
        "head_sha": "b" * 40, "remote_head_sha": "b" * 40, "remote_ref": f"refs/heads/{branch}",
        "push_state": "pushed", "push_state_reason": "remote_head_matches",
        "task_scratch": {"path": str(path), "dev": info.st_dev, "ino": info.st_ino},
        "task_scratch_disposition": "in_use",
        "task_scratch_disposition_reason": "provider gone; kept whole for 1 socket or FIFO",
        "task_scratch_bytes": sum(n.stat().st_blocks * 512 for n in (path, *path.iterdir())),
    }))
    clock = SimpleNamespace(now=time.time() + 3 * 86400)
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], False))
    _fake_holder_probe(tmp_path, monkeypatch, output=b"1\troot\t/\0")

    def run(**kwargs):
        return inventory.run(settled_task_only=True, min_age_s=48 * 3600, **kwargs)

    return SimpleNamespace(
        path=path, pipe=pipe, task=task_file, clock=clock, run=run, ledger=sweep.Ledger(sweep.default_state_dir()),
    )


def test_closed_fifo_preview_quarantine_and_verified_restore(settled_fifo, monkeypatch):
    """A closed FIFO must survive quarantine and restore by identity, without opening it."""
    box = settled_fifo
    ino = box.pipe.stat().st_ino
    real_open = os.open

    def guard(path, *args, **kwargs):
        assert Path(path).name != box.pipe.name
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guard)
    with pytest.raises(OSError):
        sweep.build_manifest(box.path)
    preview = box.run()
    [candidate] = preview["rows"]
    assert candidate["decision"] == "would_reap" and candidate["fifo_count"] == 1
    assert preview["holder_probe"]["outcome"] == "complete" and preview["task_inventory_complete"]
    assert box.pipe.is_fifo() and box.ledger.read() == ([], 0)
    report = box.run(apply=True)
    [row] = report["rows"]
    assert row["decision"] == "quarantined" and not box.path.exists()
    assert report["bytes_quarantined"] == preview["bytes_reclaimable"] > 0
    assert report["bytes_reclaimed"] == 0 and report["errors"] == 0
    entry = box.ledger.entries()[0][row["ledger_id"]]
    assert entry.intent["fifo_sha256"] == candidate["fifo_sha256"]
    assert (entry.location / "events").is_fifo()
    [node] = [item for item in entry.intent["manifest"] if item["type"] == "fifo"]
    assert node["path"] == "events" and node["ino"] == ino
    assert box.run()["purgeable_entries"] == 0
    restored = sweep.restore(box.ledger, entry.ledger_id)
    assert restored["verified"] and box.pipe.stat().st_ino == ino
    assert (box.path / "payload").read_bytes() == b"fixture"
    assert [r["event"] for r in box.ledger.read()[0]] == ["quarantine", "quarantined", "restore", "restored"]


@pytest.mark.parametrize(("case", "reason"), [
    ("occupied", "live_process"),
    ("incomplete", "liveness_unknown"),
    ("bare", "holder_probe_required"),
    ("record", "task_inventory_unknown"),
    ("mismatch", "special_file"),
    ("duplicate", "task_scratch_conflict"),
    ("partial-claim", "task_scratch_conflict"),
    ("inode-claim", "task_scratch_conflict"),
    ("handoff", "handoff_unresolved"),
    ("hold", "retention_hold"),
    ("services", "task_services_unresolved"),
    ("disposition", "scratch_disposition_unresolved"),
    ("late", "task_too_recent"),
    ("recent", "recent_deep_write"),
    ("linked", "hardlinked_content"),
    ("linked-payload", "hardlinked_content"),
    ("registered", "registered_worktree"),
    ("mount", "mount_point"),
])
def test_fifo_ambiguity_never_moves_or_writes_intent(settled_fifo, tmp_path, monkeypatch, case, reason):
    box = settled_fifo
    record = json.loads(box.task.read_text())
    ino = box.pipe.stat().st_ino
    if case == "occupied":
        held = str(box.pipe)
        _fake_holder_probe(tmp_path, monkeypatch, output=f"{os.getpid()}\tfd\t{held}\0".encode())
    elif case == "incomplete":
        _fake_holder_probe(tmp_path, monkeypatch, status=2)
    elif case == "bare":
        monkeypatch.delenv(sweep.HOLDER_PROBE_ENV)
        monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], True))
    elif case == "record":
        (box.task.parent / "broken.json").write_text("{")
    elif case == "mismatch":
        record["task_scratch"]["ino"] += 1
    elif case in {"duplicate", "partial-claim", "inode-claim"}:
        other = record | {"task_id": "other"}
        if case == "partial-claim":
            other["task_scratch"] = {"path": str(box.path)}
        elif case == "inode-claim":
            other["task_scratch"] = {key: record["task_scratch"][key] for key in ("dev", "ino")}
        (box.task.parent / "other.json").write_text(json.dumps(other))
    elif case == "handoff":
        record["orchestrator_handoff_receipt"] = {"outcome": "handoff"}
    elif case == "hold":
        record["worktree_retention_hold"] = True
    elif case == "services":
        record["task_service_stops"] = [{"postcondition": "unknown"}]
    elif case == "disposition":
        record["task_scratch_disposition"] = "removed"
    elif case == "late":
        record["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(box.clock.now - 3600))
    elif case == "recent":
        box.clock.now = time.time() + 47 * 3600
        for node in (box.pipe, box.path / "payload", box.path):
            os.utime(node, (1_600_000_000, 1_600_000_000))
    elif case == "linked":
        os.link(box.pipe, box.path.parent / "alias")
    elif case == "linked-payload":
        os.link(box.path / "payload", box.path / "alias")
    elif case == "registered":
        monkeypatch.setattr(sweep, "registered_worktrees", lambda _: {box.path / "nested"})
    elif case == "mount":
        monkeypatch.setattr(sweep, "mount_points", lambda: {str(box.pipe)})
    box.task.write_text(json.dumps(record))
    report = box.run(apply=True)
    assert sweep.summarize(report)["by_reason"] == {reason: 1}
    assert report["rows"][0]["decision"] == "preserve" and not report["bytes_reclaimed"]
    assert box.pipe.stat().st_ino == ino and box.ledger.read() == ([], 0)


@pytest.mark.parametrize(("change", "reason"), [
    ("holder", "quarantine_live_process"),
    ("unknown", "quarantine_liveness_unknown"),
    ("replaced", "quarantine_write"),
    ("pause", "quarantine_handoff_unresolved"),
    ("provider", "quarantine_task_liveness_unproven"),
])
def test_fifo_rename_race_returns_tree_with_durable_reason(settled_fifo, monkeypatch, tmp_path, change, reason):
    box = settled_fifo
    rename = sweep.rename_noreplace

    def race(src_fd, src, dst_fd, dst):
        rename(src_fd, src, dst_fd, dst)
        if box.path.exists():
            return
        [entry] = box.ledger.entries()[0].values()
        pipe = entry.location / "events"
        if change == "holder":
            _fake_holder_probe(tmp_path, monkeypatch, output=f"123\tfd\t{pipe}\0".encode())
        elif change == "unknown":
            _fake_holder_probe(tmp_path, monkeypatch, status=2)
        elif change == "pause":
            _pause_target(box)
        elif change == "provider":
            monkeypatch.setattr(worker, "_provider_alive", lambda _: True)
        else:
            pipe.rename(entry.location / "previous")
            os.mkfifo(pipe)

    monkeypatch.setattr(sweep, "rename_noreplace", race)
    [row] = box.run(apply=True)["rows"]
    assert (row["decision"], row["reason"]) == ("preserve", reason)
    assert box.pipe.is_fifo() and (box.path / "payload").read_bytes() == b"fixture"
    [intent, result] = box.ledger.read()[0]
    assert intent["ledger_id"] == result["ledger_id"] == row["ledger_id"]
    assert result["event"] == "returned" and result["found"] == reason


@pytest.mark.parametrize(("change", "reason"), [
    ("none", "quarantine_expired"),
    ("owner", "purge_task_owner_changed"),
    ("holder", "purge_live_process"),
    ("missing", "purge_holder_probe_required"),
    ("registration", "purge_registered_worktree"),
])
def test_fifo_expiry_reproves_holders_and_record_before_reclaim(inventory, settled_fifo, tmp_path, monkeypatch, change, reason):
    box = settled_fifo
    applied = box.run(apply=True)
    [entry] = box.ledger.entries()[0].values()
    box.clock.now += 8 * 86400
    if change == "none":
        scheduled = inventory.run(settled_task_only=True, apply=True)
        assert scheduled["rows"][0]["reason"] == "purge_fifo_policy_required"
        assert (entry.location / "events").is_fifo()
    if change == "owner":
        record = json.loads(box.task.read_text())
        record["run_nonce"] = "replacement"
        box.task.write_text(json.dumps(record))
    elif change == "holder":
        _fake_holder_probe(tmp_path, monkeypatch, output=f"123\tfd\t{entry.location}/events\0".encode())
    elif change == "missing":
        monkeypatch.delenv(sweep.HOLDER_PROBE_ENV)
        monkeypatch.setattr(sweep, "process_snapshot", lambda: ([], True))
    elif change == "registration":
        monkeypatch.setattr(sweep, "registered_worktrees", lambda _: {entry.original})
    preview = box.run()
    assert preview["rows"][0]["reason"] == reason and (entry.location / "events").is_fifo()
    report = box.run(apply=True)
    [row] = report["rows"]
    assert row["reason"] == reason and row["ledger_id"] == entry.ledger_id
    if change == "none":
        assert preview["purgeable_entries"] == report["purged_entries"] == 1
        assert report["bytes_reclaimed"] == applied["bytes_quarantined"] > 0
        assert not entry.location.exists() and box.ledger.read()[0][-1]["event"] == "purged"
    else:
        assert row["decision"] == "preserve" and report["bytes_reclaimed"] == 0
        assert (entry.location / "events").is_fifo() and box.ledger.read()[0][-1]["event"] == "quarantined"


@pytest.mark.parametrize("case", ["bare", "unpushed", "dirty", "mirrored"])
def test_fifo_cannot_authorize_embedded_git_without_independent_publication(settled_fifo, tmp_path, case):
    """Neither exact scratch ownership nor a local tracking ref proves publication."""
    box = settled_fifo
    repo = box.path / "example"

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE, timeout=10,
        ).stdout

    repo.mkdir()
    git("init", "--initial-branch=fixture-branch", *(["--bare"] if case == "bare" else []))
    if case != "bare":
        (repo / "data").write_text("committed")
        git("add", "data")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "fixture")
        remote = tmp_path / "remote.git"
        # A local bare copy can advertise the exact head without being an
        # independent durable publication target. Keep the fixture offline.
        git("clone", "--bare", "--no-local", str(repo), str(remote))
        git("remote", "add", "origin", str(remote))
        git("fetch", "origin")
        if case == "unpushed":
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-m", "local")
            assert git("rev-parse", "origin/fixture-branch") != git("rev-parse", "HEAD")
        else:
            assert git("ls-remote", "--heads", "origin", "fixture-branch").split()[0] == git("rev-parse", "HEAD").strip()
        if case == "dirty":
            (repo / "data").write_text("local edits")
    before = sweep.tree_fingerprint(box.path)
    report = box.run(apply=True)
    [row] = report["rows"]
    assert (row["decision"], row["reason"]) == ("preserve", "git_publication_unknown")
    assert before and sweep.tree_fingerprint(box.path) == before
    assert report["bytes_reclaimed"] == 0 and box.ledger.read() == ([], 0)


def test_fifo_short_age_policy_does_not_opt_in(inventory, settled_fifo):
    """An ordinary scheduled pass cannot start quarantining FIFOs."""
    report = inventory.run(settled_task_only=True, apply=True)
    assert report["rows"][0]["reason"] == "fifo_requires_48h_policy"
    assert settled_fifo.pipe.is_fifo() and settled_fifo.ledger.read() == ([], 0)


@pytest.mark.parametrize("changes", [
    {"schema_version": 1}, {"run_nonce": None}, {"run_nonce": "c" * 32}, {"mode": "read-only"},
    {"orchestrator": {"stream": "epic:1"}}, {"orchestrator": None}, {"turn_lease": {}},
    {"options": {"mode": "workspace-write", "task_id": "settled-pipe", "orchestrator_stream": "epic:1"}},
    {"admission_hold": {}}, {"placement": {"server": "other"}}, {"status": "no_deliverable"},
    {"worktree_disposition": "retained"}, {"worktree_disposition_reason": "provider_liveness_unknown"},
    {"worktree_dirty_on_exit": True}, {"push_state": "unpushed"}, {"remote_head_sha": "d" * 40},
    {"remote_ref": "refs/heads/unrelated"}, {"head_sha": None, "remote_head_sha": None},
    {"commits_ahead": False}, {"task_scratch_disposition": "kept"}, {"task_scratch_disposition": None},
    {"task_scratch_disposition_reason": "the provider is not proven gone"}, {"launch_mode": "popen-fallback"},
    {"task_scratch_disposition_reason": "provider gone; kept whole for 2 socket or FIFO"},
    {"launch_cgroup": "other"}, {"pid": None}, {"process_start": None}, {"fallback_survivors": {"42": "live"}},
    {"task_services": ["pending"]}, {"task_services": {}}, {"task_service_alert": {}},
    {"task_service_stops": [{"unit": "other", "postcondition": "true"}]},
    {"started_at": "2021-01-01T00:00:00Z"}, {"process_start": "malformed"}, {"error": "failed"},
    {"orphaned_child_tasks": ["unfinished"]}, {"worktree_retention_hold": 0},
])
def test_fifo_rejects_legacy_incomplete_and_contradictory_settlement(settled_fifo, changes):
    """Neither a matching inode nor a terminal status establishes a published, closed current run."""
    box = settled_fifo
    box.task.write_text(json.dumps(json.loads(box.task.read_text()) | changes))
    [row] = box.run(apply=True)["rows"]
    assert row["decision"] == "preserve" and box.pipe.is_fifo()
    assert box.ledger.read() == ([], 0)


def _pause_target(box, *, state="active"):
    record = json.loads(box.task.read_text())
    root = box.task.parent / release_pause.PAUSE_DIR_NAME / "rp-fixture"
    root.mkdir(parents=True, exist_ok=True)
    (root / "pause.json").write_text(json.dumps({
        "schema_version": release_pause.SCHEMA_VERSION, "pause_id": root.name, "state": state,
        "targets": {box.path.name: {"task_id": box.path.name, "run_nonce": record["run_nonce"], "owned_paths": []}},
    }))


@pytest.mark.parametrize("case", ["pause", "broken-pause", "supervisor", "provider", "base", "store", "service", "service-pipe"])
def test_fifo_checks_external_lifecycle_even_with_cached_record(settled_fifo, monkeypatch, case):
    """A fresh hold outside the task JSON must invalidate a previous positive preview."""
    box = settled_fifo
    assert box.run()["rows"][0]["decision"] == "would_reap"
    if case in {"pause", "broken-pause"}:
        _pause_target(box, state="active" if case == "pause" else "invalid")
    elif case == "supervisor":
        monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _: True)
    elif case == "provider":
        monkeypatch.setattr(worker, "_provider_alive", lambda _: None)
    elif case == "base":
        monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", box.path / "elsewhere")
    elif case == "store":
        monkeypatch.setattr(sweep, "tasks_dir", lambda: box.task.parent.parent)
    elif case == "service":
        (box.path / "task-services.txt").write_text("pending\n")
    else:
        os.mkfifo(box.path / "task-services.txt")
        record = json.loads(box.task.read_text())
        record["task_scratch_disposition_reason"] = "provider gone; kept whole for 2 socket or FIFO"
        box.task.write_text(json.dumps(record))
        real_open = os.open

        def guard(name, *args, **kwargs):
            assert Path(name).name != "task-services.txt"
            return real_open(name, *args, **kwargs)

        monkeypatch.setattr(os, "open", guard)
    [row] = box.run(apply=True)["rows"]
    assert row["decision"] == "preserve" and box.pipe.is_fifo()
    assert box.ledger.read() == ([], 0)


def test_fifo_services_need_matching_closure_for_both_lists_through_expiry(settled_fifo):
    """A stop for a record-listed service cannot cover a different unit in the scratch file."""
    box = settled_fifo
    prefix = f"lu-task-{hashlib.sha256(box.path.name.encode()).hexdigest()}-"
    first, second = prefix + "11111111", prefix + "22222222"
    (box.path / "task-services.txt").write_text(second + "\n")
    record = json.loads(box.task.read_text())
    stopped = {"unit": first, "result": "stopped", "postcondition": "true", "state": "inactive"}
    record.update(task_services=[first], task_service_stops=[stopped])
    box.task.write_text(json.dumps(record))
    assert box.run()["rows"][0]["reason"] == "task_services_unresolved"
    record["task_service_stops"].append(stopped | {"unit": second})
    box.task.write_text(json.dumps(record))
    _pause_target(box, state="closed")
    assert box.run(apply=True)["quarantined_entries"] == 1
    [entry] = box.ledger.entries()[0].values()
    box.clock.now += 8 * 86400
    assert box.run()["purgeable_entries"] == 1
    _pause_target(box)
    assert box.run(apply=True)["rows"][0]["reason"] == "purge_handoff_unresolved"
    assert (entry.location / "events").is_fifo()
