"""Creation evidence shared by the derived-leaf and cohort proofs (#10486)."""

import json
import os
from pathlib import Path

import pytest

from lu_machinery.fleet import ignored_task_output as output
from lu_machinery.orchestration.task_record_store import (
    archived_task_record_path,
    task_record_path,
)
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.orchestration.test_worktree_git import _reuse_cohort
from tests.orchestration.test_worktree_git import hermetic_repo as hermetic_repo

pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.mark.parametrize(
    "record,expected",
    [
        ({}, False),
        ({"worktree_reused": False}, False),
        ({"worktree_reused": False, "ignored_output_baseline": None}, False),
        ({"worktree_reused": False, "ignored_output_baseline": False}, False),
        ({"worktree_reused": False, "ignored_output_baseline": []}, False),
        ({"worktree_reused": False, "ignored_output_baseline": "inventory"}, False),
        ({"worktree_reused": False, "ignored_output_baseline": {}}, True),
        ({"worktree_reused": True, "ignored_output_baseline": {}}, False),
        ({"worktree_reused": 0, "ignored_output_baseline": {}}, False),
        ({"worktree_reused": "false", "ignored_output_baseline": {}}, False),
        ({"ignored_output_baseline": {}}, False),
    ],
)
def test_record_created_worktree_requires_both_creation_fields(record, expected):
    assert output.record_created_worktree(record) is expected


@pytest.mark.parametrize("has_inventory", [False, True])
def test_archive_filter_requires_inventory_backed_current_creator(tmp_path, has_inventory):
    task_id = "creator"
    current = {"task_id": task_id, "worktree_reused": False, "run_nonce": "current"}
    if has_inventory:
        current["ignored_output_baseline"] = {}
    hot = (task_record_path(tmp_path, task_id), current)
    archived = (
        tmp_path / "creator.20261012T120000Z.archived.json",
        {"task_id": task_id, "worktree_reused": True, "status": "done", "run_nonce": "prior"},
    )

    assert output._current_reuse_records([hot, archived], tmp_path) == ([hot] if has_inventory else [hot, archived])


@pytest.mark.parametrize("archived", [False, True], ids=["hot", "archived"])
@pytest.mark.parametrize("status", ["failed", "done", "running"])
def test_false_record_without_inventory_is_never_cohort_creator(hermetic_repo, archived, status):
    repo, tasks = hermetic_repo
    task_id = "codex-shared-leaf"
    tree = _reuse_cohort(repo, tasks, creator_task=task_id, successor_task="codex-reuser-r2")
    path = task_record_path(tasks, task_id)
    state = json.loads(path.read_text())
    state.pop("ignored_output_baseline")
    state.update(status=status, pid=os.getpid() if status == "running" else None)
    if archived:
        path.unlink()
        path = archived_task_record_path(tasks, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    matches = output.matching_worktree_records(tree, tasks, repo_root=repo, publish_cache=False)

    with pytest.raises(ValueError, match="ambiguous worktree task attribution"):
        output.reused_worktree_creator(matches, tree, repo_root=repo, tasks_dir=tasks)
    for publish_cache in (False, True, True):
        assert output.resolve_worktree_record(tree, tasks, repo_root=repo, publish_cache=publish_cache) == (None, {})
    assert tree.exists()


@pytest.mark.parametrize("archived", [False, True], ids=["hot", "archived"])
def test_inventory_backed_creator_with_settled_reuser_is_resolved(hermetic_repo, archived):
    repo, tasks = hermetic_repo
    task_id = "codex-creator-r1"
    tree = _reuse_cohort(repo, tasks, creator_task=task_id, successor_task="codex-reuser-r2")
    path = task_record_path(tasks, task_id)
    if archived:
        archive = archived_task_record_path(tasks, task_id)
        archive.parent.mkdir(parents=True, exist_ok=True)
        path.rename(archive)
        path = archive
    state = json.loads(path.read_text())
    matches = output.matching_worktree_records(tree, tasks, repo_root=repo, publish_cache=False)

    assert output.reused_worktree_creator(matches, tree, repo_root=repo, tasks_dir=tasks) == (path, state)


def test_worktree_inventory_follows_an_archive_move_without_restarting(tmp_path, monkeypatch, capsys):
    """Defect class: a record moved mid-inventory forces a complete task rescan."""
    tasks = tmp_path / "tasks"
    task_id = "codex-creator-r1"
    tree = tmp_path / "checkout"
    tree.mkdir()
    hot = task_record_path(tasks, task_id)
    archived = archived_task_record_path(tasks, task_id)
    archived.parent.mkdir(parents=True)
    state = {"task_id": task_id, "status": "done", "worktree_path": str(tree)}
    hot.write_text(json.dumps(state))
    read_bytes = Path.read_bytes

    def archive_before_read(path):
        if path == hot and hot.exists():
            hot.rename(archived)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", archive_before_read)
    from lu_machinery.orchestration import task_record_store

    read_regular = task_record_store.read_regular_bytes

    def archive_before_regular_read(path):
        if path == hot and hot.exists():
            hot.rename(archived)
        return read_regular(path)

    monkeypatch.setattr(task_record_store, "read_regular_bytes", archive_before_regular_read)

    assert output.matching_worktree_records(tree, tasks, repo_root=tmp_path, publish_cache=False) == [(archived, state)]
    assert "retrying complete inventory" not in capsys.readouterr().err


def test_preserve_single_inventory_scan(tmp_path, monkeypatch):
    """Defect class: repeated full-store scans."""
    from lu_machinery.orchestration import task_record_store, worktree_claims
    from tests.orchestration.test_worktree_claims_cli import _linked, _primary

    primary = _primary(tmp_path)
    monkeypatch.setattr(worktree_claims, "public_primary_root", lambda: primary)
    monkeypatch.setattr(output, "preservation_root", lambda _root: primary)
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(primary))
    tasks = primary / "batch_state" / "tasks"
    archive = tasks / "archive"
    archive.mkdir(parents=True)

    tree_a = _linked(primary, "codex/single-scan-a")
    tree_b = _linked(primary, "codex/single-scan-b")
    archived_unrelated: list[Path] = []
    for index in range(5):
        rec_path = archive / f"old-{index}.json"
        rec_path.write_text(
            json.dumps({"task_id": f"old-{index}", "status": "done", "worktree_path": str(tmp_path / f"gone-{index}")}),
            encoding="utf-8",
        )
        archived_unrelated.append(rec_path)
    for index in range(3):
        (tasks / f"hot-{index}.json").write_text(
            json.dumps({"task_id": f"hot-{index}", "status": "done", "worktree_path": str(tmp_path / f"hot-gone-{index}")}),
            encoding="utf-8",
        )
    (tasks / "task-a.json").write_text(
        json.dumps({"task_id": "task-a", "status": "done", "worktree_path": str(tree_a)}),
        encoding="utf-8",
    )
    (tasks / "task-b.json").write_text(
        json.dumps({"task_id": "task-b", "status": "done", "worktree_path": str(tree_b)}),
        encoding="utf-8",
    )

    scans = 0
    real_scan = output._matching_worktree_records_once

    def spy_scan(*args, **kwargs):
        nonlocal scans
        scans += 1
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(output, "_matching_worktree_records_once", spy_scan)

    # Cold cache: preserve_worktree_artifacts must perform exactly one inventory scan and publish stat keys.
    ok, refusal, metadata = output.preserve_worktree_artifacts(
        tree_a, primary=primary, task_id="task-a", tasks_dir=tasks, repo_root=primary
    )
    assert (ok, refusal, metadata) == (True, "", None)
    assert scans == 1
    cache_entries = output._read_identity_cache(output._identity_cache_path(tasks))
    assert "stat" in cache_entries["archive/old-0.json"]

    # Warm cache: second removal performs one scan and skips reading/hashing unchanged archive records.
    scans = 0
    read_paths: list[Path] = []
    real_read = task_record_store.read_regular_bytes

    def spy_read(path: Path) -> bytes:
        read_paths.append(path)
        return real_read(path)

    monkeypatch.setattr(task_record_store, "read_regular_bytes", spy_read)
    ok, refusal, metadata = output.preserve_worktree_artifacts(
        tree_b, primary=primary, task_id="task-b", tasks_dir=tasks, repo_root=primary
    )
    assert (ok, refusal, metadata) == (True, "", None)
    assert scans == 1
    assert not any(path in read_paths for path in archived_unrelated)

    # Mutating an archived file invalidates its stat cache entry and triggers a fresh read.
    read_paths.clear()
    archived_unrelated[0].write_text(
        json.dumps({"task_id": "old-0", "status": "done", "worktree_path": str(tmp_path / "gone-0-updated")}),
        encoding="utf-8",
    )
    output.matching_worktree_records(tree_b, tasks, repo_root=primary, publish_cache=True)
    assert archived_unrelated[0] in read_paths
    assert not any(path in read_paths for path in archived_unrelated[1:])

    # A scan bounded by the checkout's age sees few records, so it must not replace the cache that covers them all.
    cache = output._identity_cache_path(tasks)
    before = cache.read_bytes()
    newest = max(path.stat().st_ctime for path in tasks.rglob("*.json"))
    output.matching_worktree_records(tree_b, tasks, repo_root=primary, not_before=newest)
    assert cache.read_bytes() == before
