"""Tests for delegate monitor API endpoints."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import lu_machinery.api.config as api_config
import lu_machinery.api.delegate_router as delegate_router
import lu_machinery.api.state_helpers as state_helpers
from lu_machinery.api.main import app
from tests.wait_helpers import wait_until

_LISTENER_ORIGIN = f"http://{api_config.API_HOST}:{api_config.API_PORT}"


def _loopback_client(target, **kwargs):
    return TestClient(target, client=("127.0.0.1", 50000), base_url=_LISTENER_ORIGIN, **kwargs)


client = _loopback_client(app, raise_server_exceptions=False)


@contextmanager
def _snapshot_client(ctx=None):
    snapshot_app = FastAPI()
    snapshot_app.state.ctx = ctx or app.state.ctx
    snapshot_app.include_router(delegate_router.router, prefix="/api/delegate")
    with _loopback_client(snapshot_app) as running:
        for snapshot in (delegate_router.active_snapshot(snapshot_app.state.ctx),
                         delegate_router.recent_snapshot(snapshot_app.state.ctx)):
            def _snapshot_ready(snap=snapshot) -> bool:
                status_code: int | None = None
                try:
                    snap.read()
                    return True
                except HTTPException as exc:
                    status_code = exc.status_code
                assert status_code == 503
                return False

            wait_until(_snapshot_ready, timeout=5.0, interval=0.01, message="initial snapshot did not become ready")
        yield running


def _active_get():
    # These legacy clients omit ASGI startup. Exercise the real router lifespan.
    with _snapshot_client() as snapshot_client:
        return snapshot_client.get("/api/delegate/active")


def _pin_tasks_dir(monkeypatch, tasks_dir: Path):
    """Redirect delegate task reads to a disposable tasks directory."""
    tasks_dir = Path(tasks_dir)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    ctx = app.state.ctx.with_roots(batch_state_dir=tasks_dir.parent)
    monkeypatch.setattr(app.state, "ctx", ctx)
    # Patch the canonical factory (used by shared resolve_context) and the
    # router re-export kept for monkeypatch compatibility after #7496.
    import lu_machinery.api.monitor_context as monitor_context

    monkeypatch.setattr(monitor_context, "production_context", lambda: ctx)
    monkeypatch.setattr(delegate_router, "production_context", lambda: ctx)
    monkeypatch.setattr(delegate_router, "_tasks_dir", lambda ctx=None: tasks_dir)
    return ctx


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _write_task(path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _task_payload(task_id: str, **overrides) -> dict:
    started = datetime.now(UTC) - timedelta(minutes=5)
    payload = {
        "task_id": task_id,
        "agent": "codex",
        "model": "gpt-5.5",
        "effort": "high",
        "cli_version": "0.123.0",
        "mode": "workspace-write",
        "cwd": "/tmp/repo",
        "pid": 12345,
        "status": "done",
        "started_at": _iso(started),
        "finished_at": _iso(started + timedelta(seconds=30)),
        "duration_s": 30.0,
        "prompt_chars": 10,
        "response_chars": 20,
        "result_file": None,
        "returncode": 0,
        "stderr_excerpt": None,
    }
    payload.update(overrides)
    return payload


def test_tasks_lists_state_files(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "first.json", _task_payload("first", started_at=_iso(datetime.now(UTC) - timedelta(minutes=10))))
    _write_task(tasks_dir / "second.json", _task_payload("second", started_at=_iso(datetime.now(UTC) - timedelta(minutes=1))))

    response = client.get("/api/delegate/tasks")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert data["tasks"][0]["task_id"] == "second"
    assert data["tasks"][1]["task_id"] == "first"
    assert data["tasks"][0]["model"] == "gpt-5.5"
    assert data["tasks"][0]["effort"] == "high"
    assert data["tasks"][0]["cli_version"] == "0.123.0"
    assert "substitution" not in data["tasks"][0]


def test_tasks_reuses_cached_status_across_page_limits(tmp_path, monkeypatch):
    """Defect class: a cached route recomputes on every call."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "first.json", _task_payload("first", started_at="2026-01-01T00:00:00Z"))
    _write_task(tasks_dir / "second.json", _task_payload("second", started_at="2026-01-01T00:01:00Z"))
    scans = []
    list_tasks = delegate_router.list_delegate_tasks

    def collect(**kwargs):
        scans.append(kwargs["status"])
        return list_tasks(**kwargs)

    monkeypatch.setattr(delegate_router, "list_delegate_tasks", collect)
    from lu_machinery.api import state_helpers

    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: 1000.0)
    first = client.get("/api/delegate/tasks?status=done&limit=1")
    second = client.get("/api/delegate/tasks?status=done&limit=2")
    assert first.status_code == second.status_code == 200
    assert first.json()["total"] == second.json()["total"] == 2
    assert [row["task_id"] for row in first.json()["tasks"]] == ["second"]
    assert [row["task_id"] for row in second.json()["tasks"]] == ["second", "first"]
    assert scans == ["done"]


def test_tasks_status_filter(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "done.json", _task_payload("done", status="done"))
    _write_task(tasks_dir / "running.json", _task_payload("running", status="running"))

    response = client.get("/api/delegate/tasks?status=done")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["tasks"][0]["task_id"] == "done"
    assert data["tasks"][0]["status"] == "done"


def test_tasks_timeout_status_is_distinct_from_failed(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "timeout.json", _task_payload("timeout", status="timeout"))
    _write_task(tasks_dir / "failed.json", _task_payload("failed", status="failed"))

    timeout_response = client.get("/api/delegate/tasks?status=timeout")
    failed_response = client.get("/api/delegate/tasks?status=failed")

    assert timeout_response.status_code == 200
    assert failed_response.status_code == 200
    assert [task["task_id"] for task in timeout_response.json()["tasks"]] == ["timeout"]
    assert [task["task_id"] for task in failed_response.json()["tasks"]] == ["failed"]


def test_tasks_attention_status_filters_are_queryable(tmp_path, monkeypatch):
    """``needs_finalize``/``no_deliverable`` are real settle states — the API
    must not 422 when an orchestrator filters by them (#5800 review)."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "finalize.json", _task_payload("finalize", status="needs_finalize"))
    _write_task(tasks_dir / "nodeliv.json", _task_payload("nodeliv", status="no_deliverable"))

    finalize_response = client.get("/api/delegate/tasks?status=needs_finalize")
    nodeliv_response = client.get("/api/delegate/tasks?status=no_deliverable")

    assert finalize_response.status_code == 200
    assert nodeliv_response.status_code == 200
    assert [task["task_id"] for task in finalize_response.json()["tasks"]] == ["finalize"]
    assert [task["task_id"] for task in nodeliv_response.json()["tasks"]] == ["nodeliv"]


def test_active_lists_only_live_running_tasks(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)

    def fake_kill(pid: int, sig: int) -> None:
        if pid == 222:
            raise ProcessLookupError

    monkeypatch.setattr(delegate_router.os, "kill", fake_kill)
    _write_task(tasks_dir / "running.json", _task_payload("running", status="running", pid=111))
    _write_task(tasks_dir / "zombie.json", _task_payload("zombie", status="running", pid=222))
    _write_task(tasks_dir / "done.json", _task_payload("done", status="done", pid=333))

    response = _active_get()

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["tasks"][0]["task_id"] == "running"


def test_active_refresh_completes_while_large_history_is_writing(tmp_path, monkeypatch):
    """Defect class: a history-wide cache write blocks fresh active membership."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    tasks = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks)
    archive = tasks / delegate_router.TASK_ARCHIVE_DIR_NAME
    _write_task(tasks / "settled.json", _task_payload("settled"))
    _write_task(archive / "archived.json", _task_payload("archived"))
    for task_id in ("finishing", "still-active"):
        _write_task(tasks / f"{task_id}.json", _task_payload(task_id, status="spawning", pid=None))

    saving = Event()
    release = Event()
    save = delegate_router._save_task_cache_entries

    def hold_history_write(*args, **kwargs):
        # Model a long history write without making the scan itself expensive.
        saving.set()
        release.wait()
        return save(*args, **kwargs)

    monkeypatch.setattr(delegate_router, "_save_task_cache_entries", hold_history_write)
    with ThreadPoolExecutor(max_workers=2) as workers:
        history = workers.submit(delegate_router.recent_finished_tasks, ctx=ctx)
        try:
            assert saving.wait(10), "history scan did not reach its cache write"
            _write_task(tasks / "finishing.json", _task_payload("finishing"))
            _write_task(tasks / "new-task.json", _task_payload("new-task", status="spawning", pid=None))
            active = workers.submit(delegate_router.active_snapshot(ctx).refresh)
            active.result(timeout=5)
            response = client.get("/api/delegate/active")
            assert response.status_code == 200
            result = response.json()
            assert result["total"] == 2
            assert {row["task_id"] for row in result["tasks"]} == {"new-task", "still-active"}
        finally:
            release.set()
            history_result = history.result(timeout=5)
            delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    assert history_result["total"] == 2


def test_task_state_path_stays_under_tasks_dir(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _pin_tasks_dir(monkeypatch, tasks_dir)

    for task_id in ("normal", "agent/task", "../../etc/passwd", r"..\..\windows"):
        path = Path(delegate_router._task_state_path(task_id))
        resolved = path.resolve()
        assert resolved == tasks_dir.resolve() / resolved.name
        assert resolved.is_relative_to(tasks_dir.resolve())


@pytest.mark.parametrize(
    ("peer", "headers", "reason"),
    [
        ("127.0.0.1", {"X-Forwarded-For": "192.0.2.1"}, "forwarding_header_present"),
        ("127.0.0.1", {"Forwarded": "for=192.0.2.1"}, "forwarding_header_present"),
        ("127.0.0.1", {"X-Forwarded-Host": "other.example"}, "forwarding_header_present"),
        ("192.0.2.1", {}, "non_loopback_peer"),
        ("127.0.0.1", {"Host": "other.example"}, "invalid_host"),
        ("127.0.0.1", {"Origin": "https://other.example"}, "invalid_origin"),
        ("127.0.0.1", {"Sec-Fetch-Site": "cross-site"}, "cross_site_request"),
    ],
)
def test_task_detail_refuses_untrusted_reads_before_task_or_nonce_lookup(
    tmp_path, monkeypatch, peer, headers, reason
):
    """Defect class: task metadata, results, existence or nonce disclosed before caller validation."""
    tasks = tmp_path / "tasks"
    # Mount only the router so browser middleware cannot mask a missing route guard.
    target = FastAPI()
    target.state.ctx = _pin_tasks_dir(monkeypatch, tasks)
    target.include_router(delegate_router.router, prefix="/api/delegate")
    result = tasks / "sample.result"
    result.write_text("fixture result", encoding="utf-8")
    _write_task(
        tasks / "sample.json",
        _task_payload("sample", repository_id="example/fixture", run_nonce="current", result_file=str(result)),
    )
    caller = TestClient(target, client=(peer, 50000), base_url=_LISTENER_ORIGIN)
    _write_task(tasks / "unknown.json", _task_payload("unknown", run_nonce="current"))
    paths = ("sample", "sample?run_nonce=current", "sample?run_nonce=stale", "unknown",
             "unknown?run_nonce=current", "missing", "missing?run_nonce=stale")
    with patch.object(
        delegate_router, "get_delegate_task_detail", wraps=delegate_router.get_delegate_task_detail
    ) as lookup:
        for path in paths:
            response = caller.get(f"/api/delegate/tasks/{path}", headers=headers)
            assert response.status_code == 403
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {"detail": "Forbidden", "reason": reason}
        lookup.assert_not_called()


@pytest.mark.parametrize(("peer", "headers"), [
    ("127.0.0.1", {"Forwarded": "for=192.0.2.1"}),
    ("192.0.2.1", {}),
])
@pytest.mark.parametrize(("route", "public_ids"), [
    ("tasks", {"public-spawning", "public-done", "public-needs-finalize"}),
    ("active", {"public-spawning"}),
    ("active?view=monitor", {"public-spawning"}),
    ("recent", {"public-done"}),
])
def test_legacy_lists_isolate_public_rows_counts_and_local_caches(tmp_path, monkeypatch, peer, headers, route, public_ids):
    """Defect class: legacy lists reuse local pages or snapshots and disclose unconfirmed tasks."""
    from lu_machinery.api import git_hygiene_router

    tasks = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks)
    target = FastAPI()
    target.state.ctx = ctx
    target.state.snapshot_mode = "legacy"
    target.include_router(delegate_router.router, prefix="/api/delegate")
    catalog = {
        key: delegate_router.FleetRepo(key, f"example/{key}", f"{key}-local", key, visibility=key)
        for key in ("public", "private")
    }
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: catalog)
    links = [{"issue": n, "repo": f"example/{key}"} for n, key in enumerate(("public", "private", "unknown"), 1)]
    for key in ("public", "private", "unknown"):
        for status in ("spawning", "done", "needs_finalize"):
            task_id = f"{key}-{status}".replace("_", "-")
            _write_task(tasks / f"{task_id}.json", _task_payload(
                task_id, status=status, pid=None, repository_id=f"example/{key}",
                error="internal diagnostic", dor_preflight={"issue_repositories": links},
            ))
    delegate_router.active_snapshot(ctx).refresh()
    delegate_router.recent_snapshot(ctx).refresh()
    local = _loopback_client(target)
    remote = TestClient(target, base_url=_LISTENER_ORIGIN, client=(peer, 50000))
    path = f"/api/delegate/{route}"
    before = local.get(path)
    assert before.status_code == 200 and before.json()["total"] == 3 * len(public_ids)
    if route == "tasks":
        assert "example/private" in before.text and "internal diagnostic" in before.text
    if route == "active":
        assert "private-local" in before.text

    confirmed = frozenset({("public", "example/public")})
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _: confirmed)
    response = remote.get(path, headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == len(data["tasks"]) == len(public_ids)
    assert all(value not in response.text for value in ("private-", "unknown-", "example/private", "example/unknown",
                                                        "Private project", "internal diagnostic"))
    if route != "active?view=monitor":
        assert {row["task_id"] for row in data["tasks"]} == public_ids
    if route == "tasks":
        for row in data["tasks"]:
            assert row["linked_issues"] == [{"issue": 1, "repository": "example/public"}]
            assert "error" not in row
    if route == "recent":
        assert data["needs_attention"]["total"] == 1
        assert [row["task_id"] for row in data["needs_attention"]["tasks"]] == ["public-needs-finalize"]

    # Never serve the page if its proof expires during the scan.
    with patch.object(git_hygiene_router, "confirmed_public_by_key", side_effect=[confirmed, frozenset()]):
        revoked = remote.get(path, headers=headers)
        assert revoked.status_code == 503 and revoked.headers["cache-control"] == "no-store"
        assert revoked.json() == {"detail": "visibility_unconfirmed"}

    confirmed = frozenset()
    empty = remote.get(path, headers=headers)
    assert empty.status_code == 200 and empty.json()["total"] == 0 and not empty.json()["tasks"]
    assert local.get(path).json() == before.json()


def test_starts_waiting_for_capacity_are_listed_for_local_reads_only(tmp_path, monkeypatch):
    """Defect class (#2996): a queued start is invisible on Monitor, or its task and limit reach a public reader."""
    from lu_machinery.api import git_hygiene_router

    tasks = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks)
    elsewhere = tmp_path / "elsewhere"  # the serving process's own store, which is not the one this Monitor shows
    monkeypatch.setenv("LU_TASKS_DIR", str(elsewhere))
    (tasks / "admission-queue").mkdir()
    ticket = {
        "file": "a.json", "task_id": "private-waiting", "run_nonce": "n", "agent": "codex", "model": "gpt-6.2-sol",
        "mode": "workspace-write", "repo": "private", "server": None, "servers": ["main"], "submitter": "private-parent",
        "brief_sha256": "0" * 64,
        "queued_at": (datetime.now(UTC) - timedelta(seconds=300)).isoformat(), "tries": 2, "write": True, "cancelling": False,
        "review": False, "host_full": True, "limits": ["write_workers", "load", "/private/path"], "pid": 0, "process_start": None,
        "line": {"meter": "codex:b", "used_pct": 40.0, "line_pct": 31.0, "starts_at": "2026-12-26T04:00:00Z", "unknown": "/private/x"},
    }
    (tasks / "admission-queue" / "a.json").write_text(json.dumps(ticket), encoding="utf-8")
    (elsewhere / "admission-queue").mkdir(parents=True)
    (elsewhere / "admission-queue" / "c.json").write_text(
        json.dumps({**ticket, "file": "c.json", "task_id": "other-store", "queued_at": "2026-01-01T00:00:00+00:00"}), encoding="utf-8")
    # One that already runs is a task, not a waiting start.
    (tasks / "admission-queue" / "b.json").write_text(json.dumps({**ticket, "file": "b.json", "task_id": "started"}), encoding="utf-8")
    (tasks / "started.json").write_text(json.dumps({"task_id": "started", "run_nonce": "n", "status": "running", "pid": 1}),
                                        encoding="utf-8")
    target = FastAPI()
    target.state.ctx = ctx
    target.state.snapshot_mode = "legacy"
    target.include_router(delegate_router.router, prefix="/api/delegate")
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _: frozenset({("public", "example/public")}))
    delegate_router.active_snapshot(ctx).refresh()
    local = _loopback_client(target)
    [row] = local.get("/api/delegate/active").json()["queued"]
    assert 300 <= row.pop("age_s") < 360 and row.pop("queued_at")
    assert row == {
        "task_id": "private-waiting", "agent": "codex", "model": "gpt-6.2-sol", "priority": "ordinary", "position": 1,
        "tries": 2, "waiter_alive": False, "cancelling": False, "limits": ["write_workers", "load"],
        "line": {"meter": "codex:b", "used_pct": 40.0, "line_pct": 31.0, "starts_at": "2026-12-26T04:00:00Z"},
    }
    assert "queued" not in local.get("/api/delegate/active?view=monitor").json()
    public = TestClient(target, base_url=_LISTENER_ORIGIN, client=("203.0.113.7", 50000)).get("/api/delegate/active")
    assert public.status_code == 200 and "queued" not in public.json() and "private" not in public.text


def test_owner_priority_is_exposed_on_delegate_active_without_free_text_reason(tmp_path, monkeypatch):
    """Defect class (machinery#3622): owner priority is invisible on /api/delegate/active or leaks free-text reason."""
    import os

    from lu_machinery.api import git_hygiene_router
    from lu_machinery.dispatcher import worker
    from lu_machinery.orchestration import dead_worker_state

    tasks = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks)
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    (tasks / "admission-queue").mkdir()
    now = datetime.now(UTC)
    base_ticket = {
        "run_nonce": "n", "agent": "codex", "model": "gpt-6.2-sol", "mode": "workspace-write",
        "repo": "public", "server": None, "servers": ["main"], "submitter": "claude-cto",
        "brief_sha256": "0" * 64, "tries": 1, "write": True, "cancelling": False,
        "holds_back": True, "waits_for": ["load"], "limits": ["load"],
        "pid": os.getpid(), "process_start": worker._identity(os.getpid()),
        "line": None,
    }
    # Legacy ticket without a priority field (ordinary), a review ticket, and a newer owner-priority ticket.
    (tasks / "admission-queue" / "a.json").write_text(json.dumps({
        **base_ticket, "file": "a.json", "task_id": "ord-old", "review": False,
        "queued_at": (now - timedelta(seconds=600)).isoformat(),
    }), encoding="utf-8")
    (tasks / "admission-queue" / "b.json").write_text(json.dumps({
        **base_ticket, "file": "b.json", "task_id": "rev-mid", "mode": "read-only", "write": False, "review": True,
        "queued_at": (now - timedelta(seconds=300)).isoformat(),
    }), encoding="utf-8")
    (tasks / "admission-queue" / "c.json").write_text(json.dumps({
        **base_ticket, "file": "c.json", "task_id": "owner-new", "review": False,
        "priority": "owner", "priority_reason": "secret /private/path reason",
        "queued_at": (now - timedelta(seconds=10)).isoformat(),
    }), encoding="utf-8")
    # Running owner task and running task with invalid priority string.
    (tasks / "live-owner.json").write_text(json.dumps({
        "task_id": "live-owner", "run_nonce": "r1", "status": "running", "pid": os.getpid(),
        "agent": "codex", "model": "gpt-6.2-sol", "started_at": now.isoformat(),
        "priority": "owner", "priority_reason": "secret /private/live reason",
    }), encoding="utf-8")
    (tasks / "live-bad.json").write_text(json.dumps({
        "task_id": "live-bad", "run_nonce": "r2", "status": "running", "pid": os.getpid(),
        "agent": "codex", "model": "gpt-6.2-sol", "started_at": now.isoformat(),
        "priority": "/private/dirty",
    }), encoding="utf-8")

    target = FastAPI()
    target.state.ctx = ctx
    target.state.snapshot_mode = "legacy"
    target.include_router(delegate_router.router, prefix="/api/delegate")
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _: frozenset({("public", "example/public")}))
    delegate_router.active_snapshot(ctx).refresh()
    payload = _loopback_client(target).get("/api/delegate/active").json()

    queued = payload["queued"]
    assert [(row["task_id"], row["priority"], row["position"]) for row in queued] == [
        ("owner-new", "owner", 1),
        ("rev-mid", "review", 2),
        ("ord-old", "ordinary", 3),
    ]
    by_id = {row["task_id"]: row for row in payload["tasks"]}
    assert by_id["live-owner"]["priority"] == "owner"
    assert "priority" not in by_id["live-bad"]
    assert "/private/" not in json.dumps(payload) and "priority_reason" not in json.dumps(payload)

    # Verify fleet.html highlights owner priority on both queued and running tasks.
    import subprocess

    from lu_machinery.common.repo_root import machinery_path

    rendered = subprocess.run(
        ["node", "-e", """
const fs = require("fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderWorkers};")(machinery);
const active = JSON.parse(process.argv[1]);
const fleet = {hosts: [{host_id: "main", worker_freshness: "fresh", workers_status: "reported",
  workers: [{id: "live-owner", agent: "codex", source: "delegate", state: "live", age_s: 30}]}]};
process.stdout.write(api.renderWorkers(fleet, active, "fresh"));
""", json.dumps(payload)],
        cwd=machinery_path("api/dashboards"), check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    assert '<td data-label="Priority" class="warn">owner</td>' in rendered
    assert "Owner priority · Running task" in rendered


def test_task_detail_truncates_large_result(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _pin_tasks_dir(monkeypatch, tasks_dir)
    # Production writes ``.result`` siblings under TASKS_DIR; reads are
    # containment-checked there (CodeQL py/path-injection).
    result_file = tasks_dir / "large.result"
    result_file.write_text("x" * (70 * 1024), encoding="utf-8")
    _write_task(
        tasks_dir / "large.json",
        _task_payload("large", result_file=str(result_file), status="done"),
    )

    response = client.get("/api/delegate/tasks/large")

    assert response.status_code == 200
    data = response.json()
    assert data["result_truncated"] is True
    assert len(data["result"].encode("utf-8")) <= delegate_router.RESULT_BYTES_LIMIT


def test_task_detail_falls_back_to_archived_record_and_result(tmp_path, monkeypatch):
    """#8625: an archived record keeps its hot-directory result_file path."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    archive = tasks_dir / delegate_router.TASK_ARCHIVE_DIR_NAME
    _write_task(
        archive / "old.json",
        _task_payload("old", result_file=str(tasks_dir / "old.result"), status="done"),
    )
    (archive / "old.result").write_text("archived reply", encoding="utf-8")

    response = client.get("/api/delegate/tasks/old")

    assert response.status_code == 200
    data = response.json()
    assert data["task"]["task_id"] == "old"
    assert data["result"] == "archived reply"


def test_task_detail_never_publishes_a_turns_lease_envelope(tmp_path, monkeypatch):
    """Defect class: lease takeover by an unauthorized local caller. A dispatch turn's record keeps its exact
    Monitor lease envelope; serving it on task detail let any loopback reader renew or release the turn's lease."""
    from lu_machinery.dispatcher.host_admission import TURN_LEASE_KEY

    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"session_id": "turn-session-x", "lease_id": "turn-lease-x"}}
    # A terminal-abandon succession receipt copies the driver's lease, also inside preserved artifacts.
    authority = {"stream_id": "epic:1", "session_id": "session-d", "lease_id": "lease-driver", "generation": 1}
    receipt = {"succession": {"schema": "terminal-abandon-succession.v1", "authority": authority}}
    nested = {"worktree_abandon": receipt, "preserved_artifacts": [{"abandon_proof": receipt}]}
    for path, task_id in ((tasks_dir / "turn-hot.json", "turn-hot"), (tasks_dir / "archive" / "turn-old.json", "turn-old")):
        _write_task(path, {**_task_payload(task_id, status="done"), TURN_LEASE_KEY: envelope, **nested})
        data = client.get(f"/api/delegate/tasks/{task_id}").json()
        assert data["task"]["task_id"] == task_id and TURN_LEASE_KEY not in data["task"], data
        assert data["task"]["worktree_abandon"]["succession"]["authority"]["generation"] == 1  # the receipt stays
        assert "turn-lease-x" not in json.dumps(data) and "lease-driver" not in json.dumps(data)


def test_task_listing_keeps_archived_history_and_active_views_stay_hot(tmp_path, monkeypatch):
    """#8625: status=all and terminal filters read archive/; active queries read the hot directory only."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "hot-done.json", _task_payload("hot-done"))
    _write_task(tasks_dir / "hot-failed.json", _task_payload("hot-failed", status="failed"))
    _write_task(tasks_dir / "archive" / "old-done.json", _task_payload("old-done"))
    # Never produced by archive; proves active queries do not look there.
    _write_task(tasks_dir / "archive" / "parked.json", _task_payload("parked", status="needs_finalize"))

    assert client.get("/api/delegate/tasks?status=all").json()["total"] == 4
    done = client.get("/api/delegate/tasks?status=done").json()
    assert sorted(row["task_id"] for row in done["tasks"]) == ["hot-done", "old-done"]
    assert client.get("/api/delegate/tasks?status=needs_finalize").json()["total"] == 0
    assert _active_get().json()["total"] == 0


def test_task_cache_drops_records_that_left_the_hot_directory(tmp_path, monkeypatch):
    """#8625: archived records leave the in-memory and SQLite task cache."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "keep.json", _task_payload("keep"))
    _write_task(tasks_dir / "gone.json", _task_payload("gone"))
    assert client.get("/api/delegate/tasks?status=all").json()["total"] == 2
    gone_path = str(tasks_dir / "gone.json")
    assert gone_path in delegate_router._TASK_STATE_CACHE

    (tasks_dir / "archive").mkdir()
    (tasks_dir / "gone.json").rename(tasks_dir / "archive" / "gone.json")
    archived_path = str(tasks_dir / "archive" / "gone.json")

    # The archived record keeps counting under its new path; the hot path leaves the cache.
    # The route serves its stored list until it ages out, so the next scan runs directly.
    assert delegate_router.list_delegate_tasks(status="all")["total"] == 2
    assert gone_path not in delegate_router._TASK_STATE_CACHE
    assert archived_path in delegate_router._TASK_STATE_CACHE
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    cached = delegate_router._load_task_cache_from_db(str(tasks_dir))
    assert gone_path not in cached
    assert {str(tasks_dir / "keep.json"), archived_path} <= set(cached)
    # A hot-only (active) scan never evicts the archive entries it did not read.
    _active_get()
    assert archived_path in delegate_router._TASK_STATE_CACHE
    (tasks_dir / "archive" / "gone.json").unlink()
    assert delegate_router.list_delegate_tasks(status="all")["total"] == 1
    assert archived_path not in delegate_router._TASK_STATE_CACHE


def test_task_detail_rejects_result_outside_tasks_dir(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    escape = tmp_path / "outside.result"
    escape.write_text("secret", encoding="utf-8")
    _write_task(
        tasks_dir / "escape.json",
        _task_payload("escape", result_file=str(escape), status="done"),
    )

    response = client.get("/api/delegate/tasks/escape")

    assert response.status_code == 200
    data = response.json()
    assert data["result"] is None
    assert data["result_truncated"] is False


def test_zombie_detection_works_on_dead_pid(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)

    def fake_kill(pid: int, sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(delegate_router.os, "kill", fake_kill)
    _write_task(
        tasks_dir / "zombie.json",
        _task_payload("zombie", status="running", pid=424242, finished_at=None, duration_s=None),
    )

    response = client.get("/api/delegate/tasks")

    assert response.status_code == 200
    task = response.json()["tasks"][0]
    assert task["task_id"] == "zombie"
    assert task["status"] == "zombie"
    assert task["alive"] is False


# Public summary keys include additive accounting projections, without repository attribution.
_LEGACY_DELEGATE_SUMMARY_KEYS = {
    "task_id",
    "agent",
    "model",
    "effort",
    "cli_version",
    "status",
    "started_at",
    "duration_s",
    "age_s",
    "updated_at",
    "alive",
    "observed_model",
    "identity_state",
    "observed_model_source",
    "observed_model_provenance",
}
_DELEGATE_SUMMARY_OBSERVATION_KEYS = {
    "run_nonce",
    "schema_version",
    "finished_at",
    "returncode",
    "head_sha",
    "remote_head_sha",
    "push_state",
    "commits_ahead",
    "worktree_dirty_on_exit",
    "claude_account",
    "codex_account",
    "delivery_pr",
    "research_role",
    "error",
}


def _assert_legacy_summary_shape(tasks: list) -> None:
    """Rows retain legacy keys, allow observations, and exclude repository identity."""
    for task in tasks:
        assert isinstance(task, dict)
        assert set(task) >= _LEGACY_DELEGATE_SUMMARY_KEYS
        assert set(task) <= _LEGACY_DELEGATE_SUMMARY_KEYS | _DELEGATE_SUMMARY_OBSERVATION_KEYS
        assert "repository" not in task
        assert "repository_id" not in task


def test_list_delegate_tasks_repository_filter_before_limit(tmp_path, monkeypatch):
    """Internal repository predicate filters before total/limit so public rows are not starved."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    public_repo = "learn-ukrainian/learn-ukrainian.github.io"
    private_repo = "other-org/other-private-repo"
    now = datetime.now(UTC)

    # >500 newer foreign/unclassified tasks that would consume the default page.
    for index in range(520):
        _write_task(
            tasks_dir / f"foreign-{index:04d}.json",
            _task_payload(
                f"foreign-{index:04d}",
                status="done",
                started_at=_iso(now - timedelta(seconds=index)),
                repository=private_repo,
                cwd=f"/Users/private/{private_repo}",
                worktree_path=f"/Users/private/.worktrees/dispatch/codex/foreign-{index}",
            ),
        )
    for index in range(30):
        _write_task(
            tasks_dir / f"unclassified-{index:04d}.json",
            _task_payload(
                f"unclassified-{index:04d}",
                status="done",
                started_at=_iso(now - timedelta(seconds=600 + index)),
                cwd=f"/Users/private/projects/{public_repo}",
                worktree_path=f"/Users/private/.worktrees/dispatch/codex/issue-{index}",
            ),
        )
    # Older public tasks that must still appear when the list is repo-scoped.
    public_ids = []
    for index in range(7):
        task_id = f"public-old-{index:04d}"
        public_ids.append(task_id)
        _write_task(
            tasks_dir / f"{task_id}.json",
            _task_payload(
                task_id,
                status="done",
                started_at=_iso(now - timedelta(days=2, minutes=index)),
                repository=public_repo,
            ),
        )
    _write_task(
        tasks_dir / "public-running.json",
        _task_payload(
            "public-running",
            status="running",
            pid=111,
            started_at=_iso(now - timedelta(days=3)),
            repository=public_repo,
            duration_s=None,
        ),
    )
    _write_task(
        tasks_dir / "public-spawning.json",
        _task_payload(
            "public-spawning",
            status="spawning",
            pid=None,
            started_at=_iso(now - timedelta(days=3, minutes=1)),
            repository_id=public_repo,
            duration_s=None,
        ),
    )
    _write_task(
        tasks_dir / "ambiguous.json",
        _task_payload(
            "ambiguous",
            status="done",
            started_at=_iso(now - timedelta(days=1)),
            repository=public_repo,
            repository_id=private_repo,
        ),
    )
    monkeypatch.setattr(delegate_router.os, "kill", lambda pid, sig: None)

    unscoped = delegate_router.list_delegate_tasks(status="all", limit=500)
    # Unscoped page is filled by newer foreign volume; older public rows drop off.
    assert unscoped["total"] > 500
    unscoped_ids = {t["task_id"] for t in unscoped["tasks"]}
    assert "foreign-0000" in unscoped_ids
    assert "public-old-0000" not in unscoped_ids
    # Privacy: raw private repository on disk must never appear in generic summaries.
    _assert_legacy_summary_shape(unscoped["tasks"])
    unscoped_blob = json.dumps(unscoped)
    assert "repository" not in unscoped_blob
    assert "repository_id" not in unscoped_blob
    assert private_repo not in unscoped_blob

    scoped = delegate_router.list_delegate_tasks(
        status="all", limit=500, repository=public_repo
    )
    assert scoped["total"] == 9  # 7 older + running + spawning; ambiguous omitted
    scoped_ids = {t["task_id"] for t in scoped["tasks"]}
    assert scoped_ids == set(public_ids) | {"public-running", "public-spawning"}
    # Scoped internal results still use the legacy public summary shape.
    _assert_legacy_summary_shape(scoped["tasks"])
    blob = json.dumps(scoped)
    assert "repository" not in blob
    assert "repository_id" not in blob
    assert private_repo not in blob
    assert public_repo not in blob
    assert "/Users/private/" not in blob
    assert "cwd" not in blob
    assert "worktree_path" not in blob

    active = delegate_router.active_delegate_tasks(repository=public_repo)
    assert active["total"] == 2
    assert {t["task_id"] for t in active["tasks"]} == {
        "public-running",
        "public-spawning",
    }
    _assert_legacy_summary_shape(active["tasks"])
    assert "repository" not in json.dumps(active)

    # Default HTTP surface stays unscoped and free of repository/path metadata.
    response = client.get("/api/delegate/tasks?status=all&limit=500")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == unscoped["total"]
    _assert_legacy_summary_shape(data["tasks"])
    http_blob = json.dumps(data)
    assert "repository" not in http_blob
    assert "repository_id" not in http_blob
    assert private_repo not in http_blob
    assert "/Users/private/" not in http_blob
    assert "worktree_path" not in http_blob

    active_http = _active_get()
    assert active_http.status_code == 200
    active_data = active_http.json()
    assert active_data["total"] == 2
    assert {row["task_id"] for row in active_data["tasks"]} == {
        "public-spawning", "public-running"}
    assert all("cli_version" not in row and "reason_code" in row for row in active_data["tasks"])
    active_http_blob = json.dumps(active_data)
    assert "repository" not in active_http_blob
    assert "repository_id" not in active_http_blob
    assert private_repo not in active_http_blob

    # repository query param is not a free-form public selector
    response_q = client.get(
        f"/api/delegate/tasks?status=all&limit=50&repository={public_repo}"
    )
    assert response_q.status_code == 200
    # Unknown query keys are ignored by FastAPI; response stays unscoped.
    assert response_q.json()["total"] == unscoped["total"]
    _assert_legacy_summary_shape(response_q.json()["tasks"])


def test_delegate_http_redacts_repository_even_when_task_state_has_private(
    tmp_path, monkeypatch
):
    """Unscoped /tasks and /active must never serialize repository/repository_id."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    private_repo = "secret-org/secret-private-infra"
    public_repo = "learn-ukrainian/learn-ukrainian.github.io"
    now = datetime.now(UTC)
    _write_task(
        tasks_dir / "private-running.json",
        _task_payload(
            "private-running",
            status="running",
            pid=222,
            started_at=_iso(now),
            repository=private_repo,
            repository_id=private_repo,
            delivery_pr=f"{private_repo}#42",
            cwd=f"/Users/private/{private_repo}",
        ),
    )
    _write_task(
        tasks_dir / "public-done.json",
        _task_payload(
            "public-done",
            status="done",
            started_at=_iso(now - timedelta(minutes=1)),
            repository=public_repo,
            delivery_pr=f"{public_repo}#43",
        ),
    )
    monkeypatch.setattr(delegate_router.os, "kill", lambda pid, sig: None)

    tasks_resp = client.get("/api/delegate/tasks?status=all&limit=50")
    active_resp = _active_get()
    assert tasks_resp.status_code == 200
    assert active_resp.status_code == 200
    tasks_body = tasks_resp.json()
    active_body = active_resp.json()
    recent_body = delegate_router.recent_finished_tasks()
    assert tasks_body["total"] == 2
    assert active_body["total"] == 1
    _assert_legacy_summary_shape(tasks_body["tasks"])
    assert active_body["tasks"][0]["status"] == "running"
    assert "cli_version" not in active_body["tasks"][0]
    assert {row["delivery_pr"] for row in tasks_body["tasks"]} == {"#42", "#43"}
    for body in (tasks_body, active_body, recent_body):
        blob = json.dumps(body)
        assert "repository" not in blob
        assert "repository_id" not in blob
        assert private_repo not in blob
        assert public_repo not in blob
        assert "secret-org" not in blob
        assert "/Users/private/" not in blob


def test_task_detail_detects_stale_run_nonce_split_brain(tmp_path, monkeypatch):
    """#7168: Monitor API task detail returns 409 Conflict if expected run_nonce mismatches."""
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(
        tasks_dir / "split-task.json",
        _task_payload(
            "split-task",
            status="done",
            run_nonce="round-1-stale-nonce",
        ),
    )

    # Reader queries with stale nonce from round 1 -> 200 OK
    resp_match = client.get("/api/delegate/tasks/split-task?run_nonce=round-1-stale-nonce")
    assert resp_match.status_code == 200
    assert resp_match.json()["task"]["run_nonce"] == "round-1-stale-nonce"

    # Reader queries with live nonce from round 2 -> 409 Conflict
    resp_mismatch = client.get("/api/delegate/tasks/split-task?run_nonce=round-2-live-nonce")
    assert resp_mismatch.status_code == 409
    assert "Task run_nonce mismatch" in resp_mismatch.json()["detail"]


def test_accounting_projection_survives_task_cache_restart_and_upgrade(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks_dir)
    expected = {
        "observed_model": "observed-model",
        "identity_state": "observed", "observed_model_source": "provider-init",
        "observed_model_provenance": {"requested_model": "attempt-model", "invocation_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"},
    }
    _write_task(tasks_dir / "observed.json", _task_payload("observed", model="accounting-model",
                requested_selector="requested-model", codex_account="b-sub", research_role="reviewer", delivery_pr="unit/public#12", **expected))
    _write_task(tasks_dir / "legacy.json", _task_payload("legacy", model="legacy-model"))

    def assert_rows():
        state_helpers.cache_invalidate(f"delegate-tasks:{ctx.roots!r}:")
        response = client.get("/api/delegate/tasks")
        assert response.status_code == 200
        rows = {row["task_id"]: row for row in response.json()["tasks"]}
        assert rows["observed"]["model"] == "accounting-model"
        assert rows["observed"]["codex_account"] == "b-sub"
        assert rows["observed"]["research_role"] == "reviewer"
        assert rows["observed"]["delivery_pr"] == "#12"
        assert {key: rows["observed"][key] for key in expected} == expected
        assert {key: rows["legacy"][key] for key in expected} == {
            "observed_model": None,
            "identity_state": "unknown", "observed_model_source": None, "observed_model_provenance": None,
        }
        delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)

    assert_rows()

    delegate_router._TASK_STATE_CACHE.clear()
    reloaded = delegate_router._load_task_cache_from_db(str(tasks_dir), ctx)
    assert len(reloaded) == 2
    # A process restart uses only the persisted cache when task mtimes match.
    delegate_router._TASK_STATE_CACHE.update(reloaded)
    read_task = delegate_router._read_task_state
    monkeypatch.setattr(delegate_router, "_read_task_state", lambda *a: (_ for _ in ()).throw(AssertionError("unexpected reread")))
    assert_rows()
    monkeypatch.setattr(delegate_router, "_read_task_state", read_task)
    # Persisted pre-upgrade projections can be non-null but lack the added observations.
    conn = delegate_router._init_task_cache_db(delegate_router._task_cache_db_path(str(tasks_dir)), ctx)
    for path, fingerprint in conn.execute("SELECT path, fingerprint FROM task_cache").fetchall():
        old = json.loads(fingerprint)
        old[0] = old[0].replace("record-v5:", "record-v3:")
        conn.execute("UPDATE task_cache SET fingerprint=?, observations=? WHERE path=?",
                     (json.dumps(old), '{"schema_version": 2}', path))
    conn.commit()
    conn.close()
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    assert_rows()
    # Entries from the old schema lack projections and must reload real tasks.
    conn = delegate_router._init_task_cache_db(delegate_router._task_cache_db_path(str(tasks_dir)), ctx)
    conn.execute("UPDATE task_cache SET model_accounting=NULL")
    conn.commit()
    conn.close()
    assert delegate_router._load_task_cache_from_db(str(tasks_dir), ctx) == {}
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    assert_rows()


def test_agy_account_allowlisted_on_task_list_and_rebuilt_from_v3_index(tmp_path, monkeypatch):
    """Defect class: /api/delegate/tasks leaks unallowlisted agy_account values, or an in-place upgrade
    from a record-v3 SQLite cache drops agy_account for unchanged task files."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    ctx = _pin_tasks_dir(monkeypatch, tasks_dir)
    valid_path = tasks_dir / "agy-b.json"
    valid_path.write_text(json.dumps({
        "task_id": "agy-b", "agent": "agy", "model": "claude-opus-5-5", "agy_account": "b",
        "status": "done", "started_at": "2026-12-11T10:00:00Z", "finished_at": "2026-12-11T10:05:00Z",
    }), encoding="utf-8")
    bad_path = tasks_dir / "agy-bad.json"
    bad_path.write_text(json.dumps({
        "task_id": "agy-bad", "agent": "agy", "model": "gemini-4-neon", "agy_account": "unexpected-evil",
        "status": "done", "started_at": "2026-12-11T10:01:00Z", "finished_at": "2026-12-11T10:06:00Z",
    }), encoding="utf-8")
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")

    def _rows_by_id():
        _, listed = delegate_router._delegate_task_rows(ctx=ctx)
        tasks_rows = {row["task_id"]: row for row in listed}
        recent_rows = {
            row["task_id"]: row
            for row in delegate_router._panel_tasks(delegate_router.recent_finished_tasks(ctx=ctx))["tasks"]
        }
        return tasks_rows, recent_rows

    # Fresh scan allowlists agy_account on both /api/delegate/tasks and /api/delegate/recent.
    tasks_rows, recent_rows = _rows_by_id()
    assert tasks_rows["agy-b"]["agy_account"] == "b"
    assert tasks_rows["agy-bad"]["agy_account"] is None
    assert recent_rows["agy-b"]["agy_account"] == "b"
    assert recent_rows["agy-bad"]["agy_account"] is None
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)

    # Simulate an existing record-v3 SQLite index whose stored observations omit agy_account.
    conn = delegate_router._init_task_cache_db(delegate_router._task_cache_db_path(str(tasks_dir)), ctx)
    for path, fingerprint in conn.execute("SELECT path, fingerprint FROM task_cache").fetchall():
        old = json.loads(fingerprint)
        old[0] = old[0].replace("record-v5:", "record-v3:")
        conn.execute(
            "UPDATE task_cache SET fingerprint=?, observations=? WHERE path=?",
            (json.dumps(old), '{"finished_at": "2026-12-11T10:05:00Z"}', path),
        )
    conn.commit()
    conn.close()
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")

    upgraded_tasks, upgraded_recent = _rows_by_id()
    assert upgraded_tasks["agy-b"]["agy_account"] == "b"
    assert upgraded_recent["agy-b"]["agy_account"] == "b"


def test_recent_finished_tasks_orders_instants_and_excludes_unsettled(tmp_path, monkeypatch):
    """Defect class: lexical timestamps and nonterminal rows corrupt the recent list before limiting."""
    tasks = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks)
    for task_id, status, finished in (
        ("earlier", "done", "2026-11-12T04:05:00Z"),
        ("later", "done", "2026-11-12T04:05:00.500000+00:00"),
        ("finalize", "needs_finalize", "2026-11-12T04:10:00Z"),
        ("settling", "settling", "2026-11-12T04:11:00Z"),
        ("dead", "running", "2026-11-12T04:12:00Z"),
    ):
        _write_task(tasks / f"{task_id}.json", _task_payload(task_id, status=status, finished_at=finished))
    monkeypatch.setattr(delegate_router, "_pid_alive", lambda pid: False)
    recent = delegate_router.recent_finished_tasks(ctx=ctx, limit=1)
    assert recent["total"] == 2
    assert [t["task_id"] for t in recent["tasks"]] == ["later"]
    assert recent["needs_attention"]["total"] == 3
    assert len(recent["needs_attention"]["tasks"]) == 1
    all_recent = delegate_router.recent_finished_tasks(ctx=ctx)
    assert {t["status"] for t in all_recent["needs_attention"]["tasks"]} == {"needs_finalize", "settling", "zombie"}
    # Settlement must leave the warning even when an old boolean flag survives.
    _write_task(tasks / "finalize.json", _task_payload("finalize", status="failed",
                finished_at="2026-11-12T04:10:00Z", needs_finalize=True))
    settled = delegate_router.recent_finished_tasks(ctx=ctx)
    assert settled["needs_attention"]["total"] == 2
    assert "finalize" not in {t["task_id"] for t in settled["needs_attention"]["tasks"]}
    assert "finalize" in {t["task_id"] for t in settled["tasks"]}

    active = delegate_router.active_delegate_tasks(ctx=ctx)
    assert active["total"] == 0
    assert delegate_router.active_delegate_count(ctx=ctx) == 0


def test_accounting_conflict_is_unknown_in_list_and_detail(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "conflict.json", _task_payload(
        "conflict", model="accounting-model", requested_selector="requested-model",
        observed_model="observed-model", identity_state="observed", observed_model_source="provider-init",
        observed_model_provenance={
            "requested_model": "attempt-model", "invocation_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        },
        model_identity={"actual_model_known": True, "actual_model": "conflicting-model", "source": "provider-init"},
    ))

    listed = client.get("/api/delegate/tasks")
    detail = client.get("/api/delegate/tasks/conflict")

    assert listed.status_code == detail.status_code == 200
    expected = {
        "observed_model": None,
        "identity_state": "unknown", "observed_model_source": None, "observed_model_provenance": None,
    }
    for record in (listed.json()["tasks"][0], detail.json()["task"]):
        assert record["model"] == "accounting-model"
        assert {key: record[key] for key in expected} == expected


def test_active_snapshot_never_collects_on_requests(tmp_path, monkeypatch):
    """Warm reads survive refresh work; collector failure cannot swallow shutdown cancellation."""
    import asyncio
    import threading
    from contextlib import suppress

    from lu_machinery.api import state_helpers

    tasks = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks)
    _write_task(tasks / "live.json", _task_payload("live", status="spawning", pid=None))
    snapshot = delegate_router.active_snapshot(ctx)
    snapshot.interval = 0.01
    collect_active = snapshot.compute
    entered = threading.Event()
    release = threading.Event()
    calls = []
    def collect():
        calls.append(True)
        if len(calls) == 1:
            return collect_active()
        entered.set()
        assert release.wait(5), "refresh was never released"
        return {"total": 0, "tasks": []}
    snapshot.compute = collect
    with _snapshot_client(ctx) as running:
        expected, _ = snapshot.read()
        assert expected["total"] == 1
        expected_http = running.get("/api/delegate/active").json()
        assert expected_http["total"] == 1
        # The internal per-repository worker counts reach the Projects line, never the public panel.
        assert sum(expected["live_by_repository"].values()) == 1
        assert "live_by_repository" not in expected_http
        # A task store that cannot be read gives no counts (unknown), never a fleet of zeroes.
        with monkeypatch.context() as local:
            local.setattr(delegate_router, "_tasks_dir", lambda _ctx: tmp_path / "absent")
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None
            # A regular file that is readable and executable is no task store either, and neither is a listing that fails.
            plain = tmp_path / "plain-file"
            plain.write_text("x")
            plain.chmod(0o755)
            local.setattr(delegate_router, "_tasks_dir", lambda _ctx: plain)
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None
            local.setattr(delegate_router, "_tasks_dir", lambda _ctx: tasks)
            # A directory that cannot be read and searched lists names but not their types: no counts either.
            local.setattr(delegate_router.os, "access", lambda *_args: False)
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None
            local.undo()
            local.setattr(delegate_router, "_tasks_dir", lambda _ctx: tasks)

            def failing_listing(_path):
                raise OSError(5, "input/output error")

            local.setattr(delegate_router.os, "scandir", failing_listing)
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None
        # A listed record that cannot be read may be a live worker: no counts either, until it reads again.
        (tasks / "live.json").chmod(0o000)
        try:
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None
        finally:
            (tasks / "live.json").chmod(0o644)
        assert sum(delegate_router._active_snapshot_tasks(ctx)["live_by_repository"].values()) == 1
        # So may a damaged record (cut short, not UTF-8, or JSON that is not an object, which may hold a
        # record, #1440), one of a newer schema, or one whose status is missing, empty or not a string,
        # before and after the history scan has cached it; any other string status is a writer-declared
        # non-live state, so it leaves the counts known.
        damaged = tasks / "other.json"
        v2 = {"schema_version": 2, "task_id": "other"}
        for body in (b'{"schema_version": 2, "task_id": "oth', b'{"task_id": "other\xff"}', b"[1, 2]",
                     json.dumps({**v2, "schema_version": 3, "status": "running"}).encode(), json.dumps(v2).encode(),
                     *(json.dumps({**v2, "status": status}).encode() for status in (None, {}, ""))):
            damaged.write_bytes(body)
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None, body
            delegate_router.list_delegate_tasks(ctx=ctx)  # the history scan caches the record
            assert delegate_router._active_snapshot_tasks(ctx)["live_by_repository"] is None, body
        for body in (json.dumps({**v2, "status": status}).encode() for status in ("done", "paused", "dry-run")):
            damaged.write_bytes(body)
            delegate_router.list_delegate_tasks(ctx=ctx)
            assert sum(delegate_router._active_snapshot_tasks(ctx)["live_by_repository"].values()) == 1, body
        # A terminal file seen only by the active scan can be reused by the writer.
        new_run = tasks / "reused.json"
        _write_task(new_run, _task_payload("reused"))
        assert delegate_router._active_snapshot_tasks(ctx)["total"] == 1
        _write_task(new_run, _task_payload("reused", status="spawning"))
        assert delegate_router._active_snapshot_tasks(ctx)["total"] == 2
        new_run.unlink()
        damaged.unlink()
        def forbidden(*args, **kwargs):
            raise AssertionError("request collected task history")
        monkeypatch.setattr(delegate_router, "_active_snapshot_tasks", forbidden)
        monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: 1e12)
        # Reads join the held wake-up refresh only briefly, then answer from the snapshot.
        monkeypatch.setattr(state_helpers, "DORMANT_READ_WAIT_S", 0.05)
        try:
            # The clock jump left the writer unread past the demand window; a
            # read answers from the snapshot and wakes it.
            assert snapshot.read()[0] == expected
            assert entered.wait(5), "periodic refresh never ran"
            for _ in range(2):
                response = running.get("/api/delegate/active")
                assert response.status_code == 200
                assert response.json() == expected_http
        finally:
            release.set()
    # Shutdown joins an in-progress collector before its stores can close.
    assert snapshot.read()[0] == {"total": 0, "tasks": []}

    async def failing_collection_still_closes():
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def compute():
            calls.append(True)
            if len(calls) == 1:
                return {"retained": True}
            entered.set()
            assert release.wait(5), "shutdown never released the collector"
            raise OSError("collector fails while shutdown joins it")

        failing = state_helpers.PeriodicSnapshot(compute, 0.01)
        lifetime = failing.lifespan()
        await lifetime.__aenter__()
        assert await asyncio.to_thread(entered.wait, 5)
        failing.interval = 60
        refresh_task = next(
            t for t in asyncio.all_tasks() if t.get_name() == "monitor-snapshot-refresh"
        )
        closing = asyncio.create_task(lifetime.__aexit__(None, None, None))
        # Step the event loop so shutdown cancels the refresh task before the
        # worker fails.
        loop = asyncio.get_running_loop()
        for _ in range(3):
            step = loop.create_future()
            loop.call_soon(step.set_result, None)
            await step
        assert refresh_task.cancelling() > 0
        release.set()
        done, _ = await asyncio.wait({closing}, timeout=1)
        try:
            assert closing in done, "collector error swallowed shutdown cancellation"
            assert failing.read()[0] == {"retained": True}
        finally:
            if not closing.done():
                closing.cancel()
            with suppress(asyncio.CancelledError):
                await closing

    asyncio.run(failing_collection_still_closes())

    # A blocked first collection must leave unrelated routes available after
    # the startup budget, with the existing retry response for its own panel.
    from fastapi import FastAPI, HTTPException

    entered = threading.Event()
    release = threading.Event()

    def slow_initial():
        entered.set()
        assert release.wait(5), "initial collector was never released"
        return {"ready": True}

    cold = state_helpers.PeriodicSnapshot(slow_initial, 60)
    cold_app = FastAPI(lifespan=lambda _: cold.lifespan())

    @cold_app.get("/unrelated")
    async def unrelated():
        return {"responsive": True}

    try:
        with TestClient(cold_app) as running:
            assert entered.wait(5)
            assert not release.is_set()
            with pytest.raises(HTTPException) as pending:
                cold.read()
            assert pending.value.status_code == 503
            assert pending.value.headers["Retry-After"] == "2"
            assert running.get("/unrelated").json() == {"responsive": True}
            release.set()
    finally:
        release.set()
    assert cold.read()[0] == {"ready": True}


def test_periodic_snapshot_refreshes_only_while_read(monkeypatch):
    """Defect class: a snapshot writer rescanned the task store every interval with no readers.

    Unread past the demand window, the writer stops. The next read wakes it and
    gets that fresh collection, never the minutes-old observation, and so does
    a reader that overlaps the wake-up collection.
    """
    import asyncio
    import threading
    from contextlib import suppress

    from lu_machinery.api import state_helpers

    now = [0.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now[0])
    lock = threading.Lock()
    calls = []
    armed, third_done, waking, release = (threading.Event() for _ in range(4))
    fourth_started_ref: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def compute():
        with lock:
            calls.append(now[0])
            n = len(calls)
            if n == 3:
                # Nobody reads for a whole window. Advancing inside the third
                # collection means no later refresh can start before the jump.
                now[0] += state_helpers.DEMAND_WINDOW_S
                third_done.set()
        if n == 2:
            assert armed.wait(5), "the test never armed dormancy observation"
        if n == 4:  # the wake-up collection, held open for an overlapping reader
            waking.set()
            if fourth_started_ref:
                loop, event = fourth_started_ref[0]
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)
            assert release.wait(5), "the test never released the wake-up collection"
        return n

    def count():
        with lock:
            return len(calls)

    async def scenario():
        loop = asyncio.get_running_loop()
        scenario_task = asyncio.current_task()
        fourth_started = asyncio.Event()
        fourth_started_ref.append((loop, fourth_started))
        dormant_checked = asyncio.Event()
        dormant_waiting = asyncio.Event()
        dormant_timers_armed: list[asyncio.TimerHandle] = []
        pending_writer_timers: set[asyncio.TimerHandle] = set()
        real_call_at = loop.call_at

        def observe_call_at(when, callback, *args, context=None):
            if asyncio.current_task() is not scenario_task:
                handle_box: list[asyncio.TimerHandle] = []

                def tracked(*cb_args):
                    if handle_box:
                        pending_writer_timers.discard(handle_box[0])
                    return callback(*cb_args)

                handle = real_call_at(when, tracked, *args, context=context)
                handle_box.append(handle)
                pending_writer_timers.add(handle)
                if dormant_checked.is_set():
                    dormant_timers_armed.append(handle)
                return handle
            return real_call_at(when, callback, *args, context=context)

        monkeypatch.setattr(loop, "call_at", observe_call_at)

        snapshot = state_helpers.PeriodicSnapshot(compute, 0.01)
        real_active = snapshot._demand.active

        def observe_active() -> bool:
            active = real_active()
            if not active:
                dormant_checked.set()
            return active

        monkeypatch.setattr(snapshot._demand, "active", observe_active)

        try:
            async with snapshot.lifespan():
                try:
                    wake = snapshot._wake
                    assert wake is not None
                    real_wake_wait = wake.wait

                    async def observe_wake_wait() -> bool:
                        if dormant_checked.is_set():
                            dormant_waiting.set()
                        return await real_wake_wait()

                    monkeypatch.setattr(wake, "wait", observe_wake_wait)
                    armed.set()

                    assert await asyncio.to_thread(third_done.wait, 5), "condition never held"

                    wait_dormant = asyncio.create_task(dormant_waiting.wait())
                    wait_fourth = asyncio.create_task(fourth_started.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {wait_dormant, wait_fourth},
                            timeout=5.0,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for task in (wait_dormant, wait_fourth):
                            if not task.done():
                                task.cancel()
                        for task in (wait_dormant, wait_fourth):
                            with suppress(asyncio.CancelledError):
                                await task
                    live_writer_timers = [h for h in pending_writer_timers if not h.cancelled()]
                    assert not dormant_timers_armed and not live_writer_timers, (
                        "dormant snapshot armed a timer instead of waiting untimed on wake"
                    )
                    assert not fourth_started.is_set(), "an unread snapshot kept refreshing"
                    assert wait_dormant in done, f"an unread snapshot never went dormant (count={count()})"
                    assert not wake.is_set(), "dormant wake event was set without a reader"
                    assert count() == 3, "an unread snapshot kept refreshing"

                    # Handlers read in the thread pool, as production routes do.
                    first = asyncio.ensure_future(asyncio.to_thread(snapshot.read))
                    assert await asyncio.to_thread(waking.wait, 5), "condition never held"

                    second_waiting = asyncio.Event()
                    second_thread: list[threading.Thread] = []
                    real_wait_for = snapshot._settled.wait_for

                    def observe_wait_for(predicate, timeout=None):
                        if second_thread and threading.current_thread() is second_thread[0]:
                            with suppress(RuntimeError):
                                loop.call_soon_threadsafe(second_waiting.set)
                        return real_wait_for(predicate, timeout=timeout)

                    monkeypatch.setattr(snapshot._settled, "wait_for", observe_wait_for)

                    def read_second():
                        second_thread.append(threading.current_thread())
                        return snapshot.read()

                    second = asyncio.ensure_future(asyncio.to_thread(read_second))
                    wait_second_joined = asyncio.create_task(second_waiting.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {second, wait_second_joined},
                            timeout=5.0,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not wait_second_joined.done():
                            wait_second_joined.cancel()
                            with suppress(asyncio.CancelledError):
                                await wait_second_joined
                    assert not second.done(), "an overlapping read returned the dormant observation"
                    assert wait_second_joined in done, "overlapping reader never joined the wake-up refresh"
                    release.set()
                    assert await asyncio.wait_for(first, timeout=5.0) == (4, 0.0), (
                        "a dormant read returned the old observation"
                    )
                    assert await asyncio.wait_for(second, timeout=5.0) == (4, 0.0)
                finally:
                    armed.set()
                    release.set()
        finally:
            armed.set()
            release.set()

    asyncio.run(scenario())


def test_snapshot_age_includes_collection_and_failed_refresh(tmp_path, monkeypatch):
    """Both endpoints expose advancing observation age, including refresh failures."""
    import asyncio

    import pytest
    from fastapi import HTTPException

    from lu_machinery.api import fleet_workers_router, state_helpers
    from lu_machinery.api.monitor_context import fixture_context

    ctx = fixture_context(tmp_path)
    clock = [100.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: clock[0])
    request = Request({
        "type": "http", "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 50000),
        "scheme": "http", "headers": [(b"host", b"127.0.0.1:8765")],
    })
    for snapshot, route, payload in (
        (delegate_router.active_snapshot(ctx), lambda: delegate_router.delegate_active(request, ctx), {"tasks": []}),
        (fleet_workers_router.workers_snapshot(ctx), lambda: fleet_workers_router.get_workers(None, ctx), {None: {}, "": {}}),
    ):
        def fail():
            raise OSError("fixture refresh failed")
        snapshot.compute = fail
        async def failed_startup(snapshot=snapshot):
            async with snapshot.lifespan():
                with pytest.raises(HTTPException) as unavailable:
                    snapshot.read()
                assert unavailable.value.status_code == 503
                assert unavailable.value.headers["X-Snapshot-Age-S"] == "unknown"
        asyncio.run(failed_startup())
        def compute(payload=payload):
            clock[0] += 3
            return payload
        snapshot.compute = compute
        snapshot.refresh()
        clock[0] += 7
        response = route()
        assert response.headers["X-Snapshot-Age-S"] == "10.000"
        snapshot.compute = fail
        with pytest.raises(OSError):
            snapshot.refresh()
        clock[0] += 2
        assert snapshot.read()[1] == 12.0
        if snapshot is delegate_router.active_snapshot(ctx):
            clock[0] += 60
            stale_response = route()
            assert stale_response.headers["X-Snapshot-Age-S"] == "72.000"
            assert stale_response.headers["X-Snapshot-Stale-After-S"] == "60.0"
            assert stale_response.headers["X-Snapshot-State"] == "stale"


def test_provider_diagnostics_and_breakdown_cannot_leak_credentials_or_paths(tmp_path, monkeypatch, caplog):
    """Private provider text must not escape through usage or delegate responses."""
    from lu_machinery.api import state_helpers, state_router, subscription_usage, subscriptions

    secret = "/private/account/token=sk-test-only-do-not-use"
    error = subscription_usage._normalize_provider_error(
        "grok", {"message": secret, "kind": "fetch_error", "code": "PROBE_FAILED"},
    )
    assert error["auth_error"] == "provider_error"
    assert secret not in caplog.text
    assert "Provider grok usage probe failed: PROVIDER_ERROR" in caplog.text
    monkeypatch.setattr(state_router, "get_api_account_data", lambda lane: {
        "auth_error": secret, "total_balance": 25.0, "usage_usd": 1.0, "probe_state": "NEED_PROBE",
    })
    monkeypatch.setattr(state_router, "get_provider_usage_data", lambda lane: error)
    monkeypatch.setattr(state_router, "get_cursor_lane_usage", lambda **kw: {"probe_state": "NEED_PROBE"})
    monkeypatch.setattr(state_router, "load_cost_records", lambda **kw: [])
    budget_file = tmp_path / "budgets.yaml"
    budget_file.write_text("codex:\n  weekly_cap_usd: 1000\n")
    state_helpers.cache_invalidate()
    budget = state_router.compute_routing_budget(
        datetime.now(UTC), budget_config_path=budget_file, tasks_dir=tmp_path / "tasks",
        project_root=tmp_path, curriculum_root=tmp_path, batch_state_dir=tmp_path,
    )
    assert secret not in json.dumps(budget)
    assert budget["api_accounts"]["deepseek"]["total_balance"] == 25.0
    assert budget["api_accounts"]["openrouter"]["usage_usd"] == 1.0

    now = datetime.now(UTC)
    cache_file = tmp_path / "usage-cache.json"
    cache_file.write_text(json.dumps({"pools": {"Grok+Cursor": {
        "read_at": _iso(now), "usage": {"usage": {
            "secondary": {"windowMinutes": 10080, "usedPercent": 14},
            "details": [{"rows": [{"label": secret, "value": "3%"},
                                    {"label": "Cursor", "value": secret},
                                    {"label": "Cursor", "value": "14%"}]}],
        }},
    }}}))
    monkeypatch.setenv("LU_USAGE_CACHE_FILE", str(cache_file))
    snapshot = subscriptions.subscriptions_snapshot(now=now, monitor_reader=lambda lane: {
        **error, "auth_error": secret, "failure_kind": "fetch_error", "last_failure_at": _iso(now),
    })
    assert secret not in json.dumps(snapshot)
    grok = next(p for p in snapshot["providers"] if p["provider"] == "grok")["accounts"][0]
    assert grok["weekly"]["left_pct"] == 86.0
    assert grok["breakdown"] == [{"label": "Cursor", "value": "14%"}]

    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "private.json", _task_payload(
        "private", requested_selector=secret, substitution={"reason": secret}, duration_s=30.0,
    ))
    for url in ("/api/delegate/tasks", "/api/delegate/tasks/private"):
        response = client.get(url)
        assert response.status_code == 200
        assert secret not in response.text
        payload = response.json()
        task = payload["tasks"][0] if "tasks" in payload else payload["task"]
        assert "requested_selector" not in task and "substitution" not in task
        assert task["duration_s"] == 30.0
    state_helpers.cache_invalidate()


def test_delegate_router_rejects_non_ascii_delivery_pr_repo_and_dor_digits(tmp_path, monkeypatch):
    """Defect class: non-ASCII delivery_pr slugs, NBSP-padded repository filters/claims, or Unicode issue digits alias real records."""
    assert delegate_router._task_observations({"delivery_pr": "learn-ukrainian/machinery#42"})["delivery_pr"] == "#42"
    assert delegate_router._task_observations({"delivery_pr": "learn-u\u212arainian/machinery#42"})["delivery_pr"] is None
    assert delegate_router._task_observations({"delivery_pr": "#\u0664\u0662"})["delivery_pr"] is None

    assert delegate_router._authoritative_task_repository({"repository_id": "\u00a0learn-ukrainian/machinery"}) is None
    assert delegate_router._authoritative_task_repository({"repository": "learn-u\u212arainian/machinery"}) is None
    assert delegate_router._authoritative_task_repository({
        "repository_id": "learn-ukrainian/machinery",
        "repository": "\u00a0learn-ukrainian/machinery",
    }) is None

    # A non-ASCII repository filter must never trim or fail-open to unscoped None.
    tasks_dir = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks_dir)
    _write_task(tasks_dir / "t1.json", _task_payload("t1", repository_id="learn-ukrainian/machinery"))
    assert delegate_router.list_delegate_tasks(repository="learn-ukrainian/machinery")["total"] == 1
    assert delegate_router.list_delegate_tasks(repository="\u00a0learn-ukrainian/machinery")["total"] == 0
    assert delegate_router.list_delegate_tasks(repository="\u00a0")["total"] == 0

    links = delegate_router._linked_issues_from_dor({
        "dor_preflight": {
            "issues": ["\u0664\u0662", "9" * 4301, True, 7, 9],
            "issue_repositories": [
                {"issue": "\u0664\u0662", "repo": "learn-ukrainian/machinery"},
                {"issue": 9, "repo": "learn-u\u212arainian/machinery"},
            ],
        }
    })
    assert links == [{"issue": 7, "repository": delegate_router.public_repository_id()}]


def test_repository_authority_refuses_non_ascii():
    """Defect class: NBSP or Unicode remotes bypass the repository_authority parser."""
    from lu_machinery.api import repository_authority

    with pytest.raises(repository_authority.RepositoryAuthorityError, match="non-ASCII"):
        repository_authority._repository_slug("\u00a0https://github.com/learn-ukrainian/machinery.git")
    with pytest.raises(repository_authority.RepositoryAuthorityError, match="non-ASCII"):
        repository_authority._repository_slug("https://github.com/learn-u\u212arainian/machinery.git")


def test_delegate_active_projects_registered_repo_name_only(tmp_path, monkeypatch):
    """Defect class: /api/delegate/active drops registered repo names or leaks unregistered private repo strings."""
    tasks_dir = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks_dir)
    delegate_router.active_snapshot(ctx).interval = 3600
    now = datetime.now(UTC)
    _write_task(
        tasks_dir / "pub-machinery.json",
        _task_payload("pub-machinery", status="running", pid=301, started_at=_iso(now),
                      repository="agentic-machinery/machinery"),
    )
    _write_task(
        tasks_dir / "alt-machinery.json",
        _task_payload("alt-machinery", status="running", pid=302, started_at=_iso(now - timedelta(seconds=1)),
                      repository="learn-ukrainian/machinery"),
    )
    _write_task(
        tasks_dir / "reg-infra.json",
        _task_payload("reg-infra", status="running", pid=303, started_at=_iso(now - timedelta(seconds=2)),
                      repository="agentic-machinery/machinery-infra"),
    )
    _write_task(
        tasks_dir / "unreg-private.json",
        _task_payload("unreg-private", status="running", pid=304, started_at=_iso(now - timedelta(seconds=3)),
                      repository="secret-org/secret-private-infra"),
    )
    _write_task(
        tasks_dir / "no-repo.json",
        _task_payload("no-repo", status="running", pid=305, started_at=_iso(now - timedelta(seconds=4))),
    )
    monkeypatch.setattr(delegate_router.os, "kill", lambda pid, sig: None)

    with _snapshot_client(ctx) as snapshot_client:
        catalog_reads = []
        load_catalog = delegate_router.load_fleet_repos

        def load_once():
            catalog_reads.append(True)
            return load_catalog()

        monkeypatch.setattr(delegate_router, "load_fleet_repos", load_once)
        active_resp = snapshot_client.get("/api/delegate/active")
        # All rows in one HTTP response use the same registry observation.
        assert catalog_reads == [True]
    assert active_resp.status_code == 200
    body = active_resp.json()
    by_id = {row["task_id"]: row["repo"] for row in body["tasks"]}
    assert by_id == {
        "pub-machinery": "machinery",
        "alt-machinery": "machinery",
        "reg-infra": "machinery-infra",
        "unreg-private": None,
        "no-repo": None,
    }
    blob = json.dumps(body)
    assert "secret-org" not in blob
    assert "secret-private-infra" not in blob
    assert "repository" not in blob
    assert "repository_id" not in blob

    # Legacy list_delegate_tasks keeps its summary shape without repo attribution.
    legacy = delegate_router.list_delegate_tasks(status="running", limit=50)
    _assert_legacy_summary_shape(legacy["tasks"])
    assert all("repo" not in row for row in legacy["tasks"])


def test_public_delegate_suppresses_private_classified_tasks(tmp_path, monkeypatch):
    """Defect class: private-classified tasks leak on public /active or /recent."""
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import reader as telemetry_reader

    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    now = datetime.now(UTC)
    public_repo = "synth-org/synth-pub"
    _write_task(tasks_dir / "priv-rev-live.json", _task_payload("priv-rev-live", status="running", pid=333, started_at=_iso(now), repository=public_repo, ticket_source_private=True))
    _write_task(tasks_dir / "priv-rev-done.json", _task_payload("priv-rev-done", status="done", started_at=_iso(now - timedelta(minutes=2)), finished_at=_iso(now - timedelta(minutes=1)), repository=public_repo, ticket_source_private=True))
    _write_task(tasks_dir / "pub-live.json", _task_payload("pub-live", status="running", pid=334, started_at=_iso(now), repository=public_repo))
    _write_task(tasks_dir / "pub-done.json", _task_payload("pub-done", status="done", started_at=_iso(now - timedelta(minutes=2)), finished_at=_iso(now - timedelta(minutes=1)), repository=public_repo))
    monkeypatch.setattr(delegate_router.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: {
        "synth": FleetRepo("synth", public_repo, "synth", "public-synth", visibility="public"),
    })
    with telemetry_reader.public_visibility(frozenset({("synth", public_repo)})):
        active_pub = delegate_router._active_snapshot_tasks(ctx, allowed={public_repo})
        recent_pub = delegate_router.recent_finished_tasks(ctx=ctx)
    assert [t["task_id"] for t in active_pub["tasks"]] == ["pub-live"]
    assert [t["task_id"] for t in recent_pub["tasks"]] == ["pub-done"]
    assert "priv-rev-live" not in json.dumps(active_pub)
    assert "priv-rev-done" not in json.dumps(recent_pub)


def test_pre_upgrade_sqlite_cache_cannot_certify_public_inclusion_without_visibility_evidence(tmp_path, monkeypatch):
    """Defect class: pre-upgrade SQLite cache rows without visibility evidence certify private tasks on public delegate endpoints."""
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import reader as telemetry_reader

    tasks_dir = tmp_path / "tasks"
    ctx = _pin_tasks_dir(monkeypatch, tasks_dir)
    now = datetime.now(UTC)
    public_repo = "synth-org/synth-pub"
    pub_path = tasks_dir / "pub-cached.json"
    priv_opt_path = tasks_dir / "priv-opt-cached.json"
    priv_tkt_path = tasks_dir / "priv-tkt-cached.json"
    _write_task(pub_path, _task_payload("pub-cached", status="done", started_at=_iso(now - timedelta(minutes=3)), finished_at=_iso(now - timedelta(minutes=1)), repository=public_repo))
    _write_task(priv_opt_path, _task_payload("priv-opt-cached", status="done", started_at=_iso(now - timedelta(minutes=3)), finished_at=_iso(now - timedelta(minutes=1)), repository=public_repo, options={"data_class": "private_docs"}))
    _write_task(priv_tkt_path, _task_payload("priv-tkt-cached", status="done", started_at=_iso(now - timedelta(minutes=3)), finished_at=_iso(now - timedelta(minutes=1)), repository=public_repo, ticket_source_private=True))

    delegate_router.recent_finished_tasks(ctx=ctx)
    delegate_router._TASK_CACHE_WRITER.submit(lambda: None).result(timeout=5)
    conn = delegate_router._init_task_cache_db(delegate_router._task_cache_db_path(str(tasks_dir)), ctx)
    assert conn is not None
    for path_str, fp_raw in conn.execute("SELECT path, fingerprint FROM task_cache").fetchall():
        fp = json.loads(fp_raw)
        assert fp[0].startswith("record-v5:")
        fp[0] = "record-v4:" + fp[0].split(":", 1)[1]
        conn.execute("UPDATE task_cache SET fingerprint=?, observations=? WHERE path=?", (json.dumps(fp), json.dumps({"schema_version": 2, "finished_at": _iso(now - timedelta(minutes=1))}), path_str))
    conn.commit()
    conn.close()

    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    catalog = {"synth": FleetRepo("synth", public_repo, "synth", "public-synth", visibility="public")}
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: catalog)

    with telemetry_reader.public_visibility(frozenset({("synth", public_repo)})):
        recent_pub = delegate_router.recent_finished_tasks(ctx=ctx)
        _, listed_pub = delegate_router._delegate_task_rows(ctx=ctx)
    assert [t["task_id"] for t in recent_pub["tasks"]] == ["pub-cached"]
    assert [t["task_id"] for t in listed_pub] == ["pub-cached"]
    assert "_vis" not in json.dumps(recent_pub)
    assert "priv-opt-cached" not in json.dumps(recent_pub)
    assert "priv-tkt-cached" not in json.dumps(recent_pub)

    # Defense-in-depth: an in-memory cache entry lacking visibility evidence fails closed on public reads.
    fp_pub = delegate_router._task_file_fingerprint(pub_path.name, pub_path.stat())
    delegate_router._TASK_STATE_CACHE[str(pub_path)] = (fp_pub, {"task_id": "pub-cached", "status": "done"}, "done", False, public_repo, None)
    with telemetry_reader.public_visibility(frozenset({("synth", public_repo)})):
        assert delegate_router.recent_finished_tasks(ctx=ctx)["tasks"] == []

    # Re-warm with full evidence, then reclassify repository private -> immediately excluded without file change.
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    delegate_router.recent_finished_tasks(ctx=ctx)
    catalog["synth"] = FleetRepo("synth", public_repo, "synth", "private-synth", visibility="private")
    with telemetry_reader.public_visibility(frozenset({("synth", public_repo)})):
        assert delegate_router.recent_finished_tasks(ctx=ctx)["tasks"] == []


def test_history_refresh_fleet_catalog_reads_are_constant_not_per_task(tmp_path, monkeypatch):
    """Defect class: real history refresh scales _fleet_catalog() reads with task count instead of O(1)."""
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import reader as telemetry_reader

    public_repo = "synth-org/synth-pub"
    catalog = {"synth": FleetRepo("synth", public_repo, "synth", "public-synth", visibility="public")}
    counts: dict[tuple[str, int], int] = {}

    for task_count in (10, 60):
        tasks_dir = tmp_path / f"tasks-{task_count}" / "tasks"
        ctx = _pin_tasks_dir(monkeypatch, tasks_dir)
        for idx in range(task_count):
            _write_task(tasks_dir / f"hist-{idx}.json", _task_payload(f"hist-{idx}", status="done", repository=public_repo))

        calls = 0

        def spy_catalog():
            nonlocal calls
            calls += 1
            return catalog

        monkeypatch.setattr(delegate_router, "_fleet_catalog", spy_catalog)
        delegate_router._TASK_STATE_CACHE.clear()
        monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
        delegate_router.recent_snapshot(ctx).refresh()
        counts[("trusted_snapshot", task_count)] = calls
        assert calls <= 1, f"trusted recent_snapshot reloaded fleet catalog {calls} times for {task_count} tasks"

        calls = 0
        delegate_router._TASK_STATE_CACHE.clear()
        monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
        with telemetry_reader.public_visibility(frozenset({("synth", public_repo)})):
            pub = delegate_router.recent_finished_tasks(ctx=ctx)
        counts[("public_recent", task_count)] = calls
        assert len(pub["tasks"]) == min(20, task_count)
        assert calls <= 1, f"public recent_finished_tasks reloaded fleet catalog {calls} times for {task_count} tasks"

    assert counts[("trusted_snapshot", 10)] == counts[("trusted_snapshot", 60)]
    assert counts[("public_recent", 10)] == counts[("public_recent", 60)]


def test_coordinator_task_liveness_and_inventory_events_root_and_malformed_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: B-01/B-02/A-COLLECTOR-STATUS-TYPE — remote liveness called dead, wrong events path, or TypeError on unhashable status."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
    from lu_machinery.orchestration import dead_worker_state, dispatch_admission
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda rec, **_kw: False if rec.get("pid") == 999 else True if rec.get("pid") == 111 else None)
    assert delegate_router._coordinator_task_liveness({"status": "running", "pid": 999}, now=now) == "dead"
    assert delegate_router._coordinator_task_liveness({"status": "running", "pid": 111}, now=now) == "alive"
    assert delegate_router._coordinator_task_liveness({"status": "running", "pid": 999, "placement": {"server": "remote-worker"}}, now=now) == "unknown"
    assert delegate_router._coordinator_task_liveness({"status": "running", "pid": 555}, now=now) == "unknown"
    monkeypatch.setattr(dispatch_admission, "is_orphaned_pidless_record", lambda rec: rec.get("task_id") == "orph")
    assert delegate_router._coordinator_task_liveness({"task_id": "orph", "status": "spawning"}, now=now) == "dead"

    pub_repo = "synth-org/synth-pub"
    catalog = {"pub": FleetRepo("pub", pub_repo, "pub", "public-pub", visibility="public")}
    monkeypatch.setattr(delegate_router, "_fleet_catalog", lambda: catalog)
    batch_dir = tmp_path / "batch_state"
    tasks_dir = batch_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    ctx = fixture_context(tmp_path).with_roots(batch_state_dir=batch_dir)

    # Absent tasks_dir fails closed with records=None.
    missing_ctx = fixture_context(tmp_path).with_roots(batch_state_dir=tmp_path / "missing_batch")
    missing_inv = delegate_router._collect_coordinator_inventory(missing_ctx)
    assert missing_inv["records"] is None and missing_inv["incomplete"] is True

    # Write one valid split delivery + one malformed-status task.
    merged_at = now.isoformat().replace("+00:00", "Z")
    (tasks_dir / "good.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "good", "run_nonce": "n1", "status": "done", "mode": "workspace-write",
        "repository": pub_repo, "delivery_pr": f"{pub_repo}#7", "delivery_prs": [f"{pub_repo}#7"],
        "delivery_merge_sha": "a" * 40, "delivery_merged_at": merged_at, "delivery_pr_merged_at": {f"{pub_repo}#7": merged_at},
    }))
    (tasks_dir / "bad.json").write_text(json.dumps({"schema_version": 2, "task_id": "bad", "run_nonce": "n2", "status": ["running"], "repository": pub_repo}))

    # Both CollectorTaskBatch and direct scan handle malformed status without TypeError and preserve delivery_pr_merged_at.
    with CollectorTaskBatch(CollectorTaskIndex(tasks_dir, snapshot_collector._project_task)).use():
        inv_batch = delegate_router._collect_coordinator_inventory(ctx)
    inv_direct = delegate_router._collect_coordinator_inventory(ctx)
    for inv in (inv_batch, inv_direct):
        assert inv["incomplete"] is True and inv["unreadable"] == 1
        assert len(inv["records"]) == 1 and inv["records"][0]["delivery_pr_merged_at"] == {f"{pub_repo}#7": merged_at}


def test_recent_preserves_audit_alert_without_exposing_file_names(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks)
    _write_task(tasks / "audit.json", _task_payload(
        "audit", change_audit_alert=True, change_audit={"unreported": ["private-name"]}))
    with _snapshot_client() as running:
        response = running.get("/api/delegate/recent")
    assert response.status_code == 200
    assert response.json()["tasks"][0]["change_audit_alert"] is True
    assert "private-name" not in response.text


def test_task_api_shows_owner_and_deputy_but_not_in_the_public_scope(tmp_path, monkeypatch):
    """Defect class: Monitor hides who owns an item, or a public read names another repository's task."""
    tasks = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks)
    seats = {"owner": "claude-cto", "deputy": "private-parent"}
    _write_task(tasks / "work.json", _task_payload(
        "work", repository="org/repo", owner_handover={"from": "private-parent"}, **seats))
    with _snapshot_client() as running:
        for path in ("/api/delegate/recent", "/api/delegate/tasks"):
            [row] = running.get(path).json()["tasks"]
            assert {key: row[key] for key in seats} == seats, path
        assert running.get("/api/delegate/tasks/work").json()["task"].items() >= seats.items()
    monkeypatch.setattr(delegate_router, "_confirmed_slugs", lambda: {"org/repo"})
    [match] = delegate_router._public_task_metadata(_task_payload("work", **seats, owner_handover={})).keys() & {
        "task_id", "owner", "deputy", "owner_handover"}
    assert match == "task_id"


def test_active_task_api_shows_owner_and_deputy(tmp_path, monkeypatch):
    """Defect class: a running worker's owner is missing from the live task list or the collector's projection."""
    from lu_machinery.api import snapshot_collector

    tasks = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks)
    record = _task_payload("work", status="spawning", pid=None, owner="work", deputy="claude-infra")
    _write_task(tasks / "work.json", record)
    with _snapshot_client() as running:
        [row] = running.get("/api/delegate/active").json()["tasks"]
    assert (row["owner"], row["deputy"]) == ("work", "claude-infra")
    projected = snapshot_collector._project_task(record)
    assert (projected["owner"], projected["deputy"]) == ("work", "claude-infra")


def test_collector_history_uses_listed_versions_without_rebuilding_parent_paths(tmp_path, monkeypatch):
    """A warm history query must not reconstruct a parent path to look up every already listed version."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch

    parents = []

    class TaskPath(type(tmp_path)):
        @property
        def parent(self):
            if self.name.endswith(".json"):
                parents.append(self.name)
            return super().parent

    root = TaskPath(tmp_path / "tasks")
    ctx = _pin_tasks_dir(monkeypatch, root)
    now = datetime.now(UTC)
    for directory, name, stamp in (
        (root, "hot", now),
        (root / "archive", "also-tied", now),
        (root / "archive", "newest", now + timedelta(seconds=1)),
    ):
        _write_task(directory / f"{name}.json", _task_payload(name, started_at=_iso(stamp), finished_at=_iso(stamp)))
    index = snapshot_collector._SnapshotTaskIndex(root)
    with CollectorTaskBatch(index).use():
        delegate_router.recent_finished_tasks(ctx=ctx)
    parents.clear()
    with CollectorTaskBatch(index).use():
        recent = delegate_router.recent_finished_tasks(ctx=ctx, limit=2)
        listed = delegate_router.list_delegate_tasks(ctx=ctx, limit=2)
    for result in (recent, listed):
        # The hot row won this tie before the newer archive entry displaced the other tied row.
        assert result["total"] == 3
        assert [row["task_id"] for row in result["tasks"]] == ["newest", "hot"]
    assert parents == []


def test_december_28_refusals_match_dispatch_and_daily_causes(tmp_path, monkeypatch, capsys):
    """A stored failure used to count as a failed run even when admission refused it."""
    from collections import Counter

    from lu_machinery.dispatcher import cli, store
    from lu_machinery.tools.failure_causes import count_failure_causes

    day = "2026-12-28"
    tasks = tmp_path / "tasks"
    _pin_tasks_dir(monkeypatch, tasks)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    refusals = {"route_eligibility": 734, "admission_capacity": 133, "review_setup_refusal": 22,
                "headroom": 11, "boundary_refusal": 3, "worker_placement": 1}
    stored = {"failed": 918, "done": 835, "ran": 262, "cancelled": 54, "no_deliverable": 41,
              "interrupted": 7, "refused": 3, "timeout": 3, "crashed": 1}
    reasons = list(Counter(refusals).elements())
    for status, count in stored.items():
        for i in range(count):
            task = f"{status}-{i}"
            record = {"schema_version": 2, "task_id": task, "status": status, "agent": "codex",
                      "started_at": f"{day}T08:00:00Z", "finished_at": f"{day}T08:01:00Z"}
            if status == "failed":
                if reasons:
                    record["never_started_reason"] = reasons.pop()
                else:  # Synthetic diagnostic for the 14 actual runs.
                    record["error"] = "changes_report_missing_or_invalid"
            _write_task((tasks / "archive" if i % 2 else tasks) / f"{task}.json", record)

    assert cli.main(["list", "--full", "--all"]) == 0
    rows = json.loads(capsys.readouterr().out)
    expected = {**stored, "failed": 14, "never_started": 904}
    assert Counter(row["status"] for row in rows) == expected
    assert Counter(row["never_started_reason"] for row in rows if row["status"] == "never_started") == refusals
    for status in ("failed", "never_started"):
        response = client.get("/api/delegate/tasks", params={"status": status, "limit": 500})
        assert response.status_code == 200
        assert response.json()["total"] == expected[status]
        assert {row["status"] for row in response.json()["tasks"]} == {status}
        assert cli.main(["list", "--full", "--all", "--status", status]) == 0
        assert len(json.loads(capsys.readouterr().out)) == expected[status]
    assert Counter(row["status"] for row in store.iter_tasks(include_archive=True)) == stored
    report = count_failure_causes(tasks_root=tasks, start_date=day, end_date=day)
    assert report["all_ended"]["total"] == sum(stored.values())
    for status, causes in (("never_started", refusals), ("failed", {"changes_report_missing_or_invalid": 14})):
        assert report[status]["counts"] == {day: expected[status]}
        assert {row["reason"]: row["total"] for row in report["reasons"][status]} == causes
