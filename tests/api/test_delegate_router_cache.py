"""Regressions for task-summary freshness and SQLite cache isolation."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import config, delegate_router, state_router
from lu_machinery.api.monitor_context import fixture_context


def _loopback_client(app):
    return TestClient(app, client=("127.0.0.1", 50000), base_url=f"http://{config.API_HOST}:{config.API_PORT}")


def test_task_record_cache_rereads_changed_records(tmp_path, monkeypatch):
    """Defect class: stale changed records or repeated decoding of unchanged records."""
    from collections import OrderedDict
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from lu_machinery.common import task_store_paths
    from lu_machinery.orchestration import task_record_store

    monkeypatch.setattr(task_store_paths, "_record_cache", OrderedDict())
    monkeypatch.setattr(task_store_paths, "_record_cache_bytes", 0)
    path = tmp_path / "cached.json"
    path.write_text('{"schema_version":2,"task_id":"cached","status":"running"}')
    parsed = []
    original = task_record_store.parse_task_record

    def parse(*args, **kwargs):
        parsed.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(task_record_store, "parse_task_record", parse)
    barrier = Barrier(4)

    def read():
        barrier.wait(timeout=10)
        return task_store_paths.read_cached_task_record(path, tasks_dir=tmp_path)["status"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _: read(), range(4))) == ["running"] * 4
    assert parsed == [path]
    assert delegate_router._read_task_state(str(path), tasks_dir=tmp_path)["status"] == "running"
    assert parsed == [path]

    before = path.stat()
    path.write_text('{"schema_version":2,"task_id":"cached","status":"failed!"}')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert task_store_paths.read_cached_task_record(path, tasks_dir=tmp_path)["status"] == "failed!"
    assert parsed == [path, path]

    replacement = tmp_path / "replacement"
    replacement.write_text('{"schema_version":2,"task_id":"cached","status":"done"}')
    replacement.replace(path)
    assert task_store_paths.read_cached_task_record(path, tasks_dir=tmp_path)["status"] == "done"
    path.write_text('{"task_id":"cached","nested":' + '[' * 129 + '0' + ']' * 129 + '}')
    before_invalid = len(parsed)
    with pytest.raises(ValueError):
        task_store_paths.read_cached_task_record(path, tasks_dir=tmp_path)
    with pytest.raises(ValueError):
        task_store_paths.read_cached_task_record(path, tasks_dir=tmp_path)
    assert len(parsed) == before_invalid + 1
    path.unlink()
    with pytest.raises(FileNotFoundError):
        task_store_paths.read_cached_task_record(path, tasks_dir=tmp_path)

    # The same cache also releases retained content when its byte budget fills.
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text('{"schema_version":2,"task_id":"first","status":"done"}')
    second.write_text('{"schema_version":2,"task_id":"second","status":"done"}')
    monkeypatch.setattr(task_store_paths, "TASK_RECORD_CACHE_MAX_BYTES", second.stat().st_size)
    assert task_store_paths.read_cached_task_record(first, tasks_dir=tmp_path)["task_id"] == "first"
    assert task_store_paths.read_cached_task_record(second, tasks_dir=tmp_path)["task_id"] == "second"
    assert list(task_store_paths._record_cache) == [str(second)]
    assert task_store_paths._record_cache_bytes == second.stat().st_size


def test_unchanged_failed_reads_are_cached_until_file_metadata_changes(tmp_path, monkeypatch):
    """Defect class: malformed records repeat retry sleeps on every projection."""
    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    valid = tasks / "valid.json"
    broken = tasks / "broken.json"
    valid.write_text(json.dumps({"schema_version": 2, "task_id": "valid", "status": "done"}))
    broken.write_text("{")
    reads = []
    original = delegate_router._read_task_state

    def read(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(delegate_router, "_read_task_state", read)
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 1
    assert set(reads) == {str(valid), str(broken)}
    reads.clear()
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 1
    assert delegate_router.active_delegate_tasks(ctx=ctx)["total"] == 0
    assert reads == []

    before = broken.stat()
    broken.write_text(json.dumps({"schema_version": 2, "task_id": "broken", "status": "spawning"}))
    os.utime(broken, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert delegate_router.active_delegate_tasks(ctx=ctx)["total"] == 1
    assert reads == [str(broken)]

    # Transient I/O errors can recover without a metadata change; they must
    # remain retryable rather than becoming cached absent records.
    from lu_machinery.common import task_store_paths

    delegate_router._TASK_STATE_CACHE.pop(str(valid))
    task_store_paths._discard_cached_record(str(valid))
    failures = []
    original_open = task_store_paths.os.open

    def flaky_open(path, *args, **kwargs):
        if path == valid and len(failures) < delegate_router.TASK_READ_RETRIES:
            failures.append(path)
            raise OSError("temporary read failure")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(task_store_paths.os, "open", flaky_open)
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 1
    assert str(valid) not in delegate_router._TASK_STATE_CACHE
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 2
    valid.unlink()
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 1
    assert str(valid) not in delegate_router._TASK_STATE_CACHE


def test_unchanged_foreign_files_are_not_reparsed_or_rewarned(tmp_path, monkeypatch, caplog):
    """Defect class: repeated foreign-file reads keep scans and warning floods hot."""
    from lu_machinery.orchestration import task_record_store

    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    # Force warning dedup eviction between scans: the scan cache must avoid
    # reading foreign files independently of the logger's bounded set.
    monkeypatch.setattr(task_record_store, "_REPORTED_FOREIGN", set())
    monkeypatch.setattr(task_record_store, "_PENDING_FOREIGN", {})
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    foreign = tasks / "receipt.json"
    foreign.write_text('{"schema": "receipt.v1"}')
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 0
    assert len([r for r in caplog.records if "NON_RECORD_FILE" in r.message]) == 1
    task_record_store._REPORTED_FOREIGN.clear()
    task_record_store._PENDING_FOREIGN.clear()
    caplog.clear()
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 0
    assert not [r for r in caplog.records if "NON_RECORD_FILE" in r.message]
    foreign.write_text('{"schema": "receipt.v2", "changed": true}')
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 0
    assert len([r for r in caplog.records if "NON_RECORD_FILE" in r.message]) == 1


@pytest.mark.parametrize("pid", ["unknown", "²", 2**64, -1, True, {}])
def test_mixed_records_survive_http_and_worker_collection(tmp_path, monkeypatch, pid):
    """Malformed PIDs must not crash mixed-version listings or worker scans."""
    from lu_machinery.api.fleet_workers_collect import collect_delegate_workers

    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    (tasks / "archive").mkdir(parents=True)
    records = {
        "archive/legacy": {"task_id": "legacy", "status": "done", "duration_s": 5},
        "v2": {"task_id": "v2", "schema_version": 2, "status": "done", "run_nonce": "run-two",
               "push_state": "unpushed", "worktree_dirty_on_exit": True},
        "active": {"task_id": "active", "schema_version": 2, "status": "running", "agent": "codex", "pid": pid},
        "legacy-active": {"task_id": "legacy-active", "status": "spawning", "agent": "codex"},
        "future": {"schema_version": 99, "unknown_field": {"new": True}},
    }
    for name, record in records.items():
        (tasks / f"{name}.json").write_text(json.dumps(record))
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(delegate_router.router, prefix="/api/delegate")
    app.dependency_overrides[delegate_router.get_ctx] = lambda: ctx
    with _loopback_client(app) as client:
        response = client.get("/api/delegate/tasks")
        assert response.status_code == 200
        rows = {row["task_id"]: row for row in response.json()["tasks"]}
        assert set(rows) == {"legacy", "v2", "active", "legacy-active", "future"}
        assert rows["legacy"]["duration_s"] == 5
        assert rows["v2"]["push_state"] == "unpushed"
        assert rows["v2"]["worktree_dirty_on_exit"] is True
        assert rows["future"]["status"] == ""
        assert client.get("/api/delegate/tasks/v2?run_nonce=stale").status_code == 409
        detail = client.get("/api/delegate/tasks/v2?run_nonce=run-two")
        assert detail.status_code == 200
        assert detail.json()["task"]["schema_version"] == 2
        assert client.get("/api/delegate/tasks/legacy").json()["task"]["status"] == "done"
    assert [(worker.row.id, worker.row.state) for worker in collect_delegate_workers(tasks)] == [
        ("active", "zombie"), ("legacy-active", "starting"),
    ]
    for name, record in records.items():
        assert json.loads((tasks / f"{name}.json").read_text()) == record


def test_restored_mtime_does_not_label_stale_in_flight_counts_with_fresh_generation(tmp_path, monkeypatch):
    """A restored mtime must not hide an in-place rewrite from routing's refresh."""
    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task = tasks_dir / "task.json"
    task.write_text(json.dumps({"task_id": "task", "agent": "codex", "status": "spawning"}))
    before = task.stat()
    assert delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]["status"] == "spawning"
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)

    read_calls = []
    real_read = delegate_router._read_task_state

    def spy_read(*args, **kwargs):
        read_calls.append(args[0])
        return real_read(*args, **kwargs)

    monkeypatch.setattr(delegate_router, "_read_task_state", spy_read)

    first_generation = []
    assert state_router._in_flight_by_agent(tasks_dir, task_generation=first_generation)["codex"] == 1
    assert first_generation == [state_router._tasks_content_token(tasks_dir)]
    assert read_calls == []

    # A restarted process must recover the same key without parsing the file.
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    assert delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]["status"] == "spawning"
    assert read_calls == []

    settled = {
        "task_id": "task", "agent": "codex", "status": "done", "schema_version": 2,
        "run_nonce": "v2-cache-run", "model": "requested-model",
        "finished_at": "2026-10-26T12:00:00Z", "returncode": 0, "error": None,
        "head_sha": "a" * 40, "remote_head_sha": "b" * 40, "push_state": "unpushed",
        "commits_ahead": 1, "worktree_dirty_on_exit": True,
    }
    task.write_text(json.dumps(settled))
    os.utime(task, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert task.stat().st_mtime_ns == before.st_mtime_ns
    assert task.stat().st_size != before.st_size

    refreshed_generation = []
    refreshed = state_router._in_flight_by_agent(tasks_dir, task_generation=refreshed_generation)
    # This is the equality routing uses to accept refreshed counts as fresh.
    assert refreshed_generation == [state_router._tasks_content_token(tasks_dir)]
    assert refreshed_generation != first_generation
    assert refreshed["codex"] == 0
    assert read_calls == [str(task)]

    assert delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]["status"] == "done"
    assert delegate_router.active_delegate_tasks(ctx=ctx)["total"] == 0
    assert read_calls == [str(task), str(task)]
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    assert state_router._in_flight_by_agent(tasks_dir, task_generation=[])["codex"] == 0
    assert read_calls == [str(task), str(task)]

    # Persisted fingerprints must also reject a rewrite after a restart.
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    previous_size = task.stat().st_size
    task.write_text(json.dumps({**settled, "agent": "other"}))
    os.utime(task, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert task.stat().st_size == previous_size
    assert delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]["agent"] == "other"
    assert read_calls == [str(task), str(task), str(task)]

    # Rows written before fingerprints were stored are misses, not fresh rows.
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    with sqlite3.connect(tasks_dir / ".task_cache.sqlite3") as db:
        db.execute("UPDATE task_cache SET fingerprint = NULL")
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    assert delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]["agent"] == "other"
    assert read_calls == [str(task), str(task), str(task), str(task)]

    # Version and delivery observations survive a real SQLite cache restart.
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    row = delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]
    for key, value in settled.items():
        assert row[key] == ("other" if key == "agent" else value)
    assert row["identity_state"] == "unknown"
    assert row["observed_model"] is None
    assert row["cli_version"] is None
    assert read_calls == [str(task), str(task), str(task), str(task)]


def test_read_oserror_on_one_file_leaves_generation_unobserved(tmp_path, monkeypatch):
    """Defect class: one unreadable task still publishes a complete in-flight generation."""
    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    readable = tasks_dir / "readable.json"
    unreadable = tasks_dir / "unreadable.json"
    readable.write_text(json.dumps({"task_id": "readable", "agent": "codex", "status": "spawning"}))
    unreadable.write_text(json.dumps({"task_id": "unreadable", "agent": "codex", "status": "spawning"}))
    real_read = delegate_router._read_task_state

    def flaky_read(path, *args, **kwargs):
        if str(path) == str(unreadable):
            raise OSError(errno.EMFILE, "Too many open files")
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(delegate_router, "_read_task_state", flaky_read)
    generation: list[str] = []
    counts = state_router._in_flight_by_agent(tasks_dir, task_generation=generation)
    assert generation == []
    assert counts is not None
    assert counts["codex"] == 1
    assert str(unreadable) not in delegate_router._DIRECTORY_TASK_STATE_CACHE.get(str(tasks_dir), {})

    monkeypatch.setattr(delegate_router, "_read_task_state", real_read)
    recovered: list[str] = []
    recovered_counts = state_router._in_flight_by_agent(tasks_dir, task_generation=recovered)
    assert recovered == [state_router._tasks_content_token(tasks_dir)]
    assert recovered_counts is not None
    assert recovered_counts["codex"] == 2


def test_db_skipping_scan_does_not_suppress_persistence_or_vanished_row_deletion(tmp_path, monkeypatch):
    """Directory-only scans must not poison a later scan's SQLite updates."""
    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    vanished = tasks_dir / "vanished.json"
    vanished.write_text(json.dumps({"task_id": "vanished", "status": "done"}))
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 1
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    db_path = tasks_dir / ".task_cache.sqlite3"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("SELECT task_id FROM task_cache").fetchall() == [("vanished",)]

    vanished.unlink()
    archive = tasks_dir / "archive"
    archive.mkdir()
    added = archive / "added.json"
    added.write_text(json.dumps({"task_id": "added", "status": "done"}))
    total, rows = delegate_router._delegate_task_rows(tasks_dir=tasks_dir)
    assert total == 1
    assert [row["task_id"] for row in rows] == ["added"]
    # The directory-only scan must leave the persistent index untouched.
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("SELECT task_id FROM task_cache").fetchall() == [("vanished",)]

    assert delegate_router.list_delegate_tasks(ctx=ctx)["tasks"][0]["task_id"] == "added"
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("SELECT task_id, status FROM task_cache ORDER BY task_id").fetchall() == [
            ("added", "done"),
        ]


@pytest.mark.parametrize("warm", [False, True], ids=["cold-schema", "dirty-batch"])
def test_task_inventory_reads_current_rows_while_sqlite_writer_is_locked(tmp_path, warm):
    """Defect class: schema setup or dirty batch writes block current inventory responses."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    db_path = tasks / ".task_cache.sqlite3"
    task = tasks / "changing.json"
    task.write_text('{"task_id":"changing","status":"spawning"}')
    if warm:
        assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 1
        delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
        task.write_text('{"task_id":"changing","status":"done"}')
    status = "done" if warm else "spawning"

    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(delegate_router.router, prefix="/api/delegate")
    client = _loopback_client(app)
    with ThreadPoolExecutor(max_workers=1) as readers, closing(sqlite3.connect(db_path)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        try:
            response = readers.submit(client.get, f"/api/delegate/tasks?status={status}").result(timeout=2)
            assert response.status_code == 200
            assert [(row["task_id"], row["status"]) for row in response.json()["tasks"]] == [("changing", status)]

            # Another scan can retire the first file before its queued insert is committed.
            task.unlink()
            (tasks / "replacement.json").write_text('{"task_id":"replacement","status":"spawning"}')
            latest = readers.submit(client.get, "/api/delegate/tasks?status=all").result(timeout=2)
            assert latest.status_code == 200
            assert [row["task_id"] for row in latest.json()["tasks"]] == ["replacement"]
        finally:
            lock.rollback()

    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT task_id, status FROM task_cache").fetchall() == [("replacement", "spawning")]


def test_directory_only_scan_computes_generation_in_one_pass_without_copying_persisted_cache(tmp_path, monkeypatch):
    """Defect class: duplicate task-store scan and full cache duplication on directory-only task_generation reads."""
    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_DIRECTORY_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    done_path = tasks_dir / "settled.json"
    live_path = tasks_dir / "live.json"
    done_path.write_text(json.dumps({"schema_version": 2, "task_id": "settled", "agent": "codex", "status": "done"}))
    live_path.write_text(json.dumps({"schema_version": 2, "task_id": "live", "agent": "codex", "status": "spawning"}))
    # Populate persisted cache first.
    assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == 2
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)

    scan_calls = 0
    real_iter = delegate_router.iter_task_record_stats

    def counting_iter(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        return real_iter(*args, **kwargs)

    monkeypatch.setattr(delegate_router, "iter_task_record_stats", counting_iter)
    generation: list[str] = []
    counts = state_router._in_flight_by_agent(tasks_dir, task_generation=generation, ctx=ctx)
    assert counts is not None and counts["codex"] == 1
    assert scan_calls == 1
    assert generation == [state_router._tasks_content_token(tasks_dir)]
    # Directory overlay must stay sparse instead of duplicating every persisted entry.
    assert delegate_router._DIRECTORY_TASK_STATE_CACHE.get(str(tasks_dir)) == {}

    # In-place rewrite invalidates and updates the sparse overlay without mutating _TASK_STATE_CACHE.
    live_path.write_text(json.dumps({"schema_version": 2, "task_id": "live", "agent": "codex", "status": "done"}))
    gen2: list[str] = []
    counts2 = state_router._in_flight_by_agent(tasks_dir, task_generation=gen2, ctx=ctx)
    assert counts2 is not None and counts2["codex"] == 0
    assert gen2 != generation
    assert gen2 == [state_router._tasks_content_token(tasks_dir)]
    assert set(delegate_router._DIRECTORY_TASK_STATE_CACHE.get(str(tasks_dir), {})) == {str(live_path)}


def test_recent_finished_tasks_skips_formatting_discarded_history_and_attaches_project(tmp_path, monkeypatch):
    """Defect class: scanning and OPSEC-formatting all historical task rows stalls /api/delegate/recent renewal."""
    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_DIRECTORY_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    for i in range(15):
        (tasks_dir / f"done-{i:02d}.json").write_text(json.dumps({
            "schema_version": 2,
            "task_id": f"done-{i:02d}",
            "agent": "codex",
            "status": "done",
            "repository": "machinery",
            "finished_at": f"2026-12-15T10:{i:02d}:00Z",
            "updated_at": f"2026-12-15T10:{i:02d}:00Z",
            "error": "boom" if i < 10 else None,
        }))
    for i in range(4):
        (tasks_dir / f"attn-{i:02d}.json").write_text(json.dumps({
            "schema_version": 2,
            "task_id": f"attn-{i:02d}",
            "agent": "codex",
            "status": "needs_finalize",
            "repository": "machinery",
            "started_at": f"2026-12-15T11:{i:02d}:00Z",
            "updated_at": f"2026-12-15T11:{i:02d}:00Z",
            "push_state": "unpushed",
            "commits_ahead": 1,
            "error": "needs finalize",
        }))

    # Warm the task cache once (simulating steady-state periodic refresh over 20k historical files).
    delegate_router.recent_finished_tasks(limit=3, ctx=ctx)

    formatted_ids: list[str] = []
    real_obs = delegate_router._task_observations

    def counting_obs(data, *args, **kwargs):
        formatted_ids.append(str(data.get("task_id")))
        return real_obs(data, *args, **kwargs)

    monkeypatch.setattr(delegate_router, "_task_observations", counting_obs)
    result = delegate_router.recent_finished_tasks(limit=3, ctx=ctx)
    assert result["total"] == 15
    assert [row["task_id"] for row in result["tasks"]] == ["done-14", "done-13", "done-12"]
    assert result["needs_attention"]["total"] == 4
    assert [row["task_id"] for row in result["needs_attention"]["tasks"]] == ["attn-03", "attn-02", "attn-01"]
    # Warm periodic refresh must format only the top-limit finished/attention rows, never discarded archive rows.
    assert len(formatted_ids) <= 6

    # HTTP /api/delegate/recent attaches project display names and publishes the 120s freshness bound.
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(delegate_router.router, prefix="/api/delegate")
    delegate_router.recent_snapshot(ctx).refresh()
    with _loopback_client(app) as client:
        resp = client.get("/api/delegate/recent")
        assert resp.status_code == 200
        assert float(resp.headers["X-Snapshot-Stale-After-S"]) == 120.0
        payload = resp.json()
        assert payload["total"] == 15
        assert payload["needs_attention"]["total"] == 4
        assert all(row["project"] == "machinery" for row in payload["tasks"])
        assert all(row["repo"] is None for row in payload["tasks"])
        wait_s = delegate_router.recent_snapshot(ctx).dormant_wait_s
        assert wait_s is None or wait_s >= 2.0


def test_recent_endpoint_withholds_private_and_hidden_repository_local_names(tmp_path, monkeypatch):
    """Defect class (F1 OPSEC): /api/delegate/recent leaks registered local names of private or hidden repos."""
    from lu_machinery.api import config as api_config

    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_DIRECTORY_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    for task_id, repo_slug in (
        ("priv-done", "private-vault-repo"),
        ("hidden-done", "hidden-public-repo"),
        ("priv-attn", "private-vault-repo"),
    ):
        is_attn = task_id.endswith("attn")
        (tasks_dir / f"{task_id}.json").write_text(json.dumps({
            "schema_version": 2,
            "task_id": task_id,
            "agent": "codex",
            "status": "needs_finalize" if is_attn else "done",
            "repository": repo_slug,
            "started_at": "2026-12-15T10:00:00Z",
            "finished_at": None if is_attn else "2026-12-15T10:05:00Z",
            "updated_at": "2026-12-15T10:05:00Z",
        }))

    fake_catalog = {
        "priv": delegate_router.FleetRepo(
            key="priv",
            github="org/private-vault-repo",
            local_name="private-vault-repo",
            role="private",
            default=False,
            security_alerts=False,
            repository_id="org/private-vault-repo",
            visibility="private",
        ),
        "hid": delegate_router.FleetRepo(
            key="hid",
            github="org/hidden-public-repo",
            local_name="hidden-public-repo",
            role="public",
            default=False,
            security_alerts=False,
            repository_id="org/hidden-public-repo",
            visibility="public",
        ),
    }
    monkeypatch.setattr(delegate_router, "_fleet_catalog", lambda: fake_catalog)
    monkeypatch.setattr(
        api_config,
        "monitor_projects",
        lambda: api_config.MonitorProjects(
            named={},
            hidden=frozenset({"hid"}),
            hidden_slugs=frozenset({"org/hidden-public-repo"}),
            active_slugs=frozenset(),
            aggregate_keys={},
            reason=None,
        ),
    )

    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(delegate_router.router, prefix="/api/delegate")
    delegate_router.recent_snapshot(ctx).refresh()
    with _loopback_client(app) as client:
        resp = client.get("/api/delegate/recent")
        assert resp.status_code == 200
        assert "private-vault-repo" not in resp.text
        assert "hidden-public-repo" not in resp.text
        payload = resp.json()
        by_id = {row["task_id"]: row for row in payload["tasks"]}
        assert by_id["priv-done"]["repo"] is None
        assert by_id["priv-done"]["project"] == "Private project"
        assert by_id["hidden-done"]["repo"] is None
        assert by_id["hidden-done"]["project"] is None
        attn_by_id = {row["task_id"]: row for row in payload["needs_attention"]["tasks"]}
        assert attn_by_id["priv-attn"]["repo"] is None
        assert attn_by_id["priv-attn"]["project"] == "Private project"


def test_sqlite_cache_v4_to_v5_upgrade_rebuilds_visibility_evidence_and_strips_internal_key(tmp_path, monkeypatch):
    """Defect class: pre-upgrade record-v4 SQLite rows survive upgrade without visibility evidence or leak _vis."""
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import reader as telemetry_reader

    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    pub_repo = "synth-org/synth-pub"
    pub = tasks_dir / "pub-upgrade.json"
    priv = tasks_dir / "priv-upgrade.json"
    pub.write_text(json.dumps({"schema_version": 2, "task_id": "pub-upgrade", "status": "done", "repository": pub_repo}))
    priv.write_text(json.dumps({
        "schema_version": 2, "task_id": "priv-upgrade", "status": "done", "repository": pub_repo,
        "options": {"data_class": "private_docs"},
    }))

    # Seed an authentic pre-upgrade record-v4 cache (no _vis in observations).
    delegate_router.list_delegate_tasks(ctx=ctx)
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    db_path = tasks_dir / ".task_cache.sqlite3"
    with sqlite3.connect(db_path) as db:
        for path_str, fp_raw in db.execute("SELECT path, fingerprint FROM task_cache").fetchall():
            fp = json.loads(fp_raw)
            assert fp[0].startswith("record-v5:")
            fp[0] = fp[0].replace("record-v5:", "record-v4:")
            db.execute("UPDATE task_cache SET fingerprint=?, observations=? WHERE path=?",
                       (json.dumps(fp), json.dumps({"schema_version": 2}), path_str))

    # Restart under public visibility: pre-upgrade rows must be rejected, re-read, upgraded to v5, and _vis stripped.
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: {
        "synth": FleetRepo("synth", pub_repo, "synth", "public-synth", visibility="public"),
    })
    reads: list[str] = []
    real_read = delegate_router._read_task_state

    def spy_read(*args, **kwargs):
        reads.append(args[0])
        return real_read(*args, **kwargs)

    monkeypatch.setattr(delegate_router, "_read_task_state", spy_read)
    with telemetry_reader.public_visibility(frozenset({("synth", pub_repo)})):
        upgraded = delegate_router.list_delegate_tasks(ctx=ctx)
    assert [row["task_id"] for row in upgraded["tasks"]] == ["pub-upgrade"]
    assert "_vis" not in upgraded["tasks"][0]
    assert set(reads) == {str(pub), str(priv)}

    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        stored = db.execute("SELECT fingerprint, observations FROM task_cache").fetchall()
    assert len(stored) == 2
    assert all(json.loads(fp)[0].startswith("record-v5:") and "_vis" in json.loads(obs) for fp, obs in stored)

    # Second restart uses upgraded v5 SQLite rows with zero disk reads while keeping privacy enforcement intact.
    reads.clear()
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    with telemetry_reader.public_visibility(frozenset({("synth", pub_repo)})):
        reloaded = delegate_router.list_delegate_tasks(ctx=ctx)
    assert [row["task_id"] for row in reloaded["tasks"]] == ["pub-upgrade"]
    assert "_vis" not in reloaded["tasks"][0]
    assert reads == []
